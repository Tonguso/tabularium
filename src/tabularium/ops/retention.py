"""Retention: nothing on disk grows forever (2026-10-11).

Run daily by the supervisor (python retention.py sweeps once by hand). Every action is appended to logs/retention.log.
Rules, oldest-first, sizes measured before acting:

- Trials: directories under <agent>/scratch named tools_trial, trials, node_modules, .venv or ending in _venv are
  throwaway installs (a 2.3 GB document-conversion trial sat under the coordinator's scratch on 2026-10-10), and so are
  smoke_* test folders at any depth under scratch. Older than TRIAL_DAYS: deleted. A tool that is meant to stay
  lives under <agent>/tools or D:\\Agents\\tools, never in scratch.
- Finished background tasks: <agent>/task_state/background/<id> older than TASK_DAYS (and finished, cancelled or superseded in jobs.sqlite3)
  is zipped to <agent>/task_state/background/archive/<id>.zip and the folder removed. The job row stays, so the
  dashboard still lists it; a result file that is gone reads as 'archived'.
- Context archives: files under <agent>/context_archive older than ARCHIVE_DAYS are zipped per month into
  <agent>/context_archive/<chat>/<YYYY-MM>.zip and removed.
Nothing here touches memory, skills, reports, logs or code.
"""
from tabularium.paths import home as _home
import json, shutil, sqlite3, time, zipfile
import os
from pathlib import Path
from tabularium.core import roster
from tabularium.records import lifecycle, sqlite_db
from tabularium.records.worker_lease import busy as lease_busy

ROOT = _home()
TRIAL_DAYS, TASK_DAYS, ARCHIVE_DAYS = 7, 14, 30
EVAL_TASK_DAYS = 1
TRIAL_NAMES = ("tools_trial", "trials", "node_modules", ".venv")
LOG = ROOT / "logs" / "retention.log"


def _log(line):
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")


def _linked(p):
    return p.is_symlink() or getattr(p, 'is_junction', lambda: False)()


def _inventory(folder):
    """Do not follow links, enter repositories or silently omit unreadable files."""
    files = {}
    todo = [folder]
    while todo:
        current = todo.pop()
        for p in current.iterdir():
            if p.name.lower() == '.git' or _linked(p):
                return None
            if p.is_dir():
                todo.append(p)
            elif p.is_file():
                stat = p.stat()
                files[p] = stat.st_size, stat.st_mtime_ns
            else:
                return None
    return files


def _old(folder, now, days):
    if not folder.is_dir() or _linked(folder) or folder.resolve() != folder.absolute():
        return None
    files = _inventory(folder)
    if files is None:
        return None
    newest = max((t / 1e9 for _, t in files.values()), default=folder.stat().st_mtime)
    return files if now - newest > days * 86400 else None


def _states(base):
    jobs = base / 'jobs.sqlite3'
    if not jobs.is_file():
        return {}
    db = sqlite_db.connect(jobs, readonly=True, timeout=5, row_factory=None)
    try:
        return dict(db.execute('SELECT id,status FROM tasks'))
    finally:
        db.close()


def _trials(scratch):
    for folder, dirs, _ in os.walk(scratch):
        here = Path(folder)
        if (here / '.git').exists():
            dirs.clear()
            continue
        for name in dirs.copy():
            p = here / name
            if _linked(p):
                dirs.remove(name)
            elif name.startswith('smoke_') or (here == scratch and
                    (name in TRIAL_NAMES or name.endswith('_venv'))):
                dirs.remove(name)
                yield p


CLOSED = set(lifecycle.AT_REST) - set(lifecycle.STOPPED)


def sweep_trials(root, now, days=TRIAL_DAYS):
    actions = []
    for agent in roster.agents():
        own = Path(root) / agent
        scratch = own / 'scratch'
        if not scratch.is_dir() or _linked(scratch):
            continue
        try:
            # Legacy trials have no task id. They cannot be assumed abandoned during open work.
            if any(s not in CLOSED for s in _states(own / 'task_state/background').values()):
                continue
            for folder in _trials(scratch):
                files = _old(folder, now, days)
                if files is not None and _inventory(folder) == files:
                    shutil.rmtree(folder)
                    actions.append(f'deleted trial {folder}')
        except (OSError, sqlite3.Error):
            continue
    return actions


def sweep_tasks(root, now, days=TASK_DAYS):
    actions = []
    for agent in roster.agents():
        base = Path(root) / agent / 'task_state/background'
        archive = base / 'archive'
        try:
            states = _states(base)
        except sqlite3.Error:
            continue
        if not states:
            continue
        for folder in base.iterdir():
            if not folder.name.isascii() or not folder.name.isdecimal():
                continue
            number = int(folder.name)
            state = states.get(number)
            if state not in CLOSED or str(number) != folder.name:
                continue
            target = archive / f'{number}.zip'
            temp = target.with_suffix('.zip.tmp')
            try:
                # 1. Clean resurrected zombie directories left behind by pre-0.9.25 `busy()` when archive/<id>.zip already exists
                if target.exists():
                    inv = _inventory(folder)
                    if inv is not None and set(inv) <= {folder / 'worker.lock'} and not lease_busy(folder / 'worker.lock'):
                        shutil.rmtree(folder)
                        actions.append(f'removed resurrected lock folder {folder}')
                    continue
                # 2. Settled `[Evaluation ...]` / `[Calibration ...]` scratch runs prune after 24h without creating thousands of .zips
                ctx_file = folder / 'context.json'
                is_eval_run = False
                if ctx_file.is_file():
                    try:
                        c_obj = json.loads(ctx_file.read_text(encoding='utf-8'))
                        is_eval_run = bool(isinstance(c_obj, dict) and (c_obj.get('trial') or c_obj.get('eval')))
                    except (OSError, ValueError):
                        is_eval_run = False
                if is_eval_run:
                    eval_files = _old(folder, now, EVAL_TASK_DAYS)
                    if eval_files is not None and not lease_busy(folder / 'worker.lock') and _inventory(folder) == eval_files and _states(base).get(number) == state:
                        shutil.rmtree(folder)
                        actions.append(f'pruned settled eval task {folder}')
                    continue
                files = _old(folder, now, days)
                if files is None or _linked(archive) or target.exists() or temp.exists():
                    continue
                archive.mkdir(exist_ok=True)
                stream = zipfile.ZipFile(temp, 'x', zipfile.ZIP_DEFLATED)
                try:
                    for p in files:
                        stream.write(p, p.relative_to(folder).as_posix())
                finally:
                    stream.close()
                stream = zipfile.ZipFile(temp)
                try:
                    intact = len(stream.infolist()) == len(files) and stream.testzip() is None
                finally:
                    stream.close()
                if not intact or _inventory(folder) != files or _states(base).get(number) != state:
                    temp.unlink()
                    continue
                temp.replace(target)
                shutil.rmtree(folder)
                actions.append(f'archived task {agent}/{number} ({target.stat().st_size // 1_000_000} MB zip)')
            except (OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
                actions.append(f'kept task archive or source for {agent}/{number}: {type(exc).__name__}')
    return actions


def sweep_context_archives(root, now, days=ARCHIVE_DAYS):
    actions = []
    for agent in roster.agents():
        base = Path(root) / agent / "context_archive"
        if not base.exists():
            continue
        for chat in base.iterdir():
            if not chat.is_dir():
                continue
            buckets = {}
            for f in chat.iterdir():
                if f.is_file() and f.suffix != ".zip" and (now - f.stat().st_mtime) / 86400 > days:
                    buckets.setdefault(time.strftime("%Y-%m", time.localtime(f.stat().st_mtime)), []).append(f)
            for month, files in buckets.items():
                target = chat / f"{month}.zip"
                size = sum(f.stat().st_size for f in files)
                with zipfile.ZipFile(target, "a", zipfile.ZIP_DEFLATED) as z:
                    for f in files:
                        z.write(f, f.name)
                for f in files:
                    f.unlink(missing_ok=True)
                actions.append(f"archived {len(files)} context files {agent}/{chat.name}/{month} ({size // 1_000_000} MB)")
    return actions


def sweep(root=ROOT, now=None):
    now = now or time.time()
    actions = sweep_trials(root, now) + sweep_tasks(root, now) + sweep_context_archives(root, now)
    for a in actions:
        _log(a)
    if not actions:
        _log("sweep: nothing to do")
    return actions


if __name__ == "__main__":
    for line in sweep():
        print(line)
