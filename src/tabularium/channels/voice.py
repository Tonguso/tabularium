"""Local voice channel over the existing dashboard inbox and the coordinator's saved replies."""
import argparse
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from tabularium.core import roster


def listener():
    """The agent the voice channel speaks to: this installation's coordinator (an error that says so when it has none)."""
    return roster.role_of('coordinator')


class VoiceGate:
    def __init__(self, idle_seconds=45, clock=time.monotonic):
        self.clock, self.idle_seconds = clock, idle_seconds
        self.until = 0
        self.speaking = False
        self.error = None

    @property
    def active(self):
        return self.error is None and (self.speaking or self.clock() < self.until)

    @property
    def open(self):
        # A capture deadline stops new audio, not a transcription already in flight.
        return self.error is None and (bool(self.until) or self.speaking)

    def wake(self):
        self.until = self.clock() + self.idle_seconds

    def heard(self, text):
        if not self.open or not text.strip():
            return None
        text = text.strip()
        if text.casefold().rstrip('.!。！') in ('stop listening', 'go to sleep', "that's all", '休息吧', '不用听了'):
            self.until = 0
            self.speaking = False
            return None
        self.wake()
        return text or None


class VoiceState:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.data = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'pending': [], 'cursor': None, 'playback': None}
        if not isinstance(self.data, dict) or not isinstance(self.data.get('pending'), list):
            raise ValueError('Voice checkpoint is invalid; preserve it and inspect before continuing.')
        if (self.data.get('playback') or {}).get('status') == 'playing':
            self.data['playback']['status'] = 'interrupted'
            self.save()
        if self.data.get('question') is not None:
            self.data['question'] = None
            self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        output = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode='w', encoding='utf-8')
        try:
            json.dump(self.data, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            os.replace(output.name, self.path)
        finally:
            output.close()
            Path(output.name).unlink(missing_ok=True)


class VoiceBridge:
    def __init__(self, home, url='http://127.0.0.1:8220', state_path=None):
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.username
                or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError('Voice connects only to the loopback dashboard; credentials never leave this PC.')
        self.home, self.url = Path(home).resolve(), url.rstrip('/')
        self.transport_lock = threading.Lock()
        self.agent = listener().name
        self.state = VoiceState(state_path or self.home / self.agent / 'task_state/voice/state.json')
        if self.state.data.get('cursor') is None:
            rows = self._read('SELECT max(id) n FROM outbox')
            self.state.data['cursor'] = (rows[0]['n'] or 0) if rows else 0
            self.state.save()

    def activate(self):
        """A new listening conversation starts now, not at an old playback cursor."""
        self.state.lock.acquire()
        try:
            if not self.state.data.get('awaiting_reply'):
                rows = self._read('SELECT max(id) n FROM outbox')
                self.state.data['cursor'] = (rows[0]['n'] or 0) if rows else 0
            self.state.data['question'] = None
            self.state.save()
        finally:
            self.state.lock.release()

    def _read(self, sql, args=(), database='outbox'):
        path = self.home / self.agent / ('task_state/' + database + '.sqlite3')
        if not path.exists():
            return []
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def enqueue(self, text):
        from tabularium.records.task_decisions import verdict
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError('Speak a nonempty request of at most 4000 characters; nothing was sent.')
        entry = dict(client_id='voice-' + uuid.uuid4().hex, agent=self.agent, text=text.strip())
        self.state.lock.acquire()
        try:
            question = self.state.data.get('question')
            if verdict(text) is not None and question is None:
                raise ValueError('No fully spoken question is bound to that answer. Answer the specific question in Messaging.')
            if question and verdict(text) is not None:
                entry['decision_id'] = question
            self.state.data['pending'].append(entry)
            self.state.data['awaiting_reply'] = entry['client_id']
            self.state.save()
        finally:
            self.state.lock.release()
        return entry['client_id']

    def _post(self, value):
        token = (self.home / 'dashboard/csrf_token').read_text(encoding='utf-8').strip()
        req = Request(self.url + '/api/messages', data=json.dumps(value).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'Origin': self.url, 'X-CSRF-Token': token})
        response = urlopen(req, timeout=5)
        try:
            return json.load(response)
        finally:
            response.close()

    def flush(self, post=None):
        """A lost acknowledgment reuses the persisted client ID, never creates another request."""
        self.transport_lock.acquire()
        try:
            post = post or self._post
            while True:
                self.state.lock.acquire()
                try:
                    entry = dict(self.state.data['pending'][0]) if self.state.data['pending'] else None
                finally:
                    self.state.lock.release()
                if entry is None:
                    return
                receipt = post(entry)
                if not isinstance(receipt, dict) or type(receipt.get('job')) is not int:
                    raise ValueError('Dashboard did not return a durable inbox receipt; request remains queued locally.')
                rows = self._read('SELECT chat,payload FROM jobs WHERE id=?', (receipt['job'],), database='inbox')
                payload = json.loads(rows[0]['payload']) if rows else {}
                if (payload.get('client_id') != entry['client_id'] or payload.get('text') != entry['text']
                        or payload.get('channel') != 'dashboard'):
                    raise ValueError('Receipt does not match the saved voice request; it remains queued locally.')
                self.state.lock.acquire()
                try:
                    self.state.data['pending'] = [e for e in self.state.data['pending'] if e['client_id'] != entry['client_id']]
                    self.state.data['last_receipt'] = dict(client_id=entry['client_id'], job=receipt['job'], chat=rows[0]['chat'])
                    if entry.get('decision_id') == self.state.data.get('question'):
                        self.state.data['question'] = None
                    self.state.save()
                finally:
                    self.state.lock.release()
        finally:
            self.transport_lock.release()

    def can_play(self, gate):
        """Microphone idle is not cancellation of an accepted request's reply."""
        self.state.lock.acquire()
        try:
            waiting = self.state.data.get('awaiting_reply')
            receipt = self.state.data.get('last_receipt', {})
            playback = self.state.data.get('playback') or {}
            if (waiting and waiting == receipt.get('client_id') == playback.get('request')
                    and playback.get('status') in ('spoken', 'interrupted', 'failed')
                    and not self.state.data['pending']):
                rows = self._read('SELECT status FROM jobs WHERE id=?', (receipt['job'],), database='inbox')
                if rows and rows[0]['status'] in ('done', 'failed', 'cancelled') and not self.replies():
                    self.state.data['awaiting_reply'] = None
                    self.state.save()
            return gate.active or bool(self.state.data.get('awaiting_reply'))
        finally:
            self.state.lock.release()

    def dismiss(self):
        self.state.lock.acquire()
        try:
            self.state.data['awaiting_reply'] = None
            self.state.data['question'] = None
            self.state.save()
        finally:
            self.state.lock.release()

    def replies(self):
        """Shared replies can answer several inputs and be delivered on either channel."""
        chat = self.state.data.get('last_receipt', {}).get('chat')
        if chat is None:
            return []
        return self._read("SELECT id,coalesce(nullif(original,''),text) text,job,decision FROM outbox "
                          "WHERE id>? AND chat=? AND first=1 ORDER BY id LIMIT 20",
                          (self.state.data['cursor'], chat))

    def begin_playback(self, reply):
        self.state.lock.acquire()
        try:
            self.state.data['cursor'] = reply['id']
            self.state.data['question'] = None
            self.state.data['playback'] = dict(id=reply['id'], status='playing', decision=reply.get('decision'),
                                               request=self.state.data.get('awaiting_reply'))
            self.state.save()
        finally:
            self.state.lock.release()

    def end_playback(self, status):
        if status not in ('spoken', 'interrupted', 'failed'):
            raise ValueError('Unknown playback outcome')
        self.state.lock.acquire()
        try:
            self.state.data['playback']['status'] = status
            self.state.data['question'] = (self.state.data['playback'].get('decision') or None) if status == 'spoken' else None
            self.state.save()
        finally:
            self.state.lock.release()

    def forget_question(self):
        self.state.lock.acquire()
        try:
            if self.state.data.get('question') is not None:
                self.state.data['question'] = None
                self.state.save()
        finally:
            self.state.lock.release()


def main():
    parser = argparse.ArgumentParser(description='Voice prototype. Say "Hey" and the name of the coordinator; "stop listening" ends the conversation.')
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--input-device', type=int)
    parser.add_argument('--output-device', type=int)
    parser.add_argument('--idle-seconds', type=float, default=45)
    parser.add_argument('--wake-model', type=Path)
    parser.add_argument('--devices', action='store_true')
    args = parser.parse_args()
    os.environ['TABULARIUM_HOME'] = str(args.home.resolve())      # the roster read is this home's
    from tabularium.channels.voice_livekit import run
    try:
        run(args)
    except roster.RosterError as exc:
        raise SystemExit(str(exc))


if __name__ == '__main__':
    main()
