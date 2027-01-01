"""One boundary for every tool that takes a path (2026-11-12).

An agent reads and writes inside its own folder and the work roots the owner declared for it in agent.toml
(work_roots); never another agent's folder, never the home's own files (.env, POLICY.md, the dashboard's state).
Inside its own folder the file tools do not write memory.md (the memory tool does, with a quote) or a skill (a skill
changes only on the owner's word). Until today read_file and write_file took any path: the private agent's memory was
readable by the others, and a turn that had read outside content could write the PowerShell profile that every later command loaded.
"""
from tabularium.core import roster
from pathlib import Path
from tabularium.core.outcome import Refused

PATH_INPUTS = ("path", "file_path", "paths")
WRITERS = {"write_file", "edit_file"}


def _resolve(agent, value):
    p = Path(str(value))
    if not p.is_absolute():
        p = Path(agent.AGENT_DIR) / p
    return p.resolve()


def refusal(agent, value, write=False):
    """Refused(...) when `value` lies outside the agent's boundary; None when the path may be used."""
    own = Path(agent.AGENT_DIR).resolve()
    home = own.parent
    try:
        p = _resolve(agent, value)
    except (OSError, ValueError):
        return Refused(f"Not a usable path: {value}")
    if p == own or p.is_relative_to(own):
        if write and (p == own / "memory.md" or p == own / "SKILL.md" or p.is_relative_to(own / "skills")):
            return Refused(f"Memory changes go through the memory tool; a skill changes only on {roster.owner()}'s approval of a lesson.")
        return None
    from tabularium.records import worktree
    active_wt = worktree.active_map()
    if active_wt:
        remapped = Path(worktree.remap_path(str(p), active_wt)).resolve()
        if remapped != p and remapped.is_relative_to(own / "task_state" / "worktrees"):
            if not write:
                return None
            from tabularium.learning import layers
            if layers.is_protected_path(p, repo_root=home):
                return Refused(f"Protected boundary: {p} is in layers.PROTECTED and cannot be modified by an agent worktree.")
            tid = getattr(agent, "BACKGROUND_TASK_ID", "")
            wt_info = worktree.load_info(agent._background, int(tid)) if str(tid).isdigit() and getattr(agent, "_background", None) else None
            allowed = [Path(a).resolve() for a in ((wt_info or {}).get("allowed_paths") or ())]
            if allowed and any(p == a or p.is_relative_to(a) for a in allowed):
                return None
            return Refused(f"Outside this task worktree's allowed_paths: {p}.")
    if not write and getattr(getattr(agent.config, "role", None), "learns", False):
        if (
            p.is_relative_to(home / "src" / "tabularium")
            or p.is_relative_to(home / "tests")
            or p.is_relative_to(home / "skills")
            or p.is_relative_to(home / "scripts")
        ):
            return None
    if write and p.is_relative_to(home / "skills"):
        return Refused(f"Memory changes go through the memory tool; a skill changes only on {roster.owner()}'s approval of a lesson.")
    roots = [Path(r).resolve() for r in getattr(agent.config, "work_roots", ())]
    if any(p == r or p.is_relative_to(r) for r in roots) and not (p == home or p.is_relative_to(home)):
        return None
    shown = ", ".join(str(r) for r in roots) or "none declared"
    return Refused(f"Outside this agent's boundary: {p}. It may use its own folder ({own}) and its work roots ({shown}); "
                   f"never another agent's folder or the home's own files. Ask {roster.owner()} to add a work root in agent.toml if the work needs it.")


def writable_roots(agent, extra_cwd=None) -> list[Path]:
    """Resolved directories a worker process may write to under OS sandboxing (`execution_host.shell_argv`)."""
    own = Path(agent.AGENT_DIR).resolve()
    home = own.parent
    roots = [own / sub for sub in ("task_state", "scratch", "reports", "attachments") if (own / sub).exists()]
    if not roots:
        roots = [own]
    for raw in getattr(agent.config, "work_roots", ()):
        try:
            rp = Path(raw).resolve()
            if rp != home and not rp.is_relative_to(home):
                roots.append(rp)
        except (OSError, ValueError):
            continue
    if extra_cwd:
        try:
            roots.append(Path(extra_cwd).resolve())
        except (OSError, ValueError):
            pass
    return list(dict.fromkeys(roots))


def check(agent, name, inputs):
    """The guard execute_tool runs for every tool: each path input checked, write tools checked as writes. A write by
    a coordinator's own background worker outside its folder is allowed and marked on the task (2026-11-15)."""
    own = Path(agent.AGENT_DIR).resolve()
    for key in PATH_INPUTS:
        value = inputs.get(key)
        if not value:
            continue
        for item in (value if isinstance(value, (list, tuple)) else [value]):
            held = refusal(agent, item, write=name in WRITERS)
            if held:
                return held
            if name in WRITERS and agent.BACKGROUND_TASK_ID and getattr(getattr(agent.config, "role", None), "delegates", False):
                p = _resolve(agent, item)
                if not (p == own or p.is_relative_to(own)):
                    folder = Path(*p.parts[:2]) if len(p.parts) > 1 else p
                    try:
                        agent._background.note_self_work(int(agent.BACKGROUND_TASK_ID), folder)
                    except (ValueError, AttributeError, OSError):
                        pass
    return None
