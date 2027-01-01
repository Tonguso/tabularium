"""Local voice channel over the durable inbox and the coordinator's shared conversation."""
import argparse
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from tabularium.core import roster
from tabularium.records import sqlite_db

_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_URL_RE = re.compile(r'https?://|www\.', re.IGNORECASE)
_PATH_RE = re.compile(r'(?:[A-Za-z]:\\|/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+|\b\w+\.(?:py|js|ts|sql|json|toml|md|csv|xlsx|pdf|png)\b)')
_LIST_LINE_RE = re.compile(r'^\s*(?:[-*•]|\d+[.)])\s+\S')
_NUMBER_TOKEN_RE = re.compile(r'(?<![A-Za-z])\d+(?:[.,:]\d+)?%?(?![A-Za-z])')
DISMISSAL_PHRASES = (
    'stop listening',
    'go to sleep',
    "that's all",
    'thats all',
    '休息吧',
    '不用听了',
    '先这样',
    '退下吧',
)


def listener():
    """The agent the voice channel speaks to: this installation's coordinator."""
    return roster.role_of('coordinator')


def spoken_telegram_notice(text):
    """Short spoken heads-up when a voice turn's answer was routed to Telegram as text."""
    if _CJK_RE.search(text or ''):
        return '已经发到你的 Telegram 了。'
    return "I've sent that to your Telegram."


def needs_visual_text(text):
    """True when a reply carries structured, dense, or visual content better read on Telegram than spoken."""
    body = (text or '').strip()
    if not body:
        return True
    if body.startswith('[Sent '):
        return True
    if len(body) > 420 or body.count('\n\n') >= 2:
        return True
    if '```' in body or '`' in body or '$$' in body or '\\[' in body or '\\frac' in body:
        return True
    if _URL_RE.search(body) or _PATH_RE.search(body):
        return True
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if sum(1 for ln in lines if '|' in ln) >= 2:
        return True
    if sum(1 for ln in lines if _LIST_LINE_RE.match(ln)) >= 2:
        return True
    if len(lines) >= 2 and sum(1 for ln in lines if _NUMBER_TOKEN_RE.search(ln)) >= 2:
        return True
    if len(_NUMBER_TOKEN_RE.findall(body)) >= 4:
        return True
    return False


def _is_dismissal(text):
    cleaned = re.sub(r'[\s.,!?;:。，！？；：]+$', '', (text or '').strip()).casefold()
    if cleaned in DISMISSAL_PHRASES:
        return True
    for prefix in ('thanks', 'thank you', 'ok', 'okay', 'alright', '好的', '好', '行', '谢谢'):
        for phrase in DISMISSAL_PHRASES:
            if cleaned in (f'{prefix} {phrase}', f'{prefix}, {phrase}', f'{prefix}，{phrase}'):
                return True
    return False


def resolve_audio_devices(saved, devices, apis):
    """Bind names and host API, never a previous boot's numeric device index."""
    result = []
    for direction in ('input', 'output'):
        identity = saved[direction]
        matches = [i for i, device in enumerate(devices)
                   if device['name'] == identity['name'] and apis[device['hostapi']]['name'] == identity['api']
                   and device['max_' + direction + '_channels'] > 0]
        if len(matches) != 1:
            raise ValueError(f"Saved {direction} device is missing or ambiguous. Reconnect it or supply an explicit --{direction}-device.")
        result.append(matches[0])
    if devices[result[0]]['hostapi'] != devices[result[1]]['hostapi']:
        raise ValueError('Microphone and speaker must use the same audio host API.')
    return tuple(result)


class VoiceGate:
    """One request per wake.

    - Asleep (`until == 0`): background speech never leaves the process.
    - `wake()` opens `idle_seconds` for one request.
    - `utterance_accepted()`: the local checks passed; capture closes while the utterance is transcribed.
    - `utterance_dropped()`: it was not a request (noise, a filler, the wake phrase alone); the window reopens.
    - `heard(text)`: the request leaves; capture stays closed while the coordinator works, however long.
    - `reply_finished()`: the coordinator has just finished speaking; `followup_seconds` for one follow-up.
    - While the coordinator is speaking (`speaking == True`), `active` is False so playback audio never
      becomes a request; only the local wake phrase interrupts.
    """

    def __init__(self, idle_seconds=25, followup_seconds=8, clock=time.monotonic):
        self.clock = clock
        self.idle_seconds = idle_seconds
        self.followup_seconds = followup_seconds
        self.until = 0
        self.speaking = False
        self.error = None
        self.followup, self.transcribing, self.epoch = False, False, 0

    @property
    def active(self):
        return self.error is None and not self.speaking and self.clock() < self.until

    @property
    def open(self):
        # A capture deadline stops new audio, not a transcription already in flight.
        return self.error is None and (bool(self.until) or self.transcribing)

    def wake(self):
        self.speaking = False
        self.transcribing = False
        self.followup = False
        self.until = self.clock() + self.idle_seconds
        self.epoch += 1

    def utterance_accepted(self):
        if self.error is None:
            self.transcribing = True
            self.until = 0

    def utterance_dropped(self):
        self.transcribing = False
        if self.error is None:
            self.until = self.clock() + (self.followup_seconds if self.followup else self.idle_seconds)

    def reply_finished(self):
        if self.error is None:
            self.followup, self.transcribing = True, False
            self.until = self.clock() + self.followup_seconds

    def sleep(self):
        self.until = 0
        self.followup, self.transcribing = False, False
        self.epoch += 1

    def heard(self, text):
        if not self.open or self.speaking or not text or not text.strip():
            return None
        text = text.strip()
        if _is_dismissal(text):
            self.sleep()
            return None
        self.transcribing = False
        self.until = 0
        return text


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

    def write_health(self, mode, **extra):
        path = self.state.path.parent / 'health.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {'pid': os.getpid(), 'updated': round(time.time(), 3), 'mode': mode, **extra}
        output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8')
        try:
            json.dump(payload, output, ensure_ascii=False)
            output.flush()
            output.close()
            os.replace(output.name, path)
        finally:
            output.close()
            Path(output.name).unlink(missing_ok=True)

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
        db = sqlite_db.connect(path, readonly=True, timeout=3)
        try:
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def enqueue(self, text):
        from tabularium.records.task_decisions import verdict
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError('Speak a nonempty request of at most 4000 characters; nothing was sent.')
        entry = dict(channel='voice', client_id='voice-' + uuid.uuid4().hex, agent=self.agent, text=text.strip())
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
                rows = self._read(
                    "SELECT id,chat,payload FROM jobs WHERE json_extract(payload,'$.client_id')=? "
                    "AND json_extract(payload,'$.channel') IN ('dashboard','voice')",
                    (entry['client_id'],), database='inbox',
                )
                receipt = {'job': rows[0]['id']} if rows else post(entry)
                if not isinstance(receipt, dict) or type(receipt.get('job')) is not int:
                    raise ValueError('Dashboard did not return a durable inbox receipt; request remains queued locally.')
                rows = self._read('SELECT chat,payload FROM jobs WHERE id=?', (receipt['job'],), database='inbox')
                payload = json.loads(rows[0]['payload']) if rows else {}
                if (payload.get('client_id') != entry['client_id'] or payload.get('text') != entry['text']
                        or payload.get('channel') not in ('dashboard', 'voice')
                        or (payload.get('decision_id') or None) != entry.get('decision_id')):
                    raise ValueError('Receipt does not match the saved voice request; it remains queued locally.')
                self.state.lock.acquire()
                try:
                    self.state.data['pending'] = [e for e in self.state.data['pending'] if e['client_id'] != entry['client_id']]
                    self.state.data['last_receipt'] = dict(client_id=entry['client_id'], job=receipt['job'], chat=rows[0]['chat'])
                    if entry.get('decision_id') == self.state.data.get('question'):
                        self.state.data['question'] = None
                    self.state.save()
                    print('Voice request accepted as inbox job ' + str(receipt['job']) + '.', flush=True)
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
                    and playback.get('status') in ('spoken', 'text', 'silent', 'interrupted', 'failed')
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
        columns = self._read('PRAGMA table_info(outbox)')
        modality = 'modality' if any(c['name'] == 'modality' for c in columns) else 'NULL AS modality'
        rows = self._read(
            "SELECT id,coalesce(nullif(original,''),text) text,job,decision,channel,status," + modality + " FROM outbox "
            "WHERE id>? AND chat=? AND first=1 ORDER BY id LIMIT 20",
            (self.state.data['cursor'], chat),
        )
        for row in rows:
            if row['modality'] == 'text' and row['channel'] == 'telegram':
                chunks = self._read(
                    'SELECT status FROM outbox WHERE id>=? AND id<coalesce('
                    '(SELECT min(id) FROM outbox WHERE first=1 AND id>?),'
                    '(SELECT max(id)+1 FROM outbox))',
                    (row['id'], row['id']),
                )
                statuses = {chunk['status'] for chunk in chunks}
                row['status'] = 'failed' if 'failed' in statuses else 'pending' if 'pending' in statuses else row['status']
        return rows

    def begin_playback(self, reply):
        self.state.lock.acquire()
        try:
            self.state.data['cursor'] = reply['id']
            self.state.data['question'] = None
            self.state.data['playback'] = dict(
                id=reply['id'], status='playing', decision=reply.get('decision'),
                request=self.state.data.get('awaiting_reply'),
            )
            self.state.save()
        finally:
            self.state.lock.release()

    def end_playback(self, status):
        if status not in ('spoken', 'text', 'silent', 'interrupted', 'failed'):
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
    parser = argparse.ArgumentParser(
        description='Local voice channel. Say "Hey" and the coordinator name, then one request.'
    )
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--input-device', type=int)
    parser.add_argument('--output-device', type=int)
    parser.add_argument('--idle-seconds', type=float, default=25)
    parser.add_argument('--followup-seconds', type=float, default=8)
    parser.add_argument('--wake-model', type=Path)
    parser.add_argument('--log-file', type=Path)
    parser.add_argument('--devices', action='store_true')
    parser.add_argument('--enrol', action='store_true', help="Record the owner's voice once; requests are then checked against it.")
    parser.add_argument('--enrol-seconds', type=float, default=20)
    args = parser.parse_args()
    os.environ['TABULARIUM_HOME'] = str(args.home.resolve())
    from tabularium.channels.voice_livekit import enrol, run
    try:
        enrol(args) if args.enrol else run(args)
    except roster.RosterError as exc:
        raise SystemExit(str(exc))


if __name__ == '__main__':
    main()
