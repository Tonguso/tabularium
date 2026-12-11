"""Single-source-of-truth layer registry and self-modification boundary for harness learning.

Classifies every targetable file into a text/config layer (`skill`, `identity_ledger`, `delegation_contract`),
a code layer (`tool_description`, `memory_retrieval`, `context_management`, `control_flow`),
`protected` (evaluation, trials, approval, release, watchdog, boundary, persisted storage schemas, and their tests),
or `excluded` (`POLICY.md`, identity prose outside `## Lessons`, model routing, and owner decisions/preferences).
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from pathlib import Path

from tabularium.paths import PACKAGE


@dataclass(frozen=True)
class Layer:
    name: str
    route: str  # "text" | "code"
    path: Path


class ProtectedTargetError(ValueError):
    """Raised when a lesson or merge targets a `layers.PROTECTED` file or test."""


class ExcludedTargetError(ValueError):
    """Raised when a lesson targets an `EXCLUDED` file or section."""


LAYERS: dict[str, dict[str, str]] = {
    "skill": {"route": "text", "trial": "skill_cases+replay"},
    "identity_ledger": {"route": "text", "trial": "replay"},
    "delegation_contract": {"route": "text", "trial": "delegation_replay"},
    "tool_description": {"route": "code", "trial": "snapshot_replay+suites"},
    "memory_retrieval": {"route": "code", "trial": "snapshot_replay+ablation"},
    "context_management": {"route": "code", "trial": "snapshot_replay+suites"},
    "control_flow": {"route": "code", "trial": "snapshot_replay+suites"},
    "protected": {"route": "report_only", "trial": "none"},
    "excluded": {"route": "forbidden", "trial": "none"},
}

# Relative POSIX paths from repository root (`<repo>/...`).
# Covers evaluation & trials, approval & verdicts, release/worktree/supervisor/watchdog safety machinery,
# policy/boundary/command-guard/envelope rails, and persisted SQLite/record schema definitions.
PROTECTED: frozenset[str] = frozenset(
    {
        "src/tabularium/learning/trials.py",
        "src/tabularium/learning/regression.py",
        "src/tabularium/learning/lesson_cases.py",
        "src/tabularium/learning/correction_eval.py",
        "src/tabularium/learning/review_exam.py",
        "src/tabularium/learning/injection_exam.py",
        "src/tabularium/learning/interaction_eval.py",
        "src/tabularium/learning/benchmark_cases.json",
        "src/tabularium/learning/tabularium_bench.json",
        "src/tabularium/learning/replay.py",
        "src/tabularium/learning/layers.py",
        "src/tabularium/learning/code_changes.py",
        "src/tabularium/learning/pruning.py",
        "src/tabularium/learning/learning.py",
        "src/tabularium/records/task_decisions.py",
        "src/tabularium/records/worktree.py",
        "src/tabularium/records/verification.py",
        "src/tabularium/records/project_store.py",
        "src/tabularium/records/sqlite_db.py",
        "src/tabularium/records/outbox.py",
        "src/tabularium/core/parked_actions.py",
        "src/tabularium/core/boundary.py",
        "src/tabularium/core/command_guard.py",
        "src/tabularium/core/policy.py",
        "src/tabularium/core/reply_envelope.py",
        "src/tabularium/dashboard/server.py",
        "src/tabularium/ops/release.py",
        "src/tabularium/ops/supervisor.py",
        "src/tabularium/ops/watchdog.py",
        "src/tabularium/ops/agent_control.py",
    }
)

PROTECTED_TESTS: frozenset[str] = frozenset(
    {
        "tests/test_lessons.py",
        "tests/test_lessons_dockets.py",
        "tests/test_lessons_methods.py",
        "tests/test_lesson_cases.py",
        "tests/test_trials.py",
        "tests/test_self_driving_trials.py",
        "tests/test_correction_eval.py",
        "tests/test_regression.py",
        "tests/test_replay.py",
        "tests/test_layers_and_delegation_trials.py",
        "tests/test_anti_overfit_trials.py",
        "tests/test_self_code_route_and_watchdog.py",
        "tests/test_pruning.py",
        "tests/test_reply_envelope.py",
        "tests/test_no_names_in_the_package.py",
        "tests/test_first_principles_architecture.py",
        "tests/test_strong_language.py",
    }
)

EXCLUDED_FILENAMES: frozenset[str] = frozenset(
    {
        "policy.md",
        "routing.json",
        "routing_override.json",
        "memory.md",
    }
)

MEMORY_RETRIEVAL_PATHS: frozenset[str] = frozenset(
    {
        "src/tabularium/memory/memory_context.py",
        "src/tabularium/memory/conversation_recall.py",
        "src/tabularium/memory/semantic_index.py",
        "src/tabularium/delegation/delegation_contract.py",
    }
)

CONTEXT_MANAGEMENT_PATHS: frozenset[str] = frozenset(
    {
        "src/tabularium/core/context_window.py",
        "src/tabularium/core/request_context.py",
    }
)

TOOL_DESCRIPTION_PATHS: frozenset[str] = frozenset(
    {
        "src/tabularium/core/tool_schemas.py",
        "src/tabularium/core/deferred_tools.py",
    }
)


def _default_repo_root() -> Path:
    # PACKAGE is <repo>/src/tabularium
    return PACKAGE.parent.parent.resolve()


def normalize_rel_path(path: Path | str, repo_root: Path | str | None = None) -> str:
    """Return normalized POSIX path relative to `repo_root` when inside it, else normalized POSIX string."""
    p = Path(path)
    base = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    if p.is_absolute():
        resolved = p.resolve()
        if resolved.is_relative_to(base):
            return resolved.relative_to(base).as_posix()
        return resolved.as_posix()
    clean = p.as_posix().lstrip("./")
    resolved_candidate = (base / clean).resolve()
    if resolved_candidate.is_relative_to(base):
        return resolved_candidate.relative_to(base).as_posix()
    return clean


def is_protected_path(path: Path | str, repo_root: Path | str | None = None) -> bool:
    rel = normalize_rel_path(path, repo_root=repo_root)
    rel_low = rel.lower()
    all_protected = {x.lower() for x in (PROTECTED | PROTECTED_TESTS)}
    if rel_low in all_protected:
        return True
    # Also match package-relative forms when a snapshot or caller passes `tabularium/...`
    if not rel_low.startswith("src/") and f"src/{rel_low}" in all_protected:
        return True
    return False


def in_lessons_section(text: str, passage: str) -> bool:
    """True when `passage` occurs inside the `## Lessons` markdown section of `text`."""
    if not passage:
        return True
    pos = text.find(passage)
    if pos < 0:
        return False
    m = re.search(r"(?m)^##\s+Lessons\b[^\n]*$", text)
    if not m or pos < m.start():
        return False
    next_h = re.search(r"(?m)^#{1,2}\s+(?!Lessons\b)[^\n]+$", text[m.end() :])
    if next_h and pos >= m.end() + next_h.start():
        return False
    return True


def write_protected_report(
    agent_root: Path | str,
    lesson_key: str,
    target_path: Path | str,
    reason: str,
) -> Path:
    """Write `<agent>/task_state/change_specs/<key>/protected_report.md` when a lesson hits `PROTECTED` code."""
    folder = Path(agent_root).resolve() / "task_state" / "change_specs" / str(lesson_key)
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / "protected_report.md"
    lines = [
        f"# Protected Layer Report — `{lesson_key}`",
        "",
        f"- Target: `{target_path}`",
        f"- Boundary decision: `{reason}`",
        "",
        "This target sits inside `layers.PROTECTED` (evaluation, approval, safety, or persisted schema boundary) "
        "and cannot be modified through any agent lesson path. Review and decide outside the self-modification flow.",
    ]
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def infer_layer(root: Path | str, method_path: Path | str) -> str:
    """Best-effort layer name for an existing stored proposal path without raising."""
    agent_root = Path(root).resolve()
    p = Path(method_path)
    method = (p if p.is_absolute() else agent_root / p).resolve()
    if method.name.lower() in EXCLUDED_FILENAMES:
        return "excluded"
    if method == agent_root / "SKILL.md":
        return "identity_ledger"
    work_deleg = agent_root / "skills" / "work-delegation"
    if method.is_relative_to(work_deleg):
        return "delegation_contract"
    if method.is_relative_to(agent_root / "skills"):
        return "skill"
    if is_protected_path(method):
        return "protected"
    rel = normalize_rel_path(method)
    if rel in TOOL_DESCRIPTION_PATHS:
        return "tool_description"
    if rel in MEMORY_RETRIEVAL_PATHS:
        return "memory_retrieval"
    if rel in CONTEXT_MANAGEMENT_PATHS:
        return "context_management"
    if rel.startswith("src/tabularium/"):
        return "control_flow"
    return "excluded"


def target(
    root: Path | str,
    method_path: Path | str,
    anchor: str = "",
    *,
    allow_new_check: bool = False,
    allow_code: bool = False,
    lesson_key: str | None = None,
    repo_root: Path | str | None = None,
) -> Layer:
    """Validate `method_path` (and optional `anchor`) against the single-source-of-truth layer registry."""
    agent_root = Path(root).resolve()
    raw = Path(method_path)
    repo_base = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    if raw.is_absolute():
        method = raw.resolve()
    elif str(method_path).replace("\\", "/").startswith(("src/tabularium/", "tests/")):
        method = (repo_base / raw).resolve()
    else:
        method = (agent_root / raw).resolve()

    if method.name.lower() in EXCLUDED_FILENAMES:
        raise ExcludedTargetError(f"{method.name} is excluded from lesson edits.")

    if is_protected_path(method, repo_root=repo_base):
        msg = f"{normalize_rel_path(method, repo_root=repo_base)} is in layers.PROTECTED and cannot be changed by a lesson."
        if lesson_key:
            write_protected_report(agent_root, lesson_key, method, msg)
        raise ProtectedTargetError(msg)

    if method == agent_root / "SKILL.md":
        if not method.is_file():
            raise ValueError("Agent SKILL.md does not exist.")
        if anchor:
            body = method.read_text(encoding="utf-8", errors="replace")
            if not in_lessons_section(body, anchor):
                raise ExcludedTargetError(
                    "Edits to the identity file outside its `## Lessons` section are excluded from lesson changes."
                )
        return Layer("identity_ledger", "text", method)

    skills_dir = agent_root / "skills"
    if method.is_relative_to(skills_dir):
        work_deleg = skills_dir / "work-delegation"
        layer_name = "delegation_contract" if method.is_relative_to(work_deleg) else "skill"
        if allow_new_check and method.suffix.lower() == ".py":
            return Layer(layer_name, "text", method)
        if not method.is_file():
            raise ValueError(f"method_path {method} must be an existing file under this agent's skills folder.")
        return Layer(layer_name, "text", method)

    rel = normalize_rel_path(method, repo_root=repo_base)
    if rel.startswith("src/tabularium/") and method.is_file():
        if not allow_code:
            raise ValueError(
                f"{rel} is a runtime code layer; propose a code change spec rather than a direct text edit."
            )
        if anchor:
            code_body = method.read_text(encoding="utf-8", errors="replace")
            if anchor not in code_body:
                raise ValueError(f"Code anchor not found in {rel}.")
        if rel in TOOL_DESCRIPTION_PATHS:
            return Layer("tool_description", "code", method)
        if rel in MEMORY_RETRIEVAL_PATHS:
            return Layer("memory_retrieval", "code", method)
        if rel in CONTEXT_MANAGEMENT_PATHS:
            return Layer("context_management", "code", method)
        return Layer("control_flow", "code", method)

    raise ValueError("method_path is outside the layer registry.")
