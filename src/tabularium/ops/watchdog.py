"""Post-release local-fault watchdog for lesson-tagged code releases.

Runs inside the supervisor process during a 24-hour probation window (`PROBATION_SECONDS`) after a
lesson-tagged release completes. Triggers unattended automatic rollback to the preserved last-known-good
(`lkg`) snapshot strictly on local process or code faults:
  1. Crash loops (`>= CRASH_COUNT` unplanned exits within `CRASH_WINDOW`).
  2. Persistent startup / stale-health failure past startup grace.
  3. Unhandled Python traceback or local tool crash rate exceeding `max(2 * baseline_rate, 3.0)` per hour.

Upstream LLM provider outages (`529` / network timeouts) are never probed via live-inbox turns here, so
provider instability cannot falsely roll back valid local code. When the 24-hour window completes cleanly,
`harness/lkg` and `dashboard/lkg.json` advance to the release.
"""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path

from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json
from tabularium.ops import release

PROBATION_SECONDS = 24 * 3600
STARTUP_GRACE_SECONDS = 120
CRASH_WINDOW = 600
CRASH_COUNT = 3
MIN_HOURLY_ERROR_BOUND = 3.0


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


def _count_log_tracebacks(root: Path, since_offsets: dict[str, int]) -> tuple[int, dict[str, int]]:
    total = 0
    new_offsets: dict[str, int] = dict(since_offsets or {})
    logs_dir = root / "logs"
    if not logs_dir.is_dir():
        return 0, new_offsets
    for name in roster.agents():
        lp = logs_dir / f"{name}-launch.log"
        if not lp.is_file():
            continue
        try:
            raw = lp.read_bytes()
        except OSError:
            continue
        prev = int(new_offsets.get(name, 0) or 0)
        if prev > len(raw):
            prev = 0
        chunk = raw[prev:].decode("utf-8", errors="replace")
        total += chunk.count("Traceback (most recent call last):")
    return total, new_offsets


def _count_failed_actions(root: Path, since_ts: float) -> int:
    count = 0
    for name in roster.agents():
        act_dir = root / name / "task_state" / "actions"
        if not act_dir.is_dir():
            continue
        for p in act_dir.glob("*.json"):
            try:
                if p.stat().st_mtime < since_ts:
                    continue
                rec = json.loads(p.read_text(encoding="utf-8"))
                if rec.get("status") in ("error", "crashed", "unhandled_exception"):
                    count += 1
            except (OSError, ValueError):
                continue
    return count


def start_probation(
    root: Path | str,
    *,
    lesson_key: str,
    release_target: dict,
    lkg_target: dict,
    baseline_error_rate: float = 0.0,
    now: float | None = None,
) -> dict:
    """Open a 24-hour post-release probation window for `lesson_key`."""
    base = Path(root).resolve()
    ts = float(time.time() if now is None else now)
    offsets: dict[str, int] = {}
    logs_dir = base / "logs"
    if logs_dir.is_dir():
        for name in roster.agents():
            lp = logs_dir / f"{name}-launch.log"
            if lp.is_file():
                try:
                    offsets[name] = lp.stat().st_size
                except OSError:
                    offsets[name] = 0
    state = {
        "active": True,
        "status": "probation",
        "lesson_key": lesson_key,
        "release": release_target,
        "lkg": lkg_target,
        "started": ts,
        "baseline_error_rate": float(baseline_error_rate or 0.0),
        "log_offsets": offsets,
    }
    atomic_json(probation_path(base), state)
    return state


def _revert_lesson_commit_to_match_lkg(repo_dir: Path | None, lesson_key: str) -> str | None:
    if repo_dir is None or not Path(repo_dir).is_dir():
        return None
    sha = release.find_lesson_commit(Path(repo_dir), lesson_key)
    if not sha:
        return None
    owner_name, owner_email = release._owner_git_identity(Path(repo_dir))
    rev = subprocess.run(
        ["git", "-C", str(repo_dir), "revert", "--no-commit", sha],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if rev.returncode != 0:
        subprocess.run(
            ["git", "-C", str(repo_dir), "revert", "--abort"],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return None
    msg = f"Revert {lesson_key}: automatic watchdog rollback to LKG"
    com = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            f"user.name={owner_name}",
            "-c",
            f"user.email={owner_email}",
            "commit",
            f"--author={owner_name} <{owner_email}>",
            "-m",
            msg,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return sha if com.returncode == 0 else None


def _trigger_rollback(
    base: Path,
    prob: dict,
    *,
    reason_kind: str,
    evidence: str,
    now: float,
    notify_fn=None,
) -> dict:
    lesson_key = prob["lesson_key"]
    lkg = prob["lkg"]
    rel = prob["release"]
    record = {
        "at": now,
        "lesson_key": lesson_key,
        "reason_kind": reason_kind,
        "evidence": evidence,
        "release": rel,
        "lkg": lkg,
    }
    rb_path = rollback_log_path(base)
    rb_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(rb_path, record)

    req_id = uuid.uuid4().hex
    components = [*roster.agents(), "dashboard"]
    atomic_json(
        base / "dashboard" / "restart_status.json",
        {
            "id": req_id,
            "status": "draining",
            "requested": now,
            "updated": now,
            "target": lkg,
            "tested": lkg,
            "components": components,
            "watchdog_rollback": lesson_key,
            "message": f"Watchdog automatic rollback of {lesson_key} ({reason_kind})",
        },
    )
    for comp in components:
        drain_dir = base / comp / "task_state"
        if drain_dir.is_dir():
            health = {}
            hp = drain_dir / "health.json"
            if hp.is_file():
                try:
                    health = json.loads(hp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    health = {}
            if health.get("instance"):
                atomic_json(drain_dir / "drain", {"id": req_id, "instance": health["instance"], "requested": now})

    reverted_sha = _revert_lesson_commit_to_match_lkg(release.REPO, lesson_key)
    coord = roster.role_of("coordinator")
    if coord is not None:
        coord_dir = base / coord.name
        if (coord_dir / "task_state" / "projects.sqlite3").is_file():
            try:
                from tabularium.channels.owner_telegram import OWNER_CHAT_ID
                from tabularium.learning import learning

                for chat_candidate in (OWNER_CHAT_ID, 1):
                    try:
                        learning._update(
                            coord_dir,
                            chat_candidate,
                            lesson_key,
                            lambda d: d.update(status="rolled_back", rolled_back_at=now, rollback_reason=evidence),
                        )
                    except Exception:
                        continue
            except Exception:
                pass

    prob.update(active=False, status="rolled_back", rolled_back_at=now, reason_kind=reason_kind, evidence=evidence)
    atomic_json(probation_path(base), prob)
    if notify_fn is not None:
        notify_fn(f"Watchdog rolled back {lesson_key} to LKG {str(lkg.get('commit', ''))[:12]} ({reason_kind}: {evidence}).")
    return {"action": "rolled_back", "reason_kind": reason_kind, "evidence": evidence, "reverted": reverted_sha}


def step(
    root: Path | str,
    *,
    live_view: dict[str, dict] | None = None,
    now: float | None = None,
    notify_fn=None,
) -> dict:
    """Evaluate active probation window once; trigger unattended LKG rollback on local fault or promote LKG at 24h."""
    base = Path(root).resolve()
    ts = float(time.time() if now is None else now)
    prob = read_probation(base)
    if not prob.get("active"):
        return {"action": "idle"}

    started = float(prob.get("started") or ts)
    if live_view is None:
        from tabularium.ops import supervisor

        live_view = supervisor.live_status(base, now=ts).get("agents", {})

    # 1. Crash-loop check across components
    for comp, st in (live_view or {}).items():
        crashes = [float(t) for t in (st.get("crashes") or ()) if ts - float(t) < CRASH_WINDOW]
        if len(crashes) >= CRASH_COUNT:
            return _trigger_rollback(
                base,
                prob,
                reason_kind="crash_loop",
                evidence=f"{comp} exited {len(crashes)} times within {CRASH_WINDOW}s",
                now=ts,
                notify_fn=notify_fn,
            )

    # 2. Stale health / dead component past startup grace
    if ts - started >= STARTUP_GRACE_SECONDS:
        for comp, st in (live_view or {}).items():
            if st.get("restart_pending"):
                continue
            if not (st.get("running") and st.get("health_fresh")):
                return _trigger_rollback(
                    base,
                    prob,
                    reason_kind="unhealthy",
                    evidence=f"{comp} not running/health_fresh after {int(ts - started)}s",
                    now=ts,
                    notify_fn=notify_fn,
                )

    # 3. Unhandled Python tracebacks + local action crashes per hour
    tb_count, _ = _count_log_tracebacks(base, prob.get("log_offsets") or {})
    act_errors = _count_failed_actions(base, started)
    elapsed_hours = max(1.0, (ts - started) / 3600.0)
    hourly_rate = (tb_count + act_errors) / elapsed_hours
    bound = max(2.0 * float(prob.get("baseline_error_rate") or 0.0), MIN_HOURLY_ERROR_BOUND)
    if hourly_rate > bound:
        return _trigger_rollback(
            base,
            prob,
            reason_kind="error_rate",
            evidence=f"local fault rate {hourly_rate:.1f}/hr exceeded bound {bound:.1f}/hr (tracebacks={tb_count}, tool_crashes={act_errors})",
            now=ts,
            notify_fn=notify_fn,
        )

    # 4. Full 24h probation passed -> promote release to LKG
    if ts - started >= PROBATION_SECONDS:
        release.record_lkg(base, prob["release"])
        prob.update(active=False, status="promoted_lkg", completed_at=ts)
        atomic_json(probation_path(base), prob)
        return {"action": "promoted_lkg", "lesson_key": prob["lesson_key"], "lkg": prob["release"]}

    return {"action": "monitoring", "lesson_key": prob["lesson_key"], "elapsed": round(ts - started, 1)}
