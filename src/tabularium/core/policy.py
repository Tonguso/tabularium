"""Explicit mechanism policy for runtime rails and controlled causal ablations (`tabularium eval --ablate`).

Production always runs `RuntimePolicy()` with every rail active. Disposable evaluation workers
can disable one named mechanism at a time via `from_ablations(...)` (or `TABULARIUM_ABLATE`)
so each design principle in the white paper can be measured by controlled causal ablation with
paired bootstrap confidence intervals, with zero scattered ad-hoc environment checks.
"""
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
import os
import random
import threading

_THREAD_POLICY = threading.local()


@dataclass(frozen=True)
class RuntimePolicy:
    verify_promises: bool = True
    verify_dead_end: bool = True
    verify_coverage: bool = True
    verify_citations: bool = True
    verify_shadow_file: bool = True
    verify_cross_provider: bool = True
    verify_external_egress: bool = True
    pin_contract: bool = True
    hybrid_recall: bool = True
    lesson_hints: bool = True


ABLATIONS: dict[str, str] = {
    "no-promise-gate": "verify_promises",
    "no-dead-end-gate": "verify_dead_end",
    "no-coverage-gate": "verify_coverage",
    "no-citation-gate": "verify_citations",
    "no-shadow-check": "verify_shadow_file",
    "no-cross-provider-disprover": "verify_cross_provider",
    "no-egress-gate": "verify_external_egress",
    "no-contract-pin": "pin_contract",
    "no-hybrid-recall": "hybrid_recall",
    "no-lesson-hints": "lesson_hints",
}


def from_ablations(names) -> RuntimePolicy:
    if isinstance(names, str):
        items = [x.strip() for x in names.split(",") if x.strip()]
    else:
        items = [str(x).strip() for x in (names or ()) if str(x).strip()]
    unknown = [x for x in items if x not in ABLATIONS]
    if unknown:
        raise ValueError(f"Unknown ablation(s): {', '.join(unknown)}. Valid: {', '.join(sorted(ABLATIONS))}")
    overrides = {ABLATIONS[x]: False for x in items}
    return replace(RuntimePolicy(), **overrides) if overrides else RuntimePolicy()


@contextmanager
def ablation_scope(names):
    """Thread-safe in-process `RuntimePolicy` override without mutating global `os.environ`."""
    prev = getattr(_THREAD_POLICY, "policy", None)
    _THREAD_POLICY.policy = from_ablations(names)
    try:
        yield _THREAD_POLICY.policy
    finally:
        _THREAD_POLICY.policy = prev


def current(agent=None) -> RuntimePolicy:
    if agent is not None:
        explicit = getattr(agent, "policy", None)
        if isinstance(explicit, RuntimePolicy):
            return explicit
    scoped = getattr(_THREAD_POLICY, "policy", None)
    if isinstance(scoped, RuntimePolicy):
        return scoped
    raw = os.environ.get("TABULARIUM_ABLATE", "").strip()
    return from_ablations(raw) if raw else RuntimePolicy()


def to_dict(policy: RuntimePolicy) -> dict[str, bool]:
    return {f.name: bool(getattr(policy, f.name)) for f in fields(policy)}


def paired_bootstrap_ci(
    before_scores: list[float],
    after_scores: list[float],
    *,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict:
    """Paired bootstrap mean delta and 95% confidence interval (`after - before`) over shared cases."""
    if len(before_scores) != len(after_scores) or not before_scores:
        return {"n": 0, "mean_delta": None, "ci95_low": None, "ci95_high": None}
    n = len(before_scores)
    diffs = [float(a) - float(b) for b, a in zip(before_scores, after_scores)]
    mean_delta = sum(diffs) / n
    if n == 1:
        val = round(mean_delta, 4)
        return {"n": 1, "mean_delta": val, "ci95_low": val, "ci95_high": val}
    rng = random.Random(seed)
    samples = []
    for _ in range(max(100, int(n_boot))):
        draw = [diffs[rng.randrange(n)] for _ in range(n)]
        samples.append(sum(draw) / n)
    samples.sort()
    lo = samples[int(0.025 * len(samples))]
    hi = samples[min(len(samples) - 1, int(0.975 * len(samples)))]
    return {
        "n": n,
        "mean_delta": round(mean_delta, 4),
        "ci95_low": round(lo, 4),
        "ci95_high": round(hi, 4),
    }
