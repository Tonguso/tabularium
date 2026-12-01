"""Isolated git worktrees for engineering tasks: zero live-folder collisions, clean rollback on cancel, atomic apply on accept."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from tabularium.core.agent_runtime import atomic_json
from tabularium.core import roster

WORKTREE_ENV = "AGENT_WORKTREE_MAP"
RUNTIME_DIRS = frozenset({"dashboard", "logs", ".release"})     # with the agents' own folders: never a worktree's repository


def _sha_or_none(path: Path):
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(cwd: Path, *args, timeout: int = 30):
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def find_git_repo(paths, home_dir: Path | None = None) -> Path | None:
    """Return the shared Git repository root when `paths` resolve inside a non-home Git checkout."""
    if not paths:
        return None
    home_resolved = Path(home_dir).resolve() if home_dir else None
    repos = set()
    for raw in paths:
        p = Path(str(raw)).resolve()
        probe = p if p.is_dir() else p.parent
        if not probe.exists():
            continue
        res = _git(probe, "rev-parse", "--show-toplevel")
        if res.returncode != 0 or not res.stdout.strip():
            return None
        top = Path(res.stdout.strip()).resolve()
        if home_resolved and top == home_resolved:
            return None
        if home_resolved and any(top == (home_resolved / d).resolve() for d in RUNTIME_DIRS | set(roster.agents())):
            return None
        head = _git(top, "rev-parse", "--verify", "HEAD")
        if head.returncode != 0:
            return None
        repos.add(top)
    return next(iter(repos)) if len(repos) == 1 else None


def _dirty_relpaths(repo: Path) -> list[str]:
    res = _git(repo, "status", "--porcelain", "-uall")
    if res.returncode != 0:
        return []
    rels = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].split(" -> ")[-1].strip().strip('"')
        if rel:
            rels.append(rel)
    return rels


def _committed_relpaths(repo: Path, base_commit: str) -> list[str]:
    """Paths changed by commits inside a task worktree (`base_commit..HEAD`), including deletions and both sides of renames."""
    if not base_commit:
        return []
    res = _git(repo, "diff", "--name-status", "--no-renames", base_commit, "HEAD")
    if res.returncode != 0:
        return []
    rels = []
    for line in res.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].strip():
            rels.append(parts[1].strip().strip('"'))
    return rels


def info_path(store, task_id: int) -> Path:
    return store.directory(int(task_id)) / "worktree.json"


def load_info(store, task_id: int) -> dict | None:
    p = info_path(store, task_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _extract_allowed_paths(store, task_id: int) -> list[str]:
    ctx = store.task_context(task_id)
    contract = ctx.get("contract") or {}
    if contract.get("allowed_paths"):
        return list(contract["allowed_paths"])
    try:
        req_text = store.get(task_id).get("request") or ""
        marker = "Engineering request contract"
        if marker in req_text:
            after = req_text.split(marker, 1)[1]
            start = after.find("{")
            end = after.rfind("}")
            if start != -1 and end > start:
                for line in after[start:].splitlines():
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        parsed = json.loads(line)
                        if parsed.get("allowed_paths"):
                            return list(parsed["allowed_paths"])
    except Exception:
        pass
    return []


def ensure_task_worktree(store, task_id: int, allowed_paths=None) -> dict | None:
    """Create (or return existing) isolated detached git worktree for `task_id` when `allowed_paths` is in a Git repo."""
    task_id = int(task_id)
    existing = load_info(store, task_id)
    if existing and existing.get("status") in ("active", "awaiting_owner") and Path(existing["worktree"]).is_dir():
        return existing
    if existing and existing.get("status") in ("merged", "discarded"):
        return None
    paths = list(allowed_paths or _extract_allowed_paths(store, task_id))
    repo = find_git_repo(paths, store.agent_dir.parent)
    if repo is None:
        return None
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    wt_dir = (store.agent_dir / "task_state" / "worktrees" / str(task_id)).resolve()
    if wt_dir.exists():
        _git(repo, "worktree", "remove", "--force", str(wt_dir))
        shutil.rmtree(wt_dir, ignore_errors=True)
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    add = _git(repo, "worktree", "add", "--detach", "--force", str(wt_dir), head)
    if add.returncode != 0:
        return None
    # Carry any pre-existing uncommitted files into the isolated worktree and record their starting hashes.
    initial_state = {}
    for rel in _dirty_relpaths(repo):
        src = repo / rel
        dst = wt_dir / rel
        initial_state[rel] = _sha_or_none(src)
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink(missing_ok=True)
    info = {
        "task_id": task_id,
        "repo": str(repo),
        "worktree": str(wt_dir),
        "base_commit": head,
        "initial_state": initial_state,
        "status": "active",
    }
    atomic_json(info_path(store, task_id), info)
    return info


@contextmanager
def activate_env(info: dict | None):
    """Temporarily set AGENT_WORKTREE_MAP in the current process."""
    if not info or info.get("status") != "active":
        yield
        return
    prev = os.environ.get(WORKTREE_ENV)
    mapping = {str(Path(info["repo"]).resolve()): str(Path(info["worktree"]).resolve())}
    os.environ[WORKTREE_ENV] = json.dumps(mapping)
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(WORKTREE_ENV, None)
        else:
            os.environ[WORKTREE_ENV] = prev


def active_map() -> dict[str, str]:
    raw = os.environ.get(WORKTREE_ENV)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(Path(k).resolve()): str(Path(v).resolve()) for k, v in data.items()} if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def remap_path(value, mapping: dict[str, str] | None = None) -> str:
    """Translate a canonical repo path to its isolated worktree path when an active mapping applies."""
    mapping = active_map() if mapping is None else mapping
    if not mapping or not value:
        return str(value)
    try:
        p = Path(str(value)).resolve()
    except (OSError, ValueError):
        return str(value)
    for repo_str, wt_str in mapping.items():
        repo_p, wt_p = Path(repo_str), Path(wt_str)
        if p == repo_p:
            return str(wt_p)
        if p.is_relative_to(repo_p):
            return str(wt_p / p.relative_to(repo_p))
    return str(value)


def remap_inputs(inputs: dict) -> dict:
    mapping = active_map()
    if not mapping or not isinstance(inputs, dict):
        return inputs
    out = dict(inputs)
    for key in ("path", "file_path", "cwd"):
        if out.get(key) and isinstance(out[key], str):
            out[key] = remap_path(out[key], mapping)
    if isinstance(out.get("paths"), list):
        out["paths"] = [remap_path(x, mapping) if isinstance(x, str) else x for x in out["paths"]]
    return out


def remap_command(command: str) -> tuple[str, str | None]:
    """Translate repo root references inside a shell command and return (command, default_cwd)."""
    mapping = active_map()
    if not mapping:
        return command, None
    cmd = str(command or "")
    default_cwd = None
    for repo_str, wt_str in mapping.items():
        if default_cwd is None and Path(wt_str).is_dir():
            default_cwd = wt_str
        cmd = cmd.replace(repo_str, wt_str)
        cmd = cmd.replace(repo_str.replace("\\", "/"), wt_str.replace("\\", "/"))
    return cmd, default_cwd


def resolve_for_task(store, task_id: int, path_value: str) -> str:
    """Map `path_value` into `task_id`'s unmerged worktree (if active or awaiting owner) for verification & hashing."""
    info = load_info(store, int(task_id))
    if not info or info.get("status") not in ("active", "awaiting_owner"):
        return str(path_value)
    wt = Path(info["worktree"])
    if not wt.is_dir():
        return str(path_value)
    return remap_path(path_value, {str(Path(info["repo"]).resolve()): str(wt.resolve())})


def discard_task(store, task_id: int) -> bool:
    """Roll back and delete the isolated worktree of `task_id` without touching the live repository."""
    info = load_info(store, int(task_id))
    if not info:
        return False
    repo, wt = Path(info["repo"]), Path(info["worktree"])
    if wt.exists():
        if repo.is_dir():
            _git(repo, "worktree", "remove", "--force", str(wt))
            _git(repo, "worktree", "prune")
        shutil.rmtree(wt, ignore_errors=True)
    info["status"] = "discarded"
    atomic_json(info_path(store, int(task_id)), info)
    return True


def hold_for_owner(store, task_id: int) -> bool:
    info = load_info(store, int(task_id))
    if not info or info.get("status") != "active":
        return False
    info["status"] = "awaiting_owner"
    atomic_json(info_path(store, int(task_id)), info)
    return True


def _base_file_bytes(repo: Path, base_commit: str, rel: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", f"{base_commit}:{rel.replace(chr(92), '/')}"],
        capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc.stdout if proc.returncode == 0 else None


def merge_task(store, task_id: int) -> dict:
    """Apply verified changes from `task_id`'s isolated worktree into the live repository, then remove the worktree."""
    info = load_info(store, int(task_id))
    if not info or info.get("status") not in ("active", "awaiting_owner"):
        return {"merged": False, "files": []}
    repo, wt = Path(info["repo"]), Path(info["worktree"])
    if not wt.is_dir():
        return {"merged": False, "files": []}
    initial_state = info.get("initial_state") or {}
    base_commit = info["base_commit"]
    candidates = set(_dirty_relpaths(wt)) | set(_committed_relpaths(wt, base_commit)) | set(initial_state.keys())
    to_write: dict[str, bytes] = {}
    to_delete: list[str] = []

    for rel in sorted(candidates):
        wt_file = wt / rel
        live_file = repo / rel
        wt_bytes = wt_file.read_bytes() if wt_file.is_file() else None
        live_bytes = live_file.read_bytes() if live_file.is_file() else None
        wt_sha = hashlib.sha256(wt_bytes).hexdigest() if wt_bytes is not None else None
        live_sha = hashlib.sha256(live_bytes).hexdigest() if live_bytes is not None else None
        base_bytes = _base_file_bytes(repo, base_commit, rel)
        norm = lambda b: b.replace(b"\r\n", b"\n") if b is not None else None
        if rel in initial_state:
            start_sha = initial_state[rel]
            wt_unchanged = (wt_sha == start_sha)
            live_unchanged = (live_sha == start_sha)
        else:
            start_sha = hashlib.sha256(base_bytes).hexdigest() if base_bytes is not None else None
            wt_unchanged = (norm(wt_bytes) == norm(base_bytes))
            live_unchanged = (norm(live_bytes) == norm(base_bytes))
        if wt_unchanged:
            continue  # Worker did not modify this file.
        if wt_bytes is None:
            if live_bytes is not None and not live_unchanged:
                raise ValueError(f"Merge conflict on {rel}: deleted in task worktree while modified in live repository.")
            to_delete.append(rel)
            continue
        if live_unchanged or norm(live_bytes) == norm(wt_bytes):
            to_write[rel] = wt_bytes
            continue
        # Both worker and live repo modified the same file: attempt clean 3-way git merge-file.
        if base_bytes is None or live_bytes is None or rel in initial_state:
            raise ValueError(f"Merge conflict on {rel}: modified concurrently in live repository and task worktree.")
        with tempfile.TemporaryDirectory() as mtmp:
            mp = Path(mtmp)
            ours, base, theirs = mp / "live", mp / "base", mp / "wt"
            ours.write_bytes(norm(live_bytes))
            base.write_bytes(norm(base_bytes))
            theirs.write_bytes(norm(wt_bytes))
            mres = subprocess.run(["git", "merge-file", "-p", str(ours), str(base), str(theirs)],
                                  capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if mres.returncode != 0:
                raise ValueError(f"Merge conflict on {rel}: concurrent overlapping edits; worktree kept at {wt}.")
            to_write[rel] = mres.stdout

    applied = []
    for rel, data in to_write.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_dst = dst.with_name(dst.name + f".tmp_{os.getpid()}")
        tmp_dst.write_bytes(data)
        tmp_dst.replace(dst)
        applied.append(rel)
    for rel in to_delete:
        (repo / rel).unlink(missing_ok=True)
        applied.append(rel)

    _git(repo, "worktree", "remove", "--force", str(wt))
    _git(repo, "worktree", "prune")
    shutil.rmtree(wt, ignore_errors=True)
    info["status"] = "merged"
    info["merged_files"] = applied
    atomic_json(info_path(store, int(task_id)), info)
    return {"merged": True, "files": applied}
