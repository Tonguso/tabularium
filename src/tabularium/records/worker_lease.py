"""Cross-platform OS file lease for workers, launchers and recovery."""
import os
from pathlib import Path
from tabularium.core import execution_host
from tabularium.records import sqlite_db, lifecycle


class WorkerLease:
    def __init__(self, path):
        self.path = path
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        self.handle = os.fdopen(fd, "r+b")
        if not execution_host.try_lock_fd(fd):
            self.handle.close()
            self.handle = None
            return False
        return True

    def close(self):
        if self.handle is not None:
            try:
                execution_host.unlock_fd(self.handle.fileno())
            finally:
                self.handle.close()
                self.handle = None


def busy(path):
    """Non-mutating OS lock check: never creates missing task directories or empty `worker.lock` files."""
    p = Path(path)
    if not p.is_file():
        return False
    fd = None
    try:
        fd = os.open(p, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        if not execution_host.try_lock_fd(fd):
            return True
        execution_host.unlock_fd(fd)
        return False
    finally:
        os.close(fd)


def active_lock_count(agent_dir, *, recent_seconds: float = 600.0) -> int:
    """Count live OS worker leases for `agent_dir` by querying active/recent rows in `jobs.sqlite3` instead of
    globbing thousands of historical task folders."""
    import time
    bg = Path(agent_dir) / "task_state" / "background"
    if not bg.is_dir():
        return 0
    jobs_db = bg / "jobs.sqlite3"
    if not jobs_db.is_file():
        return sum(busy(p) for p in bg.glob("*/worker.lock"))
    con = sqlite_db.connect(jobs_db, readonly=True, timeout=3, row_factory=None)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
        if not cols:
            return sum(busy(p) for p in bg.glob("*/worker.lock"))
        marks = ",".join("?" for _ in lifecycle.WORKING)
        if "updated" in cols:
            rows = con.execute(
                f"SELECT id FROM tasks WHERE status IN ({marks}) OR coalesce(updated,0) >= ?",
                (*lifecycle.WORKING, time.time() - recent_seconds),
            ).fetchall()
        else:
            rows = con.execute(f"SELECT id FROM tasks WHERE status IN ({marks})", lifecycle.WORKING).fetchall()
    except Exception:
        return sum(busy(p) for p in bg.glob("*/worker.lock"))
    finally:
        con.close()
    return sum(busy(bg / str(r[0]) / "worker.lock") for r in rows)
