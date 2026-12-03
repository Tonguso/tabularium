"""Cross-platform OS file lease for workers, launchers and recovery."""
import os
from tabularium.core import execution_host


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
    lease = WorkerLease(path)
    try:
        return not lease.acquire()
    finally:
        lease.close()
