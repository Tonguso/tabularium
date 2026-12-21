import json
import sqlite3
from contextlib import closing

import pytest

from tabularium.memory import memory_store
from tabularium.memory.conversation_recall import ConversationRecall


@pytest.fixture
def archive(tmp_path):
    recall = ConversationRecall(tmp_path)
    memory = tmp_path / 'memory.md'
    memory.write_text('# Memory\n', encoding='utf-8')
    with closing(recall.connect()) as db, db:
        db.execute("INSERT INTO messages(id,chat,speaker,text) VALUES (42,'1','user','shared old')")
    with closing(sqlite3.connect(recall.path.with_name('inbox.sqlite3'))) as db, db:
        db.execute('CREATE TABLE jobs(id INTEGER PRIMARY KEY, chat INTEGER, message INTEGER, payload TEXT)')
        for job, chat, message, text in [(8, 1, 42, 'shared new'), (9, 1, 71, 'live'), (10, 2, 71, 'other')]:
            db.execute('INSERT INTO jobs VALUES (?,?,?,?)',
                       (job, chat, message, json.dumps({'message_id': message, 'text': text})))
    return recall, memory


def cite(archive, ident, quote):
    recall, memory = archive
    memory_store.record_fact(memory, recall, 1, 'Choice', 'user_decision', f'message:{ident}', quote)
    return json.loads(memory.read_text(encoding='utf-8').split('```json')[1].split('```')[0])['evidence']['source']


def test_live_header_persists_archive_id(archive):
    source = cite(archive, 71, 'live')
    with closing(archive[0].connect()) as db:
        row = db.execute("SELECT id FROM messages WHERE fingerprint='inbox:1:9'").fetchone()
    assert source == f'message:{row[0]}'


def test_recent_header_selects_inbox_by_quote(archive):
    archive[0].ingest_saved(1)
    assert cite(archive, 42, 'new') == 'message:43'


def test_archive_id_still_works(archive):
    assert cite(archive, 42, 'old') == 'message:42'


@pytest.mark.parametrize('quote', ['shared', 'neither'])
def test_collision_names_both_namespaces(archive, quote):
    with pytest.raises(ValueError, match='archive.*42.*inbox.*42'):
        cite(archive, 42, quote)


def test_no_cross_chat_match(archive):
    with pytest.raises(ValueError, match='quote'):
        cite(archive, 71, 'other')
