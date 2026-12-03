"""Unified SQLite connection policy for Tabularium stores.

Every persistent SQLite database opens in Write-Ahead Logging (WAL) mode with `synchronous=NORMAL`
and a 30-second C-level `busy_timeout`, eliminating reader-writer blocking and short-timeout lock
errors across parallel worker pools and live dashboard polls. `write_tx` acquires `BEGIN IMMEDIATE`
upfront so concurrent read-modify-write paths queue cleanly instead of deadlocking on DEFERRED upgrades.
"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3


def connect(path, *, readonly: bool = False, timeout: float = 30.0, row_factory=sqlite3.Row) -> sqlite3.Connection:
    raw = str(path)
    is_uri = raw.startswith("file:")
    is_ro = readonly or "mode=ro" in raw
    ms = max(1000, int(timeout * 1000))
    if is_ro and not is_uri and raw != ":memory:":
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        db = sqlite3.connect(raw if is_uri or raw == ":memory:" else Path(path), uri=is_uri, timeout=timeout)
    try:
        db.execute(f"PRAGMA busy_timeout = {ms}")
        if not is_ro and raw != ":memory:" and "mode=memory" not in raw:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error:
        pass
    if row_factory is not None:
        db.row_factory = row_factory
    return db


@contextmanager
def write_tx(path, *, timeout: float = 30.0, row_factory=sqlite3.Row):
    """Open a connection and acquire a write lock immediately (`BEGIN IMMEDIATE`), committing on clean exit."""
    db = connect(path, timeout=timeout, row_factory=row_factory)
    db.isolation_level = None
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        if db.in_transaction:
            db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        db.close()
