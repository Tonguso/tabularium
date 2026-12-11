"""Weekly pruning candidate detection, ledger-entry replay ablations, and read-only runtime rail ablations.

Surfaces retirement candidates as `Harness edit <key>: retire?` alongside `learning.digest` and on the
dashboard, without modifying any file automatically: only the owner's `drop it` verdict invokes `learning.retire`.
Runtime rail ablations (`RuntimePolicy`) are report-only and never auto-proposed.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
import tempfile
import time
from pathlib import Path

from tabularium.core import policy
from tabularium.learning import learning, replay

USAGE_WINDOW_DAYS = 60
MIN_USES_IN_WINDOW = 3
MIN_MEASURED_CHECKS = 5


def _skill_load_counts(agent_root: Path, since_ts: float) -> dict[str, int]:
    db_path = Path(agent_root) / "task_state" / "skill_uses.sqlite3"
    if not db_path.is_file():
        return {}
    counts: dict[str, int] = {}
    try:
        with closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "uses" not in tables:
                return {}
            for skill_name, n in db.execute(
                "SELECT lower(skill), count(*) FROM uses WHERE at >= ? GROUP BY lower(skill)",
                (float(since_ts),),
            ):
                if skill_name:
                    counts[str(skill_name)] = int(n)
    except sqlite3.Error:
        return {}
    return counts


def _skill_key_for_method(agent_root: Path, method_path: str) -> str | None:
    if not method_path:
        return None
    root = Path(agent_root).resolve()
    mp = Path(method_path).resolve()
    skills_dir = root / "skills"
    if mp.is_relative_to(skills_dir):
        rel_parts = mp.relative_to(skills_dir).parts
        return rel_parts[0].lower() if rel_parts else None
    return None


def retirement_candidates(
    agent_root: Path | str,
    chat: int,
    *,
    now: float | None = None,
    min_age_days: int = USAGE_WINDOW_DAYS,
) -> list[dict]:
    """Return applied/verified lessons qualifying for retirement review (`never_fired` or `no_measured_effect`)."""
    root = Path(agent_root).resolve()
    ref_now = float(time.time() if now is None else now)
    window_start = ref_now - USAGE_WINDOW_DAYS * 86400.0
    has_uses_db = (root / "task_state" / "skill_uses.sqlite3").is_file()
    load_counts = _skill_load_counts(root, window_start) if has_uses_db else {}

    candidates: list[dict] = []
    for key, d in learning._lessons(root, chat, ("applied", "verified")):
        applied = d.get("applied") or {}
        method_path = str(applied.get("method_path") or "")
        applied_at = float(applied.get("at") or 0.0)
        reasons: list[str] = []
        evidence_parts: list[str] = []

        # 1. Never fired: skill loaded < 3 times in 60 days on an entry at least `min_age_days` old
        skill_key = _skill_key_for_method(root, method_path)
        if has_uses_db and skill_key and applied_at and (ref_now - applied_at) >= min_age_days * 86400.0:
            uses_60d = load_counts.get(skill_key, 0)
            if uses_60d < MIN_USES_IN_WINDOW:
                reasons.append("never_fired")
                evidence_parts.append(f"skill '{skill_key}' loaded {uses_60d} time(s) in {USAGE_WINDOW_DAYS}d (< {MIN_USES_IN_WINDOW})")

        # 2. No measured effect: hurt >= helped after >= 5 measured checks
        helped = int(d.get("helped") or 0)
        hurt = int(d.get("hurt") or 0)
        if (helped + hurt) >= MIN_MEASURED_CHECKS and hurt >= helped:
            reasons.append("no_measured_effect")
            evidence_parts.append(f"hurt={hurt} >= helped={helped} across {helped + hurt} measured checks")

        if reasons:
            candidates.append(
                {
                    "key": key,
                    "title": (d.get("title") or "")[:200],
                    "method_path": method_path,
                    "reasons": reasons,
                    "evidence": "; ".join(evidence_parts),
                    "card_title": f"Harness edit {key}: retire?",
                }
            )
    return candidates


def ablate_ledger_entry(
    agent_root: Path | str,
    chat: int,
    lesson_key: str,
    episodes: list[dict],
    *,
    driver=None,
    aa_floor: dict[str, float] | None = None,
) -> dict:
    """Replay up to 20 episodes comparing the current skill file against an override copy with `lesson_key` removed."""
    root = Path(agent_root).resolve()
    rec = learning.read(root, chat, lesson_key)
    applied = rec.get("applied") or {}
    method = Path(applied.get("method_path") or "").resolve()
    if not method.is_file():
        raise ValueError(f"Applied method file not found for {lesson_key}: {method}")
    original_text = method.read_text(encoding="utf-8")
    ablated_text, removed = learning.remove_entry(original_text, lesson_key)
    if not removed:
        raise ValueError(f"Ledger entry {lesson_key} not found in {method}")

    chosen = list(episodes)[:20]
    with tempfile.TemporaryDirectory() as td:
        frozen_ablated = Path(td) / f"ablated_{lesson_key}.md"
        frozen_ablated.write_text(ablated_text, encoding="utf-8")
        arms = [
            {"arm": "baseline"},
            {"arm": "candidate", "overrides": {str(method): str(frozen_ablated)}},
        ]
        run_rec = replay.run(root, chosen, arms, repetitions=1, driver=driver)
    cmp = replay.compare_arms(run_rec["outcomes"], aa_floor=aa_floor)
    any_sig = any(bool(m.get("significant")) for m in (cmp.get("metrics") or {}).values())
    return {
        "lesson_key": lesson_key,
        "run_id": run_rec["run_id"],
        "episodes": len(chosen),
        "metrics": cmp["metrics"],
        "no_effect": not any_sig,
    }


def rail_ablation_report(
    agent_root: Path | str,
    episodes: list[dict],
    *,
    rails: tuple[str, ...] | None = None,
    driver=None,
    aa_floor: dict[str, float] | None = None,
) -> dict:
    """Run read-only `RuntimePolicy` causal ablations; reports metrics and never creates automatic proposals."""
    root = Path(agent_root).resolve()
    chosen_rails = tuple(rails) if rails is not None else tuple(sorted(policy.ABLATIONS.keys()))
    chosen_eps = list(episodes)[:20]
    arms = [{"arm": "baseline"}, *({"arm": r, "policy": {"ablate": [r]}} for r in chosen_rails)]
    run_rec = replay.run(root, chosen_eps, arms, repetitions=1, driver=driver)

    rail_results: dict[str, dict] = {}
    lines = ["# Runtime Rail Ablation Report (Read-Only)", ""]
    for rail in chosen_rails:
        cmp = replay.compare_arms(
            run_rec["outcomes"],
            baseline_arm="baseline",
            candidate_arm=rail,
            aa_floor=aa_floor,
        )
        rail_results[rail] = cmp["metrics"]
        step_m = cmp["metrics"].get("steps") or {}
        lines.append(
            f"- `{rail}`: steps delta={step_m.get('mean_delta')} "
            f"(CI=[{step_m.get('ci95_low')}, {step_m.get('ci95_high')}], significant={step_m.get('significant')})"
        )
    return {
        "run_id": run_rec["run_id"],
        "rails": rail_results,
        "markdown": "\n".join(lines) + "\n",
    }
