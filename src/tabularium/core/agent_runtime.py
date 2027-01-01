"""Durable Telegram inbox (DurableInbox), atomic JSON writes, tool-history recovery and the everyday-style prompt,
shared by every agent and the dashboard. The agent runtime itself is engine.AgentRuntime."""
from tabularium.ops import release
import functools
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import uuid


def everyday_style_prompt(agent_dir):
    """Read this agent's local compact core; missing installation fails explicitly."""
    source = Path(agent_dir) / "skills" / "talk-like-a-human-being" / "runtime-core.md"
    return "\n\n" + source.read_text(encoding="utf-8").strip() + "\n"


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        # Windows readers can temporarily deny replacement. Preserve atomic writes.
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.02 * (2 ** attempt))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


FOLLOW_UP_SECONDS = 3     # bubbles the owner types this close together are one message (2026-10-16)


_CJK = re.compile(r'[\u4e00-\u9fff]')
# What the runtime says when the agent cannot: plain, first person, in the language of the owner's message. One table
# (2026-11-19): the crash notice was made bilingual while the inbox's failure and restart notices stayed English.
RUNTIME_WORDS = {
    'stopped': ("Sorry, something went wrong and I stopped before finishing that. I haven't repeated anything I'd "
                "already done. Tell me when you want me to try again.",
                '抱歉，出了点问题，我没能把那条做完。已经做过的事我没有重复。您想让我再试一次时告诉我。'),
    'declined': ("The AI provider's safety filter blocked this one, so I couldn't finish it. These filters do misfire on "
                 "ordinary messages. I haven't repeated anything I'd already done. Send it again, or word it differently.",
                 '这条被 AI 服务商的安全过滤拦下了，所以我没能做完。这种过滤有时会误拦正常的消息。已经做过的事我没有重复。'
                 '请再发一次，或者换个说法。'),
    'failed': ("Sorry, something went wrong on my side and I didn't get to that message. I haven't retried it; send it "
               "again if you still need it.",
               '抱歉，我这边出了问题，没来得及处理那条消息。我没有自动重试；如果还需要，请再发一次。'),
    'restarted': ("I was restarted in the middle of something, so I stopped there. I've held your other messages rather "
                  "than risk repeating anything. Send /pending to see them, and tell me what to pick up.",
                  '我刚才做到一半被重启了，所以停在了那里。为了不重复操作，您其他的消息我先保留着。发送 /pending 可以查看，然后告诉我从哪里继续。'),
    'queued': ("I'm still on your earlier messages; this one is queued behind them. /stop cancels current and queued work.",
               '我还在处理您前面的消息，这一条已经排在后面了。发送 /stop 可以取消当前和排队中的工作。'),
    'review_unconfirmed': ("I had this result checked independently, and the check did not confirm: {findings}",
                           '这份结果我另外找了独立复核，下面几点没能确认：{findings}'),
    'task_stopped': ("The background work stopped before I could finish. I've kept the request and saved progress, so it can be picked up from there.",
                     '后台工作在我完成之前停下来了。请求和已保存的进度都在，随时可以从那里接着做。'),
    'worker_failed': ("I could not finish '{label}' (background task {task}) and have stopped trying; it is listed under attention on the dashboard.",
                      '抱歉，我没能完成后台任务“{label}”（#{task}），已经停止重试；它已列在控制面板的待处理列表里。'),
    'worker_failed_declined': ("I could not finish '{label}' (background task {task}) and have stopped trying; it is listed under attention on the dashboard. The AI provider's safety filter blocked it.",
                               '抱歉，我没能完成后台任务“{label}”（#{task}），已经停止重试；它已列在控制面板的待处理列表里。这条被 AI 服务商的安全过滤拦下了。'),
}


def runtime_words(kind, sample='', **fmt):
    """RUNTIME_WORDS[kind] in Chinese when `sample`, the owner's message, is mostly Chinese; else in English."""
    sample = sample or ''
    template = RUNTIME_WORDS[kind][len(_CJK.findall(sample)) / max(len(sample.strip()), 1) > 0.15]
    return template.format(**fmt) if fmt else template


def _payload_text(payload):
    try:
        value = json.loads(payload or '{}')
    except ValueError:
        return ''
    return value.get('text') or value.get('caption') or ''


class DurableInbox:
    """Every Telegram message is a job. One runs at a time per agent. A text message that arrives while a turn is running
    is not a new task: it continues that turn (follow_ups, taken by engine._background_boundary at the next tool
    boundary), and bubbles typed within FOLLOW_UP_SECONDS of each other are one message (gather)."""

    def __init__(self, directory, send, bypass=None, tell=None, owner_directory=None, *, worker_task: int = 0):
        self.directory = Path(directory) / 'task_state'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / 'inbox.sqlite3'
        # A worker's inbox holds no chat messages; both owner messages and model usage accounting live in the agent's
        # single inbox.sqlite3 (`owner_database`), tagged by `task` so workers never create thousands of per-task DBs.
        self.owner_database = Path(owner_directory) / 'task_state' / 'inbox.sqlite3' if owner_directory else self.database
        if not worker_task and owner_directory and Path(directory).name.isdecimal() and Path(directory).parent.name == 'background':
            worker_task = int(Path(directory).name)
        self.worker_task = int(worker_task or 0)
        self.usage_database = self.owner_database
        self.send, self.bypass = send, bypass
        self.handlers = {}
        self.tell = tell              # tell(message, note): a turn about a file the owner sent that could not be read
        self.wake = threading.Event()
        self.shutdown = threading.Event()
        self.local = threading.local()
        self.active_chat = None
        self.active_job = None
        self.health_lock = threading.Lock()
        self.health = {"pid": os.getpid(), "phase": "starting", "task": None,
                       "instance": os.environ.get('AGENT_LAUNCH_ID') or uuid.uuid4().hex, "release": release.LOADED, "messaging": 2}
        self._ensure_schema(self.owner_database)

    @staticmethod
    def _ensure_schema(database):
        from tabularium.records import sqlite_db
        database = Path(database)
        database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite_db.connect(database, timeout=30, row_factory=None)
        try:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, chat INTEGER, '
                           'message INTEGER, handler TEXT, payload TEXT, status TEXT, created REAL, '
                           'UNIQUE(chat, message))')
                db.execute('CREATE TABLE IF NOT EXISTS usage_events (id INTEGER PRIMARY KEY, job INTEGER, created REAL, '
                           'kind TEXT, provider TEXT, model TEXT, billing TEXT, role TEXT, metrics TEXT, task INTEGER DEFAULT 0)')
                cols = {r[1] for r in db.execute('PRAGMA table_info(usage_events)')}
                if 'task' not in cols:
                    db.execute('ALTER TABLE usage_events ADD COLUMN task INTEGER DEFAULT 0')
                db.execute('CREATE INDEX IF NOT EXISTS usage_job ON usage_events(job)')
                db.execute('CREATE INDEX IF NOT EXISTS usage_task ON usage_events(task)')
                db.execute('CREATE INDEX IF NOT EXISTS usage_created ON usage_events(created)')
        finally:
            db.close()

    @classmethod
    def consolidate_worker_usage(cls, agent_dir) -> int:
        """Import any legacy `<agent>/task_state/background/<tid>/task_state/inbox.sqlite3` rows into the agent's
        single `task_state/inbox.sqlite3` (`task = <tid>`) and delete the obsolete per-task SQLite files."""
        from tabularium.records import sqlite_db
        agent_dir = Path(agent_dir)
        owner_db = agent_dir / 'task_state' / 'inbox.sqlite3'
        bg_root = agent_dir / 'task_state' / 'background'
        if not bg_root.is_dir():
            return 0
        legacy_files = sorted(bg_root.glob('*/task_state/inbox.sqlite3'))
        if not legacy_files:
            return 0
        cls._ensure_schema(owner_db)
        moved = 0
        for lpath in legacy_files:
            tname = lpath.parents[1].name
            if not tname.isdecimal():
                continue
            tid = int(tname)
            try:
                src = sqlite_db.connect(lpath, readonly=True, timeout=5, row_factory=None)
                try:
                    if not src.execute("SELECT 1 FROM sqlite_master WHERE name='usage_events'").fetchone():
                        rows = []
                    else:
                        cols = {r[1] for r in src.execute('PRAGMA table_info(usage_events)')}
                        sel = [c if c in cols else "NULL" for c in ('job', 'created', 'kind', 'provider', 'model', 'billing', 'role', 'metrics')]
                        rows = src.execute(f"SELECT {','.join(sel)} FROM usage_events ORDER BY id").fetchall()
                finally:
                    src.close()
                if rows:
                    with sqlite_db.write_tx(owner_db, timeout=30, row_factory=None) as dst:
                        existing = set(dst.execute(
                            'SELECT coalesce(created,0), coalesce(kind,\'\'), coalesce(model,\'\') FROM usage_events WHERE task=?',
                            (tid,),
                        ).fetchall())
                        to_add = [
                            (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], tid)
                            for r in rows
                            if (r[1] or 0, r[2] or '', r[4] or '') not in existing
                        ]
                        if to_add:
                            dst.executemany(
                                'INSERT INTO usage_events(job,created,kind,provider,model,billing,role,metrics,task) VALUES (?,?,?,?,?,?,?,?,?)',
                                to_add,
                            )
                            moved += len(to_add)
                for ext in ('', '-wal', '-shm'):
                    Path(str(lpath) + ext).unlink(missing_ok=True)
            except Exception:
                continue
        return moved

    def record_event(self, kind, model='', billing='', provider='', usage=None, role='worker', details=None, event_id=None, partial=False):
        """Best-effort accounting. Never let a metrics failure interrupt the task."""
        from tabularium.models.usage import normalize, FIELDS
        payload = normalize(provider, usage) if usage is not None else {}
        if partial:
            known = {k: v for k, v in payload.items() if k in FIELDS and v is not None}
            if 'input_total' not in known and any(k in known for k in FIELDS[1:4]):
                known['input_total'] = sum(known.get(k, 0) for k in FIELDS[1:4])
            payload = dict.fromkeys(FIELDS) | {'known_subtotals': known}
        if kind == 'response':
            payload['release'] = self.health['release']
        if details is not None:
            payload['details'] = details
        db = None
        try:
            from tabularium.records import sqlite_db
            target_db = getattr(self, 'usage_database', self.database)
            self._ensure_schema(target_db)
            db = sqlite_db.connect(target_db, timeout=30, row_factory=None)
            if event_id is None:
                saved_id = db.execute('INSERT INTO usage_events(job,created,kind,provider,model,billing,role,metrics,task) VALUES (?,?,?,?,?,?,?,?,?)',
                           ((getattr(self.local, 'job', None) or self.active_job), time.time(), kind, provider, model, billing, role, json.dumps(payload), int(getattr(self, 'worker_task', 0) or 0))).lastrowid
            else:
                saved_id = event_id
                changed = db.execute('UPDATE usage_events SET metrics=?,created=? WHERE id=? AND kind=? AND provider=? AND model=? AND role=?',
                                     (json.dumps(payload), time.time(), event_id, kind, provider, model, role)).rowcount
                if not changed:
                    raise ValueError('Usage snapshot no longer exists')
            db.commit()
            return saved_id
        except Exception as exc:
            print(f'[usage] Could not save accounting: {type(exc).__name__}')
            return event_id
        finally:
            if db is not None:
                db.close()


    def usage_summary(self, chat):
        with self.db() as db:
            row = db.execute('SELECT j.id FROM jobs j JOIN usage_events u ON u.job=j.id WHERE j.chat=? ORDER BY j.id DESC LIMIT 1', (chat,)).fetchone()
            if not row:
                return 'No per-task usage recorded yet. Tracking starts after the updated agent is restarted.'
            rows = db.execute('SELECT kind,provider,model,billing,role,metrics FROM usage_events WHERE job=? ORDER BY id', row).fetchall()
        from tabularium.models.usage import decode
        groups = {}
        tools = sum(r[0] == 'tool_started' for r in rows)
        for kind, provider, model, billing, role, raw in rows:
            if kind not in ('attempt', 'response'):
                continue
            key = (model, billing, role)
            group = groups.setdefault(key, {'attempt': 0, 'response': 0, 'metrics': []})
            group[kind] += 1
            if kind == 'response':
                group['metrics'].append(decode(raw, role))
        from tabularium.models.usage import aggregate, FIELDS
        lines = [f'Task #{row[0]}: {tools} tool actions started.']
        for (model, billing, role), group in groups.items():
            lines.append(f'{model} | {billing} | {role}: {group["attempt"]} application attempts, {group["response"]} responses.')
            totals = aggregate(group['metrics'])
            if not group['metrics'] or (all(totals[k] is None for k in FIELDS) and not any(totals['known_subtotals'].values())):
                lines.append('Token usage unavailable.')
                continue
            lines.append(', '.join(f'{key}={totals[key]:,}' if totals[key] is not None else
                                   f'{key}=unknown (known subtotal {totals["known_subtotals"][key]:,})' for key in FIELDS))
        lines.append('Language-model accounting only. SDK-internal retries may be hidden; missing usage is unknown, not zero. Provider-reported tokens, not subscription allowance. No dollar or quota estimate.')
        return '\n'.join(lines)


    def progress(self, phase, deadline_seconds=0, restart=None):
        with self.health_lock:
            now = time.time()
            if restart is not None:
                self.health['restart'] = restart
            self.health.update(phase=phase, last_progress=now, deadline=now+deadline_seconds,
                               task=(getattr(self.local, 'job', None) or self.active_job), chat=self.active_chat)
            try:
                atomic_json(self.directory / 'health.json', self.health)
            except OSError as exc:
                # Health telemetry must never kill message processing. Durable receipts
                # still fail closed if their own write cannot be completed.
                if now - getattr(self, '_health_write_warning', 0) >= 60:
                    print(f'[health] Status write failed; inbox continues: {type(exc).__name__}')
                    self._health_write_warning = now

    def owner_addresses(self, chat):
        """Every email address in the owner's own messages to this chat. The inbox holds only what passed the owner
        gate, so an address found here is one he wrote, forwarded or captioned himself."""
        import re
        with self.db(self.owner_database) as db:
            rows = db.execute("SELECT payload FROM jobs WHERE chat=? AND payload LIKE '%@%'", (chat,)).fetchall()
        return {a.lower() for row in rows for a in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", row[0] or "")}

    def db(self, database=None):
        # Short-lived WAL connections with 30s busy_timeout so parallel workers and UI polls never collide.
        from contextlib import contextmanager
        from tabularium.records import sqlite_db
        target = database or self.database
        self._ensure_schema(target)
        @contextmanager
        def connection():
            db = sqlite_db.connect(target, timeout=30, row_factory=None)
            try:
                with db:
                    yield db
            finally:
                db.close()
        return connection()

    def notify(self, chat, text):
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        if chat != OWNER_CHAT_ID:
            return
        try:
            self.send(chat, text)
        except Exception as exc:
            print(f'[inbox] Notification failed: {type(exc).__name__}')

    def handler(self, fn=None, *, album=False):
        if fn is None:
            return lambda f: self.handler(f, album=album)
        self.handlers[fn.__name__] = (fn, album)
        @functools.wraps(fn)
        def accept(message):
            from tabularium.channels.owner_telegram import is_owner
            if not is_owner(message):
                return
            if self.bypass and self.bypass(message):
                return
            chat = message.chat.id
            group = getattr(message, 'media_group_id', None)
            with self.db() as db:
                waiting = db.execute("SELECT count(*) FROM jobs WHERE status IN ('pending','running')").fetchone()[0]
                # An album is one request: its later items join the first one's job (run) and get no notice of their own
                # (2026-11-02: seven photos, one answer, and a "queued behind them" notice for each photo).
                sibling = group and db.execute("SELECT count(*) FROM jobs WHERE chat=? AND status IN ('pending','running') "
                                               "AND json_extract(payload,'$.media_group_id')=?", (chat, str(group))).fetchone()[0]
                cursor = db.execute('INSERT OR IGNORE INTO jobs '
                                    '(chat,message,handler,payload,status,created) VALUES (?,?,?,?,?,?)',
                                    (chat, message.message_id, fn.__name__, json.dumps(message.json), 'pending', time.time()))
                added = cursor.rowcount
            if added:
                atomic_json(self.directory / 'requests' / f'{chat}_{message.message_id}.json', message.json)
                if waiting >= 2 and not sibling:     # one running and one already waiting: this is third in line, say so once
                    sample = getattr(message, 'text', None) or getattr(message, 'caption', None) or ''
                    self.notify(chat, runtime_words('queued', sample))
                self.wake.set()
        return accept

    def accept_dashboard(self, client_id, text, decision_id=None, skill_edit=None, attachment=None, channel='dashboard'):
        """Authenticated local ingress (dashboard text/media or voice transcript). Signed IDs reserve legacy positive Telegram references.

        Absent is None, never 0: a question identity and 'no question asked' had the same value, so a verdict
        sent with decision_id 0 passed the check here and was then queued as ordinary chat (2026-11-19)."""
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 100:
            raise ValueError('Invalid message identity')
        if str(client_id).startswith('voice-') and channel == 'dashboard':
            channel = 'voice'
        if channel not in ('dashboard', 'voice'):
            raise ValueError('Invalid local channel')
        if not isinstance(text, str) or (not text.strip() and attachment is None) or len(text) > 4000:
            raise ValueError('Write a message of 1-4000 characters')
        if decision_id is not None and (type(decision_id) is not int or decision_id < 1):
            raise ValueError('Invalid question identity')
        if skill_edit is not None:
            from tabularium.learning.learning import VERDICTS
            if (not isinstance(skill_edit, dict) or set(skill_edit) != {'key', 'verdict'}
                    or not isinstance(skill_edit.get('key'), str) or not re.fullmatch(r'lesson-\w+', skill_edit['key'])
                    or skill_edit.get('verdict') not in VERDICTS):
                raise ValueError('Invalid skill edit verdict')
            if decision_id is not None:
                raise ValueError('A message carries one verdict')
        if attachment is not None:
            from tabularium.channels.messaging import attachment_path, attachment_kind
            path = attachment_path(self.directory.parent, attachment)
            attachment = {'id': path.name, 'name': attachment['name'], 'size': path.stat().st_size,
                          'kind': attachment_kind(attachment['name'])}
            if decision_id is not None or skill_edit is not None:
                raise ValueError('Answer the question with text first, then send the attachment separately')
        from tabularium.records import sqlite_db
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT id,message,payload FROM jobs WHERE chat=? AND json_extract(payload,'$.channel') IN ('dashboard','voice') AND json_extract(payload,'$.client_id')=?", (OWNER_CHAT_ID, client_id)).fetchone()
            if row:
                old = json.loads(row[2])
                # Rows written before 2026-11-19 stored 0 for 'no question'; it reads back as absent.
                if (old['text'] != text or (old.get('decision_id') or None) != decision_id
                        or old.get('skill_edit') != skill_edit or old.get('attachment') != attachment):
                    raise ValueError('Message identity already used for different content')
                return {'job': row[0], 'message_id': row[1]}
            now = time.time()
            payload = {'channel': channel, 'client_id': client_id, 'text': text, 'date': now,
                       'decision_id': decision_id, 'skill_edit': skill_edit, 'attachment': attachment}
            cursor = db.execute('INSERT INTO jobs(chat,message,handler,payload,status,created) VALUES (?,NULL,?,?,?,?)',
                (OWNER_CHAT_ID, 'handle_dashboard_media' if attachment else
                 ('handle_dashboard_reply' if decision_id is not None or skill_edit is not None else 'handle_message'),
                 '{}', 'pending', now))
            ident = cursor.lastrowid
            payload['message_id'] = -ident
            db.execute('UPDATE jobs SET message=?,payload=? WHERE id=?', (-ident, json.dumps(payload), ident))
            db.commit()
            self.wake.set()
            return {'job': ident, 'message_id': -ident}
        finally:
            db.close()

    def accept_press(self, decision_id, yes):
        """The owner's tap on Yes or No under a parked action's ask, queued like any message of his. It carries the
        decision's identity, so nothing has to work out which ask it answers."""
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        now = time.time()
        with self.db() as db:
            ident = db.execute('INSERT INTO jobs(chat,message,handler,payload,status,created) VALUES (?,NULL,?,?,?,?)',
                               (OWNER_CHAT_ID, 'handle_press', '{}', 'pending', now)).lastrowid
            payload = {'channel': 'button', 'text': 'yes' if yes else 'no', 'date': now,
                       'decision_id': int(decision_id), 'message_id': -ident}
            db.execute('UPDATE jobs SET message=?,payload=? WHERE id=?', (-ident, json.dumps(payload), ident))
        self.wake.set()
        return ident

    def destination(self, chat, message_id=None, modality=None):
        message_id = message_id or self.answering()
        db_path = self.database if self.database.is_file() else self.owner_database
        if not db_path.is_file():
            return 'telegram'
        from tabularium.records import sqlite_db
        db = sqlite_db.connect(db_path, readonly=True, timeout=30, row_factory=None)
        try:
            row = db.execute('SELECT payload FROM jobs WHERE chat=? AND message=?', (chat, message_id)).fetchone()
            payload = json.loads(row[0]) if row else {}
            channel = payload.get('channel', 'telegram')
            if channel == 'dashboard' and str(payload.get('client_id', '')).startswith('voice-'):
                channel = 'voice'
            if channel == 'voice':
                if modality == 'text':
                    return 'telegram'
                if modality == 'silent':
                    return 'silent'
                return 'voice'
            return channel
        finally:
            db.close()

    def idle_seconds(self):
        """Seconds since the owner's last message arrived; 0 while one is waiting or being answered."""
        with self.db() as db:
            busy = db.execute("SELECT count(*) FROM jobs WHERE status IN ('pending','running')").fetchone()[0]
            newest = db.execute("SELECT max(created) FROM jobs").fetchone()[0]
        return 0 if busy else time.time() - (newest or 0)

    def answering(self):
        """The Telegram message id the running job answers, or None outside a job."""
        return getattr(self.local, 'message_id', None)

    def turn_messages(self):
        """[(message_id, text)] of the owner's messages the running turn has taken in: its own, then follow-ups."""
        return list(getattr(self.local, 'turn_messages', None) or [])

    def turn_sources(self, chat):
        """Real inbox payloads selected for this turn, including exact Telegram reply references."""
        turns = self.turn_messages()
        if not turns:
            return []
        db_path = self.database if self.database.is_file() else self.owner_database
        if not db_path.is_file():
            return []
        from tabularium.records import sqlite_db
        db = sqlite_db.connect(db_path, readonly=True, timeout=30, row_factory=None)
        try:
            sources = []
            for ident, text in turns:
                row = db.execute('SELECT payload FROM jobs WHERE chat=? AND message=?', (chat, ident)).fetchone()
                if row:
                    source = json.loads(row[0])
                    source['text'] = text
                    sources.append(source)
            return sources
        finally:
            db.close()

    def superseded(self, chat, message_id):
        """True when the owner has sent `chat` another message after `message_id`: a reply then quotes what it answers,
        as the owner does himself when several threads run at once (2026-10-20). Otherwise the reply follows his
        latest message and a quote would be noise."""
        with self.db() as db:
            return db.execute("SELECT 1 FROM jobs WHERE chat=? AND id>(SELECT id FROM jobs WHERE chat=? AND message=?) LIMIT 1", (chat, chat, message_id)).fetchone() is not None

    def follow_ups(self, chat, job, presses=False):
        """Pending text messages the owner sent to `chat` after job `job` started, oldest first, as (id, Message).
        presses: his taps on an ask's buttons too, for the running turn; a tap is never folded into a typed bubble."""
        from tabularium.channels.messaging import decode
        from tabularium.channels.owner_telegram import is_owner
        handlers = ('handle_message', 'handle_press' if presses else 'handle_message')
        with self.db() as db:
            rows = db.execute("SELECT id,payload FROM jobs WHERE chat=? AND handler IN (?,?) AND status='pending' "
                              "AND id>? ORDER BY id", (chat, *handlers, job)).fetchall()
        out = []
        for ident, raw in rows:
            message = decode(json.loads(raw))
            if is_owner(message) and message.text:
                out.append((ident, message))
        return out

    def absorb(self, ids):
        """Follow-ups a turn has taken into its history: claimed by that turn, never run on their own.

        They settle with that turn, not before it (2026-11-19). Marking them done on pickup meant a turn that
        then crashed left the message neither answered nor failed, so recovery_note, which lists only
        interrupted/held/failed, could never surface it: the owner's second question of 20:40 was lost that way."""
        if ids:
            with self.db() as db:
                db.executemany("UPDATE jobs SET status='running' WHERE id=? AND status='pending'", [(i,) for i in ids])
            self.local.absorbed = list(getattr(self.local, 'absorbed', None) or []) + list(ids)

    def gather(self, chat, ident, created, message):
        """Wait until FOLLOW_UP_SECONDS have passed since the first bubble, then fold the bubbles sent meanwhile into it.
        Returns (job ids, message with the joined text)."""
        time.sleep(max(0.0, FOLLOW_UP_SECONDS - (time.time() - created)))
        extra = self.follow_ups(chat, ident)
        self.local.last_bubble = extra[-1][1].message_id if extra else None
        self.local.turn_messages = [(message.message_id, message.text)] + [(m.message_id, m.text) for _, m in extra]
        if extra:
            message.text = "\n".join([message.text] + [m.text for _, m in extra])
        return [ident] + [i for i, _ in extra], message

    def cancel(self, chat):
        with self.db() as db:
            count = db.execute("UPDATE jobs SET status='cancelled' WHERE chat=? AND status IN ('pending','held')", (chat,)).rowcount
        return count

    def fail_current(self):
        self.local.failed = True

    def recovery_note(self, chat):
        with self.db() as db:
            # Only the last 24 hours: a failure from five days ago is history, not a task to continue. Until the
            # 2026-10-07 audit every session start listed 14 of them back to 2026-10-02.
            rows = db.execute("SELECT id,message,status,payload FROM jobs WHERE chat=? AND status IN ('interrupted','held','failed') "
                              "AND created > ? ORDER BY id DESC LIMIT 5", (chat, time.time() - 86400)).fetchall()
        if not rows:
            return ''
        lines = ['Saved tasks from an earlier interruption. Do not automatically repeat external actions. Ask for direction if the current request does not specify what to continue.']
        for ident, message, status, payload in rows:
            path = self.directory / 'requests' / f'{chat}_{message}.json'
            if not path.exists():
                atomic_json(path, json.loads(payload))
            lines.append(f'Task #{ident}, {status}: original Telegram request at {path}')
        lines.append(f'Per-tool outcome records are in {self.directory / "actions"}. A started record without a finished result has an UNKNOWN outcome, not a failed action.')
        return '\n'.join(lines)

    def status(self, chat):
        with self.db() as db:
            rows = db.execute("SELECT id,status,handler,payload FROM jobs WHERE chat=? AND status NOT IN ('done','cancelled') ORDER BY id DESC LIMIT 10", (chat,)).fetchall()
        lines = []
        for i, status, handler, payload in rows:
            raw = json.loads(payload)
            text = raw.get('text') or raw.get('caption') or handler
            lines.append(f'#{i}: {status} - {text[:160]}')
        return '\n'.join(lines) or 'No pending or interrupted tasks.'

    def tool(self, fn):
        @functools.wraps(fn)
        def execute(name, inputs, chat_id=None):
            job = (getattr(self.local, 'job', None) or self.active_job)
            path = self.directory / 'actions' / f'{time.time_ns()}_{uuid.uuid4().hex[:6]}.json'
            record = {'job': job, 'chat': chat_id, 'tool': name, 'inputs': inputs,
                      'tool_use_id': getattr(self.local, 'tool_id', None),
                      'status': 'started', 'warning': 'If no result exists, outcome is unknown. Check before repeating an external action.'}
            atomic_json(path, record)  # Failure here prevents the action from running.
            self.record_event('tool_started', model=name)
            self.progress('tool:' + name, deadline_seconds=2100)
            try:
                result = fn(name, inputs, chat_id)
            except Exception as exc:
                record.update(status='error', error=str(exc))
                atomic_json(path, record)
                raise
            record.update(status='finished', result=result)
            atomic_json(path, record)
            self.progress('tool_finished:' + name)
            return result
        return execute

    def close(self):
        self.shutdown.set()
        self.wake.set()
        worker = getattr(self, 'worker', None)
        if worker:
            worker.join(timeout=5)

    def start(self):
        with self.db() as db:
            interrupted = {}
            for chat, payload in db.execute("SELECT chat, payload FROM jobs WHERE status='running' ORDER BY id"):
                interrupted[chat] = _payload_text(payload) or interrupted.get(chat, '')
            db.execute("UPDATE jobs SET status='interrupted' WHERE status='running'")
            for chat in interrupted:
                db.execute("UPDATE jobs SET status='held' WHERE chat=? AND status='pending'", (chat,))
        for chat, sample in interrupted.items():
            self.notify(chat, runtime_words('restarted', sample))
        self.worker = threading.Thread(target=self.run, daemon=True, name='durable-inbox')
        self.worker.start()

    def run(self):
        from tabularium.core.shared_handlers import FileTooBig      # local: agent_core imports this module
        from tabularium.channels.messaging import decode
        while not self.shutdown.is_set():
            self.wake.wait(1)
            if self.shutdown.is_set():
                return
            self.wake.clear()
            with self.db() as db:
                row = db.execute("SELECT id,chat,handler,payload,created FROM jobs WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            if not row:
                self.progress('idle')
                continue
            ident, chat, name, payload, created = row
            ids = [ident]
            message = None
            try:
                fn, album = self.handlers['handle_message' if name in ('handle_dashboard_reply', 'handle_press') else name]
                message = decode(json.loads(payload))
                from tabularium.channels.owner_telegram import is_owner
                if not is_owner(message):
                    with self.db() as db:
                        db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (ident,))
                    continue
                batch = [message]
                if album and message.media_group_id:
                    time.sleep(2)  # Telegram sends album items as separate updates.
                    with self.db() as db:
                        for jid, raw in db.execute("SELECT id,payload FROM jobs WHERE chat=? AND handler=? AND status='pending' AND id<>? ORDER BY id", (chat, name, ident)):
                            other = decode(json.loads(raw))
                            if is_owner(other) and other.media_group_id == message.media_group_id:
                                ids.append(jid)
                                batch.append(other)
                self.local.message_id = message.message_id      # what this job answers; replies quote it when needed
                self.local.turn_messages = [(m.message_id, m.text or m.caption or '') for m in batch]
                # Dashboard and VoiceBridge submit complete turns atomically; skip Telegram multi-bubble 3s sleep.
                if name == 'handle_message' and message.text and getattr(message, 'channel', '') != 'dashboard':
                    ids, message = self.gather(chat, ident, created, message)
                    # Execution is coalesced; each original message keeps its identity.
                marks = ','.join('?' for _ in ids)
                with self.db() as db:
                    # /stop may have cancelled the job during the album collection wait.
                    claimed = db.execute(f"UPDATE jobs SET status='running' WHERE id IN ({marks}) AND status='pending'", ids).rowcount
                if claimed != len(ids):
                    continue
                if name == 'handle_video':
                    # Offload multi-minute ffmpeg + Whisper video processing so incoming text chats are never blocked.
                    def _run_video(v_fn=fn, v_msg=message, v_ids=list(ids), v_chat=chat, v_ident=ident, v_payload=payload):
                        v_status = 'done'
                        self.local.message_id = v_msg.message_id
                        self.local.turn_messages = [(v_msg.message_id, v_msg.text or v_msg.caption or '')]
                        self.local.job, self.local.failed, self.local.absorbed = v_ident, False, []
                        try:
                            v_fn(v_msg)
                            if self.local.failed:
                                v_status = 'failed'
                        except FileTooBig as exc:
                            self.tell(v_msg, str(exc))
                        except Exception as exc:
                            v_status = 'failed'
                            print(f'[inbox] Video task #{v_ident} failed: {type(exc).__name__}: {exc}')
                            sample = (getattr(v_msg, 'text', None) or getattr(v_msg, 'caption', None) or '') or _payload_text(v_payload)
                            self.notify(v_chat, runtime_words('failed', sample))
                        finally:
                            self.local.job = None
                            self.local.turn_messages = []
                            with self.db() as db:
                                db.executemany("UPDATE jobs SET status=? WHERE id=? AND status IN ('running','pending')",
                                               [(v_status, i) for i in v_ids])
                    threading.Thread(target=_run_video, daemon=True, name=f'video-job-{ident}').start()
                    continue
                self.active_chat = chat
                self.active_job = ident
                self.local.job, self.local.failed, self.local.absorbed = ident, False, []
                self.progress('task_started', deadline_seconds=2100)
                try:
                    fn(batch if album else message)
                except FileTooBig as exc:                       # a fact about his message, for the agent to tell him
                    self.tell(message, str(exc))
                status = 'failed' if self.local.failed else 'done'
            except Exception as exc:
                status = 'failed'
                print(f'[inbox] Task #{ident} failed: {type(exc).__name__}: {exc}')
                sample = (getattr(message, 'text', None) or getattr(message, 'caption', None) or '') if message else _payload_text(payload)
                self.notify(chat, runtime_words('failed', sample))
            finally:
                self.active_chat = None
                self.active_job = None
                self.local.job = None
                self.local.turn_messages = []
                self.progress('idle')
            settled = list(ids) + [i for i in (getattr(self.local, 'absorbed', None) or []) if i not in ids]
            self.local.absorbed = []
            with self.db() as db:
                db.executemany('UPDATE jobs SET status=? WHERE id=? AND status IN (\'running\',\'pending\')', [(status, i) for i in settled])


def unanswered_calls(messages):
    """The ids of tool calls in this history whose result is not in the message that follows them."""
    wanted = set()
    for index, message in enumerate(messages):
        blocks = message.get('content')
        if message.get('role') != 'assistant' or not isinstance(blocks, list):
            continue
        following = messages[index+1].get('content') if index+1 < len(messages) else None
        present = {b.get('tool_use_id') for b in following if isinstance(b, dict) and b.get('type') == 'tool_result'} if isinstance(following, list) else set()
        wanted.update(b['id'] for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_use' and b['id'] not in present)
    return wanted


def receipts(directory, wanted):
    """The saved receipts of these tool calls: {tool_use_id: (record, path)}. Read newest first and no further than
    the last one wanted; nothing is opened when nothing is wanted.

    Until 2026-12-06 every request opened and parsed every receipt the agent had ever written, to build a lookup that
    is used only after an interruption. The coordinator had 17,124 of them (217 MB): about two seconds when the
    operating system still held them in memory, about two minutes when it did not, before the model was asked
    anything. The cost of answering a message must not grow with the agent's lifetime."""
    found = {}
    if not wanted:
        return found
    for path in sorted(Path(directory).glob('*.json'), reverse=True):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            continue
        ident = record.get('tool_use_id')
        if ident in wanted and ident not in found:
            found[ident] = (record, path)
            if len(found) == len(wanted):
                break
    return found


def recover_tool_history(messages, directory):
    """Repair interrupted exchanges from recorded results; never execute a tool here."""
    from copy import deepcopy
    messages = deepcopy(messages)
    directory = Path(directory) / 'task_state' / 'actions'
    records = receipts(directory, unanswered_calls(messages))
    out = []
    known = set()
    for index, message in enumerate(messages):
        blocks = message.get('content')
        if isinstance(blocks, list):
            # An old saved file may begin halfway through an exchange.
            blocks = [b for b in blocks if not isinstance(b, dict) or b.get('type') != 'tool_result' or b.get('tool_use_id') in known]
            if not blocks:
                continue
            message = {**message, 'content': blocks}
        out.append(message)
        if message.get('role') != 'assistant' or not isinstance(blocks, list):
            continue
        calls = [b for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_use']
        known.update(b['id'] for b in calls)
        following = messages[index+1].get('content') if index+1 < len(messages) else None
        present = {b.get('tool_use_id') for b in following if isinstance(b, dict) and b.get('type') == 'tool_result'} if isinstance(following, list) else set()
        missing = []
        for call in calls:
            if call['id'] in present:
                continue
            record, path = records.get(call['id'], ({}, None))
            if record.get('status') == 'finished':
                content = record['result']
            else:
                content = ('Execution was interrupted. Outcome is UNKNOWN: inspect the saved action record '
                           f'{path or directory} and the actual external state before retrying. '
                           'Do not assume the operation failed or replay it automatically.')
            missing.append({'type': 'tool_result', 'tool_use_id': call['id'], 'content': content})
        if missing:
            # Keep all results together when some members of a parallel batch were saved.
            if present:
                messages[index+1] = {**messages[index+1], 'content': missing + following}
            else:
                out.append({'role': 'user', 'content': missing})
    return out
