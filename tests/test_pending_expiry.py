import sqlite3
import time
from contextlib import closing

import pytest

from tabularium.records import task_decisions
from tabularium.records.background_runtime import TaskStore


pytestmark = pytest.mark.xfail(strict=True, reason='protected change pending Hogan', raises=AssertionError)


@pytest.fixture
def stale(tmp_path):
    store = TaskStore(tmp_path)
    key = task_decisions.park_action(store, 1, 'execute_command', {'command': 'pwd'}, 'Approve?')['id']
    then = time.time() - 8 * 86400
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute('UPDATE decisions SET created=?, updated=? WHERE id=?', (then, then, key))
    return store, key


def test_late_yes_cannot_claim_before_sweep(stale):
    store, key = stale
    assert not task_decisions.settle_action(store, 1, key, True, 'message:99')
    with closing(sqlite3.connect(store.database)) as db:
        state, answer = db.execute('SELECT state,answer FROM decisions WHERE id=?', (key,)).fetchone()
    assert state == 'expired'
    assert 'expired' in answer.lower()


def test_old_approval_not_offered(stale):
    store, key = stale
    assert key not in [row['id'] for row in task_decisions.pending(store, 1)]
