"""Post-release local-fault watchdog for lesson-tagged code releases.

Runs inside the supervisor process during a 24-hour probation window (`PROBATION_SECONDS`) after a
lesson-tagged release completes. On a local code fault it reverts the lesson's commit and queues an ordinary
release of the result (`release.rollback`); the supervisor tests, drains and starts it like any other. The faults:
  1. Crash loops (`>= CRASH_COUNT` unplanned exits within `CRASH_WINDOW`). The exits are the supervisor's own
     record, which includes a process it killed for being silent, so a component that never becomes healthy is
     counted here; a restart, a reboot or one long tool call is not.
  2. More than `MAX_TRACEBACKS_PER_HOUR` unhandled Python tracebacks in the launch logs since the release.

Nothing here reads a model's answer or a tool's outcome, so a provider outage or a failed network call cannot roll
code back. While any release is in flight the watchdog waits: the release decides what runs. When the window
completes cleanly, `harness/lkg` and `dashboard/lkg.json` advance to the release then running.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json
from tabularium.ops import release

PROBATION_SECONDS = 24 * 3600
CRASH_WINDOW = 600
CRASH_COUNT = 3
MAX_TRACEBACKS_PER_HOUR = 3.0
TRACEBACK = b"Traceback (most recent call last):"


def probation_path(root: Path | str) -> Path:
    return Path(root) / "dashboard" / "probation.json"


def rollback_log_path(root: Path | str) -> Path:
    return Path(root) / "logs" / "watchdog_rollback.json"


def read_probation(root: Path | str) -> dict:
    p = probation_path(root)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _launch_logs(root: Path):
    for name in roster.agents():
        path = root / "logs" / f"{name}-launch.log"
        if path.is_file():
            yield name, path


def _tracebacks_since(root: Path, offsets: dict[str, int]) -> int:
    """Unhandled tracebacks written to the launch logs after the offsets taken when probation began. Only the bytes
    after each offset are read; a log that was replaced by a shorter one is read from its start."""
    total = 0
    for name, path in _launch_logs(root):
        try:
            with path.open("rb") as handle:
                start = int(offsets.get(name, 0) or 0)
                handle.seek(start if start <= path.stat().st_size else 0)
                total += handle.read().count(TRACEBACK)
        except OSError:
            continue
    return total


def start_probation(root: Path | str, *, lesson_key: str, release_target: dict, lkg_target: dict,
                    now: float | None = None) -> dict:
    """Open a 24-hour post-release probation window for `lesson_key`."""
    base = Path(root).resolve()
    offsets: dict[str, int] = {}
    for name, path in _launch_logs(base):
        try:
            offsets[name] = path.stat().st_size
        except OSError:
            offsets[name] = 0
    state = {
        "active": True,
        "status": "probation",
        "lesson_key": lesson_key,
        "release": release_target,
        "lkg": lkg_target,
        "started": float(time.time() if now is None else now),
        "log_offsets": offsets,
    }
    atomic_json(probation_path(base), state)
    return state


def _roll_back(base: Path, prob: dict, *, reason_kind: str, evidence: str, now: float, notify_fn=None) -> dict:
    """End the probation and hand the rollback to the release queue. Probation ends first and whatever happens, so a
    rollback that cannot be made is reported once, not attempted every few seconds."""
    lesson_key = prob["lesson_key"]
    record = {"at": now, "lesson_key": lesson_key, "reason_kind": reason_kind, "evidence": evidence,
              "release": prob.get("release"), "lkg": prob.get("lkg")}
    try:
        done = release.rollback(base, lesson_key)
    except (RuntimeError, ValueError) as exc:
        prob.update(active=False, status="rollback_failed", failed_at=now, reason_kind=reason_kind, evidence=evidence,
                    error=str(exc)[:300])
        atomic_json(probation_path(base), prob)
        rollback_log_path(base).parent.mkdir(parents=True, exist_ok=True)
        atomic_json(rollback_log_path(base), {**record, "error": str(exc)[:300]})
        if notify_fn is not None:
            notify_fn(f"The watchdog found a fault after the release of {lesson_key} ({reason_kind}: {evidence}) but could "
                      f"not roll it back: {str(exc)[:200]} The agents are still on that release. "
                      f"To roll back by hand: tabularium release rollback {lesson_key}")
        return {"action": "rollback_failed", "reason_kind": reason_kind, "evidence": evidence, "error": str(exc)}
    prob.update(active=False, status="rolled_back", rolled_back_at=now, reason_kind=reason_kind, evidence=evidence)
    atomic_json(probation_path(base), prob)
    rollback_log_path(base).parent.mkdir(parents=True, exist_ok=True)
    atomic_json(rollback_log_path(base), {**record, "reverted": done["reverted_commit"], "queued": done["release"]})
    if notify_fn is not None:
        notify_fn(f"The watchdog reverted {lesson_key} ({reason_kind}: {evidence}). A release without it is queued; "
                  "the agents come back on it once its tests pass.")
    return {"action": "rolled_back", "reason_kind": reason_kind, "evidence": evidence, "reverted": done["reverted_commit"]}


def step(root: Path | str, *, live_view: dict[str, dict] | None = None, now: float | None = None, notify_fn=None) -> dict:
    """Evaluate the active probation once: roll back on a local fault, or promote the running release at 24 hours."""
    base = Path(root).resolve()
    ts = float(time.time() if now is None else now)
    prob = read_probation(base)
    if not prob.get("active"):
        return {"action": "idle"}
    if release.in_flight(base):
        return {"action": "waiting_for_release", "lesson_key": prob["lesson_key"]}

    started = float(prob.get("started") or ts)
    if live_view is None:
        from tabularium.ops import supervisor

        live_view = supervisor.live_status(base, now=ts).get("agents", {})

    for comp, st in (live_view or {}).items():
        crashes = [float(t) for t in (st.get("crashes") or ()) if started <= float(t) and ts - float(t) < CRASH_WINDOW]
        if len(crashes) >= CRASH_COUNT:
            return _roll_back(base, prob, reason_kind="crash_loop",
                              evidence=f"{comp} exited {len(crashes)} times within {CRASH_WINDOW}s", now=ts, notify_fn=notify_fn)

    tracebacks = _tracebacks_since(base, prob.get("log_offsets") or {})
    hourly = tracebacks / max(1.0, (ts - started) / 3600.0)
    if hourly > MAX_TRACEBACKS_PER_HOUR:
        return _roll_back(base, prob, reason_kind="tracebacks",
                          evidence=f"{tracebacks} unhandled tracebacks since the release ({hourly:.1f} an hour, limit "
                                   f"{MAX_TRACEBACKS_PER_HOUR:.0f})", now=ts, notify_fn=notify_fn)

    if ts - started >= PROBATION_SECONDS:
        running = release.current(base)
        release.record_lkg(base, running)
        prob.update(active=False, status="promoted_lkg", completed_at=ts)
        atomic_json(probation_path(base), prob)
        return {"action": "promoted_lkg", "lesson_key": prob["lesson_key"], "lkg": running}

    return {"action": "monitoring", "lesson_key": prob["lesson_key"], "elapsed": round(ts - started, 1)}
