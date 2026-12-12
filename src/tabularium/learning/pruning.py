"""Weekly pruning candidate detection, ledger-entry replay ablations, and read-only runtime rail ablations.

Retirement candidates are the digest's `RETIRE?` lines and a field on the dashboard's state; nothing here
modifies a file: only the owner's `drop it` verdict invokes `learning.retire`.
Runtime rail ablations (`RuntimePolicy`) are report-only and never auto-proposed.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from tabularium.core import policy
from tabularium.learning import learning, replay

MIN_MEASURED_CHECKS = 5


def retirement_candidates(agent_root: Path | str, chat: int) -> list[dict]:
    """Applied or verified lessons whose recorded checks say they do not help: more hurt than helped (at least two),
    or no better than even after five checks. The checks are the only evidence about one entry; how often its
    skill was loaded says nothing about the entry, so it is not counted."""
    candidates: list[dict] = []
    for key, d in learning._lessons(Path(agent_root).resolve(), chat, ("applied", "verified")):
        helped, hurt = int(d.get("helped") or 0), int(d.get("hurt") or 0)
        if (hurt > helped and hurt >= 2) or (helped + hurt >= MIN_MEASURED_CHECKS and hurt >= helped):
            candidates.append({"key": key, "title": (d.get("title") or "")[:200],
                               "method_path": str((d.get("applied") or {}).get("method_path") or ""),
                               "evidence": f"hurt {hurt}, helped {helped}"})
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
