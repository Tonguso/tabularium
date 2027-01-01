"""Lessons: one flow, the owner's (2026-10-12); a lesson names its cause (2026-11-10).

    record  ->  show the proposed improvement  ->  apply it after his go  ->  check whether it works
    candidate   proposed                          applied                    verified (or back to candidate)

Before this there were three paths that disagreed: approve a lesson and then separately approve a skill edit
(approve / mark_folded), an operator-only deploy that injected "validated guidance" beside the skill (deploy /
guidance, never used), and a weekly script that batched candidates into grouped changes (learning_loop.py). Now the
thing the owner approves is the exact edit, the runtime applies exactly that edit, and the lesson stays open until a real
task shows whether the failure recurred. A model cannot move a lesson past 'candidate' through project_record; only
these functions change its status, and approval needs the owner's own words from the conversation record.

2026-10-24, after the coordinator's survey of learning frameworks (ACE's delta edits): an approved lesson that adds a rule is
appended as one entry in the skill's "## Lessons" ledger, tagged with its key, never as a rewrite of the skill's
prose. Every check on a later task counts for the entry (helped / hurt), and a verified entry keeps being counted.
The weekly digest names entries that hurt more than they helped and entries that look alike, for the owner to retire or
merge; retire removes the entry on his words. Nothing here grades a lesson from the agent's opinion: counts come from
recorded checks, each with evidence.

2026-11-10, "Lessons That Change Methods" (docs/design): a month of lessons had produced nineteen ledger reminders and no
rewritten rule, while one failure recurred 116 times as unread candidates. A failure is an observation; a lesson is a
claim about a cause, anchored in the method (a passage quoted from it, or the statement that it is silent), with the
observations it explains as evidence. The edit rewrites the anchored rule; appending is allowed only where the method
is silent, and never past LEDGER_CAP entries. A check counts only when it is bound to a task, a receipt in the records
and the method version; otherwise it is a judgement, kept and shown, counting nothing. "apply it" on a skill without
usable cases applies nothing: the owner chooses no trial or a case first. Fold absorbs proven entries into prose.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from tabularium.records import sqlite_db
from tabularium.records.project_store import ProjectStore
from tabularium.core import roster

OPEN = ("candidate", "proposed", "applied")
LEDGER = "## Lessons"
LEDGER_NOTE = ("Entries added by approved lessons (tabularium.learning.learning). Each is checked on later tasks and counted; "
               "retired entries are removed. Edit this section only through the lesson tool.")
LEDGER_CAP = 5           # net additions: a ledger never grows past this; rewrites, removals and folds are always allowed
RECEIPT = re.compile(r'^(task|verification|message):(\d+)$')
TASK_SOURCE = re.compile(r'[\\/]background[\\/](\d+)[\\/]')


def checks_of(d):
    """A lesson's checks as records. Early lessons (model-written, October 2026) hold `checks` as one string or as
    bare strings; each is read as a judgement with that text as its evidence and no verdict."""
    raw = d.get('checks')
    items = raw if isinstance(raw, list) else ([raw] if raw else [])
    return [c if isinstance(c, dict) else {'worked': None, 'evidence': str(c), 'judgement': True, 'at': d.get('_updated', 0)} for c in items]


def ledger_entries(text):
    return [l for l in text.splitlines() if l.startswith("- [lesson-")]


def ledger_entry(key, text, at=None):
    return f"- [{key}] ({time.strftime('%Y-%m-%d', time.localtime(at or time.time()))}) " + " ".join(text.split())


def add_entry(text, key, new_text, at=None):
    """Append one ledger entry at the end of the skill, creating the ledger section once."""
    entry = ledger_entry(key, new_text, at)
    body = text.rstrip("\n")
    if LEDGER not in body:
        body += f"\n\n{LEDGER}\n{LEDGER_NOTE}\n"
    return body + "\n" + entry + "\n"


def remove_entry(text, key):
    """Drop the ledger line tagged with `key`; True when a line was removed."""
    lines = text.splitlines(keepends=True)
    kept = [l for l in lines if not l.startswith(f"- [{key}]")]
    return "".join(kept), len(kept) != len(lines)


def propose(root, chat, content, source, task_type='other'):
    """Record a lesson: an observed failure and the correction it suggests. Status 'candidate'."""
    content = ' '.join(content.split())
    if not content: raise ValueError('A lesson needs an observed failure and proposed correction.')
    key = 'lesson-' + hashlib.sha256((str(source) + '\n' + content).encode()).hexdigest()[:16]
    store = ProjectStore(root)
    previous = store.manage(chat, 'read', 'lesson', key)
    if 'error' not in previous: return key
    store.manage(chat, 'save', 'lesson', key, dict(title=content[:160], failure=content, source=source,
        candidate_change=content, checks=[], limitations=f'Candidate: show {roster.owner()} the proposed skill edit before anything changes.',
        status='candidate', task_types=[task_type], created=time.time()))
    from tabularium.learning import lesson_cases   # every lesson carries its own benchmark case (2026-10-26)
    lesson_cases.draft(root, chat, key)
    return key


def _owner_message_row(recall: Path, chat, source_id: int):
    from tabularium.memory.conversation_recall import is_background_source
    with closing(sqlite_db.connect(recall, readonly=True)) as db:
        row = db.execute('SELECT * FROM messages WHERE id=? AND chat=?', (int(source_id), str(chat))).fetchone()
    if not row or row['speaker'] != 'user':
        return None
    if 'source' in row.keys() and is_background_source(row['source']):
        return None
    return row


def owner_said(root, chat, source_id, quote):
    """The owner's own words: message id + exact quote, checked against the conversation record, or ValueError."""
    recall = Path(root).resolve() / 'task_state/conversation_recall.sqlite3'
    row = _owner_message_row(recall, chat, source_id)
    if not (quote or '').strip() or not row or quote not in row['text']:
        raise ValueError('Exact user approval quote not found.')


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(root, chat, key):
    """One lesson's data, or ValueError."""
    with closing(ProjectStore(Path(root).resolve()).connect()) as db:
        rec = db.execute("SELECT data FROM records WHERE chat=? AND kind='lesson' AND key=?", (chat, key)).fetchone()
    if not rec: raise ValueError('No such lesson.')
    return json.loads(rec['data'])


def set_trial(root, chat, key, record):
    """The trial record on a proposed lesson (tabularium.learning.trials writes it; the model cannot)."""
    def change(d):
        if d.get('status') != 'proposed': raise ValueError('Only a proposed lesson has a trial.')
        d['trial'] = record
    _update(root, chat, key, change)


def _update(root, chat, key, change):
    """Read-modify-write one lesson under a write lock, keeping the previous version in history."""
    store = ProjectStore(Path(root).resolve())
    with closing(store.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        rec = db.execute("SELECT * FROM records WHERE chat=? AND kind='lesson' AND key=?", (chat, key)).fetchone()
        if not rec: raise ValueError('No such lesson.')
        d = json.loads(rec['data'])
        result = change(d)
        db.execute('INSERT INTO history VALUES(?,?,?,?,?,?)', tuple(rec))
        db.execute('INSERT OR REPLACE INTO records VALUES(?,?,?,?,?,?)',
                   (chat, 'lesson', key, rec['version'] + 1, json.dumps(d, ensure_ascii=False), time.time()))
    return result


FORBIDDEN_CHECK_IMPORTS = frozenset({
    'subprocess', 'socket', 'urllib', 'requests', 'http', 'httpx', 'shutil', 'ctypes', 'winreg', 'webbrowser', 'multiprocessing',
})


def resolve_skill_path(root, method_path):
    """Resolve `method_path`, transparently mapping legacy `<agent>/skills/<rel>` paths to shared `<home>/skills/<rel>`."""
    from tabularium.learning import layers
    return layers.resolve_skill_path(root, method_path)


def is_check_script(root, method_path):
    """True when `method_path` is a deterministic Python validator `<skills>/<skill>/checks/<name>.py`."""
    root = Path(root).resolve()
    p = resolve_skill_path(root, method_path)
    for skills_dir in (root / 'skills', root.parent / 'skills'):
        if p.is_relative_to(skills_dir):
            rel = p.relative_to(skills_dir)
            return (len(rel.parts) == 3 and rel.parts[1] == 'checks' and bool(re.fullmatch(r'[a-z0-9_]+\.py', rel.parts[2]))
                    and (skills_dir / rel.parts[0] / 'SKILL.md').is_file())
    return False


def is_helper_script(root, method_path):
    """True when `method_path` is a reusable Python skill tool `<skills>/<skill>/scripts/<name>.py`."""
    root = Path(root).resolve()
    p = resolve_skill_path(root, method_path)
    for skills_dir in (root / 'skills', root.parent / 'skills'):
        if p.is_relative_to(skills_dir):
            rel = p.relative_to(skills_dir)
            return (len(rel.parts) == 3 and rel.parts[1] == 'scripts' and bool(re.fullmatch(r'[a-z0-9_]+\.py', rel.parts[2]))
                    and (skills_dir / rel.parts[0] / 'SKILL.md').is_file())
    return False


def validate_helper_script(code: str):
    """Executable skill scripts cost zero prompt tokens; verify clean Python syntax and no embedded secrets."""
    import ast
    try:
        ast.parse(code or '')
    except SyntaxError as exc:
        raise ValueError(f'Helper script has a syntax error: {exc}') from None
    if re.search(r'(?:sk-[A-Za-z0-9_-]{16,}|\bBearer\s+[A-Za-z0-9._-]{15,})', code or ''):
        raise ValueError('Helper script cannot contain embedded credentials.')


def validate_check_script(code: str):
    """Check scripts cost zero prompt tokens and run before delivery; they must parse cleanly, define `check(path)`,
    and import no network, shell or destructive modules."""
    import ast
    try:
        tree = ast.parse(code or '')
    except SyntaxError as exc:
        raise ValueError(f'Check script has a syntax error: {exc}') from None
    has_check = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if top in FORBIDDEN_CHECK_IMPORTS:
                    raise ValueError(f'Check script cannot import {top}; keep checks pure local file inspectors.')
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split('.')[0]
            if top in FORBIDDEN_CHECK_IMPORTS:
                raise ValueError(f'Check script cannot import {top}; keep checks pure local file inspectors.')
        elif isinstance(node, ast.FunctionDef) and node.name == 'check' and (len(node.args.args) >= 1 or node.args.vararg):
            has_check = True
    if not has_check:
        raise ValueError('Check script must define `def check(path):` returning a list of issue strings ([] when clean).')


def still_applies(method, p):
    """The edit still applies as the owner saw it: the passage it replaces appears exactly once. Other changes to the same
    file, sibling edits and version bumps among them, do not invalidate it (2026-11-08: ten approved edits had failed
    a whole-file hash check because other approved edits landed first)."""
    method = Path(method)
    if (p.get('check_script') or p.get('helper_script')) and not p.get('current_text'):
        if method.exists():
            raise ValueError(f'Script {method.name} already exists; propose against its current text.')
        return
    if not method.is_file():
        raise ValueError('The target method file no longer exists; propose it again.')
    if p.get('current_text') and method.read_text(encoding='utf-8').count(p['current_text']) != 1:
        raise ValueError('The passage this edit replaces is no longer in the skill as proposed; propose it again.')


def _skill_file(root, method_path, allow_new_check=False, anchor=''):
    from tabularium.learning import layers
    return layers.target(root, method_path, anchor=anchor, allow_new_check=allow_new_check).path


STOP = {'about', 'after', 'again', 'against', 'always', 'another', 'because', 'before', 'being', 'between', 'could',
        'every', 'first', 'never', 'other', 'should', 'since', 'still', 'their', 'there', 'these', 'those', 'through',
        'under', 'until', 'where', 'which', 'while', 'without', 'within', 'would', 'skill', 'skills'}


def names():
    """The owner's and the agents' names as the roster has them, lower-cased: in every lesson, so never distinctive."""
    cast = roster.current()
    return {word.lower() for word in (cast.owner, *(n for agent in cast.agents for n in (agent.name, agent.display, agent.short)))}


def distinctive(text):
    stop = STOP | names()
    return {w for w in re.findall(r"[a-z]{5,}", str(text).lower()) if w not in stop}


def overlaps(root, method, anchor):
    """Passages of the agent's other skills that carry the rule the anchor carries: a line sharing at least four of the
    anchor's distinctive words and half of them. Found by code (2026-11-14), so a proposal cannot rewrite a rule in
    one skill and leave its twin in another saying the old thing; the agent edits each with the proposal or says why
    it stays."""
    words = distinctive(anchor)
    if len(words) < 4:
        return []
    root = Path(root).resolve()
    by_name = {}
    try:
        include_shared = roster.role(root.name).learns
    except (KeyError, ValueError):
        include_shared = True
    if include_shared and (root.parent / 'skills').is_dir():
        for sf in sorted((root.parent / 'skills').glob('*/SKILL.md')):
            by_name[sf.parent.name] = sf
    if (root / 'skills').is_dir():
        for sf in sorted((root / 'skills').glob('*/SKILL.md')):
            by_name[sf.parent.name] = sf
    files = [root / 'SKILL.md', *by_name.values()]
    out = []
    for f in files:
        if not f.is_file() or f.resolve() == Path(method).resolve():
            continue
        for line in f.read_text(encoding='utf-8', errors='replace').splitlines():
            shared = words & distinctive(line)
            if len(shared) >= 4 and len(shared) * 2 >= len(words):
                out.append({'method_path': str(f), 'passage': line.strip()})
    return out


def check_siblings(root, method, anchor, given):
    """Every passage overlaps() finds is answered in cause.siblings: current_text quoted exactly, with new_text (no
    longer than it) or keep (why it stays). Returns the siblings as the proposal records them."""
    root = Path(root).resolve()
    entries = []
    for s in (given or []):
        s = dict(s or {})
        file = _skill_file(root, s.get('method_path') or '')
        current, new, keep = str(s.get('current_text') or ''), str(s.get('new_text') or ''), ' '.join(str(s.get('keep') or '').split())
        delete = bool(s.get('delete'))
        if file.read_text(encoding='utf-8').count(current) != 1:
            raise ValueError(f'cause.siblings: current_text must appear exactly once in {file.name} ({file.parent.name}).')
        if (bool(new.strip()) + bool(keep) + delete) != 1:
            raise ValueError('cause.siblings: each sibling has new_text (the edit made with this one), delete (the passage goes), '
                             'or keep (why it stays), one of the three.')
        if new and len(' '.join(new.split())) > len(' '.join(current.split())):
            raise ValueError(f'A lesson never lengthens a method: the sibling edit in {file.name} is longer than the passage it replaces.')
        entries.append({'method_path': str(file), 'current_text': current, 'new_text': new, 'keep': keep, 'delete': delete})
    missing = [o for o in overlaps(root, method, anchor)
               if not any(Path(e['method_path']) == Path(o['method_path']) and o['passage'] in e['current_text'] for e in entries)]
    if missing:
        listed = '; '.join(f"{Path(o['method_path']).parent.name}/{Path(o['method_path']).name}: \"{o['passage'][:160]}\"" for o in missing)
        raise ValueError('The same rule lives in other skills; a rewrite here leaves them saying the old thing. List each under '
                         'cause.siblings with current_text quoted exactly and new_text (the edit, no longer) or keep (why it stays): ' + listed)
    return entries


def check_cause(method, text, cause, current_text, new_text='', root=None):
    """The decision in the method that allowed the failure, in the shape of a change of method rather than a patch
    (2026-11-14): a claim; an anchor quoted from the method (present once, and the edit rewrites it) or the statement
    that the method is silent at a named place (then the edit may append); the words of the anchor that carried the
    decision (deletes), which the edit must remove, so a rule cannot be kept with a new one beside it; two designs
    considered (alternatives); and an answer for every passage of another skill that carries the same rule
    (siblings, found by the runtime). The claim and the choice are the owner's to judge against the instances."""
    cause = dict(cause or {})
    claim = ' '.join(str(cause.get('claim') or '').split())
    anchor, silent = str(cause.get('anchor') or ''), ' '.join(str(cause.get('silent_at') or '').split())
    if not claim:
        raise ValueError('A proposal names its cause: the decision in the method that allowed the failure (cause.claim).')
    if anchor:
        if text.count(anchor) != 1:
            raise ValueError('cause.anchor must be quoted exactly from the method file and occur once.')
        if anchor not in (current_text or ''):
            raise ValueError('The edit rewrites the rule the cause anchors: current_text must contain the anchor.')
    elif not silent:
        raise ValueError('cause needs an anchor quoted from the method, or silent_at: where the method says nothing.')
    deletes = ' '.join(str(cause.get('deletes') or '').split())
    if anchor:
        if not deletes or deletes not in ' '.join(anchor.split()):
            raise ValueError('cause.deletes quotes, from the anchor, the words that carried the decision the failure came from; '
                             'the edit removes them.')
        if deletes in ' '.join(str(new_text or '').split()):
            raise ValueError(f'The edit keeps the decision it names ("{deletes[:80]}") and writes beside it: a rule beside the old '
                             'one is a patch. Delete it and write the right rule in its place.')
    alternatives = [' '.join(str(a).split()) for a in (cause.get('alternatives') or []) if str(a).strip()]
    if anchor and (len(alternatives) < 2 or len(set(alternatives)) < 2):      # a rewrite is a design choice; an addition where the method is silent is bounded by the ledger
        raise ValueError('cause.alternatives names two different designs considered for this method before the edit, one line '
                         'each; the edit is the one chosen against the other.')
    siblings = check_siblings(root, method, anchor, cause.get('siblings')) if root is not None and anchor else []
    return {'claim': claim, 'anchor': anchor, 'silent_at': silent, 'deletes': deletes, 'alternatives': alternatives[:2],
            'siblings': siblings, 'file_sha256': _sha(method) if Path(method).is_file() else ''}


def describe_cause(c, explained):
    """The proposal as the owner reads it: the cause, what the edit deletes, the designs considered, the sibling rules."""
    lines = [f"CAUSE: {c['claim']}", f"ANCHOR: {c['anchor']}" if c.get('anchor') else f"THE METHOD IS SILENT AT: {c.get('silent_at', '')}"]
    if c.get('deletes'):
        lines.append(f"DELETES: {c['deletes']}")
    if c.get('alternatives'):
        lines.append('CONSIDERED: ' + ' | '.join(f"({i + 1}) {a}" for i, a in enumerate(c['alternatives'])))
    for s in c.get('siblings') or []:
        where = f"{Path(s['method_path']).parent.name}/{Path(s['method_path']).name}"
        lines.append(f"ALSO IN {where}: " + (f"keep ({s['keep']})" if s.get('keep') else f"DELETE: {s['current_text']}" if s.get('delete')
                                              else f"REPLACE: {s['current_text']} WITH: {s['new_text']}"))
    lines.append(f"EXPLAINS: {', '.join(explained)}")
    return '\n'.join(lines) + '\n'


def has_receipt(root, chat, d):
    """An observation with a receipt: its source is the owner's message in the conversation record, or a task
    whose folder is in this agent's records."""
    root = Path(root).resolve()
    source = str(d.get('source') or '')
    m = re.match(r'message:(\d+)$', source)
    if m:
        recall = root / 'task_state/conversation_recall.sqlite3'
        if not recall.exists(): return False
        with closing(sqlite_db.connect(recall, readonly=True, row_factory=None)) as db:
            return bool(db.execute("SELECT 1 FROM messages WHERE id=? AND chat=? AND speaker='user'", (int(m.group(1)), str(chat))).fetchone())
    m = TASK_SOURCE.search(source)
    return bool(m and (root / 'task_state' / 'background' / m.group(1)).is_dir())


def _section_key(text: str, passage: str) -> str:
    """Nearest preceding markdown heading for `passage` inside `text`, so unrelated sections of SKILL.md do not lock each other."""
    if not text or not passage:
        return ""
    idx = text.find(passage)
    if idx < 0:
        return ""
    heads = list(re.finditer(r"(?m)^(#{1,3}\s+[^\n]+)", text[:idx]))
    return heads[-1].group(1).strip() if heads else "__preamble__"


def _proposals_conflict(method_text: str, cur_a: str, cur_b: str) -> bool:
    if not cur_a or not cur_b:
        return False
    if cur_a in cur_b or cur_b in cur_a:
        return True
    pos_a, pos_b = method_text.find(cur_a), method_text.find(cur_b)
    if pos_a >= 0 and pos_b >= 0:
        end_a, end_b = pos_a + len(cur_a), pos_b + len(cur_b)
        if max(pos_a, pos_b) < min(end_a, end_b):
            return True
    return _section_key(method_text, cur_a) == _section_key(method_text, cur_b)


def check_explains(root, chat, key, method, explains, rewrite=True, current_text=""):
    """The observations this cause accounts for: open lessons of this agent about the same method, or about no method
    yet. The proposing lesson is one of them. One instance is enough when it carries a receipt; a claim with neither
    receipt nor a second instance is an observation and stays a candidate."""
    keys = []
    for k in [key, *(explains or [])]:
        if k in keys: continue
        d = read(root, chat, k)
        if k != key and d.get('status') not in OPEN:
            raise ValueError(f'{k} is not an open observation.')
        other = (d.get('proposal') or {}).get('method_path')
        if other and resolve_skill_path(root, other) != method:
            raise ValueError(f'{k} is about {Path(other).name}, not {method.name}.')
        keys.append(k)
    if len(keys) == 1 and not has_receipt(root, chat, read(root, chat, key)):
        raise ValueError('One instance without a receipt is an observation, not a cause: name the other observations '
                         'this cause explains (explains), or record it from the task or message that showed it.')
    # Two pending rewrites conflict only when they touch overlapping spans or the same section of the skill file
    # (2026-11-28: a Mobilerun Portal tweak on the coordinator's SKILL.md had blocked an unrelated quant-research rule).
    method_text = method.read_text(encoding='utf-8', errors='replace') if method.is_file() else ''
    standing = [k for k, d in _lessons(root, chat, ('proposed',))
                if k != key and k not in keys and (d.get('proposal') or {}).get('current_text')
                and resolve_skill_path(root, (d.get('proposal') or {}).get('method_path', '')) == method
                and (not current_text or _proposals_conflict(method_text, current_text, (d.get('proposal') or {}).get('current_text', '')))]
    if standing and rewrite:
        raise ValueError(f'{method.name} ({method.parent.name}) already has a pending proposal: {", ".join(standing)}. One '
                         'method, one proposal: explain its observations in this one (explains) and it replaces them, '
                         'or retire them first.')
    return keys


def propose_change(root, chat, key, method_path, current_text, new_text, cause=None, explains=None):
    """Step 2: the exact edit the owner will see, with its cause (check_cause) and the observations it explains
    (check_explains). current_text must occur exactly once in the skill file; empty appends new_text as a ledger
    entry, allowed only where the cause says the method is silent and while the ledger is under LEDGER_CAP — or writes
    a deterministic Python check script under skills/<skill>/checks/*.py (0 prompt tokens). The file's hash is kept,
    so the edit applied later is the edit he saw."""
    check_script = is_check_script(root, method_path)
    helper_script = is_helper_script(root, method_path)
    code_script = check_script or helper_script
    from tabularium.learning import layers
    layer_info = layers.target(root, method_path, anchor=(current_text or (cause or {}).get('anchor') or ''), allow_new_check=code_script)
    method = layer_info.path
    is_json = method.suffix.lower() == '.json'
    text = method.read_text(encoding='utf-8') if method.is_file() else ''
    if not (new_text or '').strip() and not current_text:
        raise ValueError('new_text is empty: nothing to add. A deletion quotes the passage that goes in current_text.')
    if is_json and not current_text:
        raise ValueError('JSON configuration edits must specify current_text to replace.')
    if current_text and text.count(current_text) != 1:
        raise ValueError('current_text must appear exactly once in the skill file; quote it exactly.')
    if check_script:
        rendered = text.replace(current_text, new_text, 1) if current_text else new_text
        if rendered.strip():
            validate_check_script(rendered)
    elif helper_script:
        rendered = text.replace(current_text, new_text, 1) if current_text else new_text
        if rendered.strip():
            validate_helper_script(rendered)
    elif is_json:
        rendered = text.replace(current_text, new_text, 1)
        try:
            json.loads(rendered)
        except ValueError as exc:
            raise ValueError(f'Edited JSON file does not parse as valid JSON: {exc}') from exc
    else:
        old, new = len(' '.join(current_text.split())) if current_text else 0, len(' '.join(new_text.split()))
        if current_text and new > old:
            # 2026-11-14: all fourteen pending edits kept or reworded the anchored rule and added sentences after it; a
            # rule beside the old one is a patch. A lesson never lengthens a method.
            raise ValueError(f'A lesson never lengthens a method: the replacement ({new} characters) is longer than the '
                             f'passage it replaces ({old}). Delete the rule that allowed the failure and write the right '
                             'one in its place, no longer; where the method is silent, add through the ledger (silent_at).')
    cause = check_cause(method, text, cause, current_text, new_text, None if (code_script or is_json) else root)
    cause['file_sha256'] = _sha(method) if method.is_file() else ''
    explained = check_explains(root, chat, key, method, explains, rewrite=bool(current_text) or code_script, current_text=current_text or '')
    if not code_script and not is_json and not current_text and len(ledger_entries(text)) >= LEDGER_CAP:
        raise ValueError(f'The ledger of {method.name} holds {LEDGER_CAP} entries: rewrite the rule the cause anchors, '
                         'or fold proven entries into the prose first.')

    from tabularium.learning import trials as _trials
    critic_verdict = _trials.evaluate_specificity(root, chat, key, new_text, method_path=method)

    def change(d):
        if d.get('status') not in ('candidate', 'proposed'):
            raise ValueError('Only a candidate or a pending proposal can be (re)proposed.')
        if d.get('trial', {}).get('version') == 2 and not d['trial'].get('notified'):
            raise ValueError('A trial is running; wait for its comparison before changing the proposal.')
        if d.get('trial'):
            d.setdefault('trial_history', []).append(d.pop('trial'))
        d['status'] = 'proposed'
        d['proposal'] = {'method_path': str(method), 'layer': layer_info.name, 'current_text': current_text or '', 'new_text': new_text,
                         'file_sha256': _sha(method) if method.is_file() else '', 'at': time.time(),
                         'critic': critic_verdict,
                         **({'check_script': True} if check_script else {}),
                         **({'helper_script': True} if helper_script else {})}
        d['cause'] = cause; d['explains'] = explained
        d.pop('go_blocked', None)
        case = d.get('case') or {}
        if case.get('status') == 'draft' and not case.get('requirements'):
            case['rule'] = ' '.join(new_text.split())[:500]     # the case states the rule as the skill will carry it (2026-11-02)
    _update(root, chat, key, change)
    for k in explained:                                     # the proposals this one replaces leave the owner's list
        if k != key and read(root, chat, k).get('status') == 'proposed':
            _update(root, chat, k, lambda d: d.update(status='folded', folded_into=key, folded_at=time.time()))
    from tabularium.learning import lesson_cases
    lesson_cases.auto_populate(root, chat, key)
    shown = (f"Proposed {'check script ' if check_script else 'change to '}{method.name} ({method.parent.name}):\n" + describe_cause(cause, explained)
             + ((f"REPLACE:\n{current_text}\nWITH:\n{new_text}" if new_text.strip() else f"DELETE:\n{current_text}") if current_text
                else (f"NEW CHECK SCRIPT:\n{new_text}" if check_script else f"ADD AT THE END:\n{new_text}")))
    return {'key': key, 'status': 'proposed', 'show_owner': shown}


def propose_fold(root, chat, method_path, current_text, new_text, keys, source='fold'):
    """Fold: ledger entries with measured checks absorbed into the skill's prose. One proposal, approved like any
    edit, applied in one write guarded by the file's hash; the entries' keys stay on the record as the provenance of
    the prose. An entry without a measured check can be retired, not folded."""
    method = _skill_file(root, method_path)
    text = method.read_text(encoding='utf-8')
    if not (current_text or '').strip() or text.count(current_text) != 1:
        raise ValueError('A fold rewrites prose: current_text must occur exactly once in the skill file.')
    if not (new_text or '').strip(): raise ValueError('new_text is empty.')
    if not keys: raise ValueError('Name the ledger entries to fold.')
    for k in keys:
        d = read(root, chat, k)
        a = d.get('applied') or {}
        if d.get('status') not in ('applied', 'verified') or not a.get('entry') or resolve_skill_path(root, a.get('method_path', '')) != method:
            raise ValueError(f'{k} is not a ledger entry of {method.name}.')
        if not any(not c.get('judgement') for c in checks_of(d)):
            raise ValueError(f'{k} has no measured check; it can be retired, not folded.')
        if f'- [{k}]' not in text:
            raise ValueError(f'{k} is not in the ledger of {method.name}.')
    key = propose(root, chat, f'Fold {len(keys)} ledger entries of {method.name} into its prose: ' + ' '.join(new_text.split())[:120], source)

    def change(d):
        d['status'] = 'proposed'
        d['proposal'] = {'method_path': str(method), 'current_text': current_text, 'new_text': new_text, 'fold': list(keys),
                         'file_sha256': _sha(method), 'at': time.time()}
    _update(root, chat, key, change)
    return {'key': key, 'status': 'proposed', 'show_owner': (f"Proposed fold in {method.name} ({method.parent.name}): "
            f"{len(keys)} ledger entries become prose.\nREPLACE:\n{current_text}\nWITH:\n{new_text}\nREMOVES ENTRIES: " + ', '.join(keys))}


def record(root, chat, content, source, method_path, current_text, new_text, task_type='other', cause=None, explains=None):
    """One step: the lesson and the exact skill edit it proposes, registered for the owner's go. A lesson without its edit
    is not recorded (2026-11-01: 183 candidates had been recorded, and of the last 41 only 6 ever got as far as a
    draft; the owner: [quote removed]). The edit is checked before anything is saved."""
    check_script = is_check_script(root, method_path) or is_helper_script(root, method_path)
    method = _skill_file(root, method_path, allow_new_check=check_script, anchor=current_text or '')
    text = method.read_text(encoding='utf-8') if method.is_file() else ''
    if not (new_text or '').strip(): raise ValueError('A lesson is recorded with its edit: new_text is empty.')
    if current_text and text.count(current_text) != 1:
        raise ValueError('current_text must appear exactly once in the skill file; quote it exactly.')
    key = propose(root, chat, content, source, task_type)
    try:
        return propose_change(root, chat, key, method, current_text, new_text, cause, explains)
    except ValueError as exc:   # the observation stays recorded as a candidate; the claim was refused
        raise ValueError(f'{exc} The observation is recorded as {key} (a candidate); propose again with lesson action=propose.')


def proposals(root, chat):
    """Edits awaiting the owner's go, oldest first: what the dashboard shows and the weekly message carries."""
    from tabularium.learning import lesson_cases
    out = []

    def stands(other):
        try: return read(root, chat, other).get('status', '')
        except ValueError: return ''
    for key, d in _lessons(root, chat, ('proposed',)):
        p = d.get('proposal') or {}
        if not p: continue
        trial = d.get('trial') or {}
        if trial.get('version') == 2 and not trial.get('notified'): continue   # running on his go: the runtime's work, not his
        if p.get('code_spec') and not p.get('release_ready') and p.get('build_status') != 'release_failed':
            continue   # unverified code specs never sit on the owner's list; only 4/4-gated releases (or withdrawn releases) do
        revision = d.get('revision') or {}
        if revision.get('task'): continue      # failed the trial his go started: with its author for a different wording
        method = resolve_skill_path(root, p['method_path']) if p.get('method_path') else Path('')
        skills = Path(root).resolve() / 'skills'
        shared_skills = Path(root).resolve().parent / 'skills'
        from tabularium.learning import layers as _layers
        if p.get('code_spec'):
            skill = _layers.normalize_rel_path(method, repo_root=Path(root).resolve().parent)
        elif method.is_relative_to(skills):
            skill = method.relative_to(skills).as_posix()
        elif method.is_relative_to(shared_skills):
            skill = method.relative_to(shared_skills).as_posix()
        else:
            skill = method.name
        if not p.get('code_spec') and d.get('case_requested') and not trial.get('notified'): continue   # his choice: a case first; back with the trial
        c = d.get('cause') or {}
        layer_name = p.get('layer') or _layers.infer_layer(root, method)
        verdict_prefix = 'Harness release' if p.get('release_ready') else ('Skill edit' if layer_name in ('skill', 'identity_ledger') else 'Harness edit')
        shown = describe_cause(c, d.get('explains') or [key]) if c else ''
        if p.get('code_spec'):
            shown += f"TARGET ({layer_name}): {skill}\nCHANGE SPEC:\n{p.get('new_text', '')}"
            if p.get('diff_preview'):
                shown += f"\n\nVERIFIED WORKTREE DIFF:\n{p['diff_preview']}"
            if p.get('gates'):
                g = p['gates']
                g_summary = ', '.join(f"{gk}={'PASS' if (g.get(gk) or {}).get('ok') else 'FAIL'}"
                                      for gk in ('red_green', 'suites_and_schemas', 'replay', 'startup_smoke'))
                shown += f"\n\nGATES: {g_summary}"
                if p.get('rollback_command'):
                    shown += f"\nROLLBACK: {p['rollback_command']}"
        else:
            shown += ((f"REPLACE:\n{p['current_text']}\nWITH:\n{p['new_text']}" if (p.get('new_text') or '').strip() else f"DELETE:\n{p['current_text']}")
                      if p.get('current_text') else f"ADD AT THE END:\n{p.get('new_text', '')}")
        if p.get('fold'): shown += '\nREMOVES ENTRIES: ' + ', '.join(p['fold'])
        # Multi-skill or recurring post-verification warning (6.2): cause may sit below the skill layer
        explained_skills = {skill}
        for s_entry in (c.get('siblings') or []):
            sp = Path(s_entry.get('method_path', ''))
            if sp.name:
                explained_skills.add(sp.relative_to(skills).as_posix() if sp.is_relative_to(skills) else sp.name)
        for ek in (d.get('explains') or []):
            if ek == key:
                continue
            try:
                ed = read(root, chat, ek)
            except ValueError:
                continue
            obs_sk = ed.get('observed_skill') or (ed.get('proposal') or {}).get('method_path') or ''
            if obs_sk:
                op = Path(obs_sk)
                explained_skills.add(op.relative_to(skills).as_posix() if op.is_absolute() and op.is_relative_to(skills) else str(obs_sk))
        below_skill_warn = len(explained_skills) > 1 or bool(d.get('hurt', 0) and d.get('helped', 0))
        if below_skill_warn:
            shown += '\n\nWARNING: cause may sit below the skill layer.'
        critic_info = p.get('critic') or {}
        if critic_info.get('case_specific'):
            terms_txt = ', '.join(critic_info.get('specific_terms') or ())
            shown += f"\n\nSPECIFICITY CRITIC: flagged origin-specific terms ({terms_txt})."
        excluded_legacy = False
        if method.resolve() == (Path(root).resolve() / 'SKILL.md') and p.get('current_text') and method.is_file():
            if not _layers.in_lessons_section(method.read_text(encoding='utf-8', errors='replace'), p['current_text']):
                excluded_legacy = True
                shown += '\n\nEXCLUDED UNDER CURRENT LAYER REGISTRY: edits identity prose outside `## Lessons`.'
        has_cases = bool(lesson_cases.default_spec(root, chat, key, {}).get('development_cases'))
        case_obj = d.get('case') or {}
        case_state = case_obj.get('status')
        gb = d.get('go_blocked') or {}
        stale_heldout = 'Development and held-out cases must be nonempty' in str(gb.get('reason', '')) and (has_cases or case_state in ('draft', 'calibrated'))
        block_reason = '' if stale_heldout else str(gb.get('reason', ''))
        if not block_reason and not has_cases and case_state == 'rejected':
            verdict_note = (case_obj.get('calibration') or {}).get('verdict') or 'rejected'
            block_reason = f'Case calibration refused ({verdict_note}).'
        if case_obj.get('taken_out'):     # a mended case: what it no longer checks is his to see before he trusts its trial
            shown += '\n\nTAKEN OUT OF THE TRIAL CASE WHEN IT WAS MENDED: ' + '; '.join(
                f"{r['id']} ({' '.join(str(r.get('description', '')).split())[:160]})" for r in case_obj['taken_out'])
        if block_reason: shown += '\n\nNO TRIAL POSSIBLE: ' + block_reason
        from tabularium.learning import trials
        result = None
        if not p.get('code_spec') and trial.get('notified') and trial.get('outcomes'):
            result = trials.summary(trial, stands)
        # Why an edit he has already answered is on his list again, in one sentence, and what his next answer does.
        # Until 2026-11-30 a returned edit looked exactly as it had before his go, its trial result at the end of a
        # long text: "the very same proposal comes up again".
        # A wording that failed the trial his go started went back to its author (trials.revise): what he sees now is
        # the different wording, said to be one, with the first and its result beside it (2026-12-01).
        returned, badge, tried = '', '', bool(not p.get('code_spec') and trial.get('notified') and trial.get('outcomes'))
        passed = tried and trials.clean_pass(trial)
        second = bool(revision) and revision.get('proposal') != trials.proposal_id(p)
        if second:
            shown += '\n\nTHE WORDING YOU APPROVED, WHICH FAILED ITS TRIAL (' + revision.get('tally', '') + '):\n' + revision.get('new_text', '')
            returned = (f"The wording you approved failed its trial ({revision.get('tally', '')}) and was not applied. "
                        "This is a different wording from its author. ")
            returned += (f"Its own trial passed: {trials.tally(trial)}. Apply adopts it; Drop discards it." if passed else
                         f"It did not pass its trial either: {trials.tally(trial)}. Apply anyway adopts it; Drop discards it." if tried else
                         "It has not been tried yet: Apply runs its trial and adopts it on a pass; Drop discards it.")
            badge = 'failed trial, new wording'
        elif passed:
            returned, badge = f"Its trial passed: {trials.tally(trial)}. Apply adopts it; Drop discards it.", 'trial passed'
        elif tried:
            returned = f"Back from its trial, which it did not pass: {trials.tally(trial)}. "
            if revision.get('said'):
                returned += "Asked for a different wording, its author concluded: " + revision['said'] + " "
            returned += "Apply anyway adopts it as it is; Drop discards it."
            badge = 'trial not passed'
        elif block_reason:
            returned = ("Back without a trial: " + ' '.join(block_reason.split())[:1200] +
                        " Apply, no trial adopts it as written; Draft a case first has the agent write a new test; Drop discards it.")
            badge = 'no trial'
        if p.get('code_spec'):
            if p.get('release_ready'):
                returned = "All 4 pre-release gates passed in the isolated engineer worktree. Apply merges, commits, and queues the certified release; Drop discards the worktree."
                badge = '4/4 gates passed'
                tried, passed = True, True
            elif d.get('code_build_failed') and p.get('build_status') == 'release_failed':
                returned = ("You approved its release, and the release failed: " + d['code_build_failed'].get('reason', 'unknown') +
                            " The change was taken back out of the code and is not running. Apply builds it again; Drop discards it.")
                badge = 'release failed'
            elif d.get('code_build_failed'):
                returned = f"Isolated worktree build or gate check failed: {d['code_build_failed'].get('reason', 'unknown')}. Apply retries the worktree build; Drop discards it."
                badge = 'gate failed'
            else:
                badge = 'red check passed'
        if excluded_legacy:
            badge = 'excluded (outside ## Lessons)'
        out.append(dict(key=key, title=(d.get('title') or '')[:200], skill=skill, layer=layer_name, verdict_prefix=verdict_prefix,
                        code_spec=bool(p.get('code_spec')), release_ready=bool(p.get('release_ready')),
                        layer_warning=below_skill_warn, critic=p.get('critic'),
                        at=p.get('at') or d.get('_updated', 0), shown=shown,
                        blocked=bool(block_reason) and not p.get('code_spec'), fold=bool(p.get('fold')), returned=returned, tried=tried, passed=passed, badge=badge, trial=result))
    out.sort(key=lambda r: r['at'])
    return out


def awaiting_go(root, chat, limit=5):
    """The weekly message: the oldest `limit` proposed edits in full and how many more wait. Empty when none."""
    rows = proposals(root, chat)
    if not rows: return ''
    lines = [f"{len(rows)} skill edit(s) await your go. Say which keys to apply (a trial runs first unless you say no "
             "trial is needed) and which to drop."]
    for r in rows[:limit]:
        lines.append(f"\n{r['key']} ({r['skill']}): {r['title']}\n{r['shown']}" + (f"\n{r['returned']}" if r['returned'] else ''))
    if len(rows) > limit:
        lines.append(f"\n...and {len(rows) - limit} more, all on the dashboard.")
    return '\n'.join(lines)


def _bump_version(text):
    def bump(m):
        parts = m.group(2).split('.')
        parts[-1] = str(int(parts[-1]) + 1) if parts[-1].isdigit() else parts[-1]
        return m.group(1) + '.'.join(parts) + m.group(3)
    head, sep, body = text.partition('\n---')
    return re.sub(r'(version:\s*"?)([0-9][0-9.]*)("?)', bump, head, count=1) + sep + body


def render_change(text, key, p):
    if p.get('check_script') or p.get('helper_script'):
        return text.replace(p['current_text'], p['new_text'], 1) if p.get('current_text') else p['new_text']
    if str(p.get('method_path', '')).lower().endswith('.json'):
        edited = text.replace(p['current_text'], p['new_text'], 1)
        try:
            json.loads(edited)
        except ValueError as exc:
            raise ValueError(f'Edited JSON file does not parse as valid JSON: {exc}') from exc
        return edited
    edited = text.replace(p['current_text'], p['new_text'], 1) if p['current_text'] else add_entry(text, key, p['new_text'], p['at'])
    for folded in p.get('fold', []):
        edited, _ = remove_entry(edited, folded)
    return _bump_version(edited)


def approve(root, chat, key, source_id, quote, skip_trial=False, reason=''):
    """Step 3: the owner's go, in his own words (message id + exact quote, checked against the conversation record),
    applies exactly the proposed edit and bumps the skill's patch version. Status 'applied'. A finished trial
    (tabularium.learning.trials) comes first, so he judges independent checks and actual outputs rather than the argument for the edit; skip_trial
    only when he said no trial is needed, and the lesson records that it was skipped (2026-10-20)."""
    root = Path(root).resolve()
    recall = root / 'task_state/conversation_recall.sqlite3'
    row = _owner_message_row(recall, chat, source_id)
    if not quote.strip() or not row or quote not in row['text']:
        raise ValueError('Exact user approval quote not found.')

    def change(d):
        if d.get('status') != 'proposed' or not d.get('proposal'):
            raise ValueError(f'Nothing to approve: show {roster.owner()} the proposed edit first (action=propose).')
        from tabularium.learning.trials import evidence_matches
        matched = evidence_matches(d)
        if d.get('trial', {}).get('version') == 2 and not d['trial'].get('notified'):
            raise ValueError('Wait for the trial comparison before approving or skipping it.')
        if not matched and not skip_trial:
            raise ValueError(f'Run the trial first (lesson action=trial) so {roster.owner()} sees both outputs, or pass skip_trial '
                             'only if he said no trial is needed.')
        if skip_trial and not matched:
            d['trial_skipped'] = {'quote': quote, 'at': time.time(), 'reason': reason}
        p = d['proposal']
        check_script = bool(p.get('check_script') or p.get('helper_script'))
        method = _skill_file(root, p['method_path'], allow_new_check=check_script, anchor=p.get('current_text') or '')
        still_applies(method, p)
        text = method.read_text(encoding='utf-8') if method.is_file() else ''
        if p.get('fold') and _sha(method) != p['file_sha256']:
            raise ValueError('The skill changed since the fold was proposed; propose it again from the current text.')
        if not check_script and not p['current_text'] and len(ledger_entries(text)) >= LEDGER_CAP:
            raise ValueError(f'The ledger of {method.name} is at {LEDGER_CAP} entries; fold or retire before adding.')
        siblings = [s for s in (d.get('cause') or {}).get('siblings', []) if s.get('new_text') or s.get('delete')]
        for s in siblings:                                  # every sibling file still carries its passage, or nothing is written
            other = _skill_file(root, s['method_path'])
            if other.read_text(encoding='utf-8').count(s['current_text']) != 1:
                raise ValueError(f'{other.name} ({other.parent.name}) changed since the proposal; propose it again from the current text.')
        # A replacement sharpens an existing rule in place; an addition becomes one ledger entry (ACE, 2026-10-24) or a check script.
        method.parent.mkdir(parents=True, exist_ok=True)
        rendered = render_change(text, key, p)
        if check_script and not rendered.strip():
            method.unlink(missing_ok=True)
        else:
            method.write_text(rendered, encoding='utf-8')
        for s in siblings:                                  # the twin rules change in the same go (2026-11-14)
            other = _skill_file(root, s['method_path'])
            other.write_text(_bump_version(other.read_text(encoding='utf-8').replace(s['current_text'], s.get('new_text') or '', 1)), encoding='utf-8')
        d['status'] = 'applied'
        d['approval'] = {'source': f'message:{int(source_id)}', 'quote': quote, 'at': time.time()}
        d['applied'] = {'method_path': str(method), 'method_sha256': _sha(method) if method.is_file() else '', 'at': time.time(),
                        'entry': not p['current_text'] and not check_script,
                        'check_script': check_script, 'created_script': check_script and not p.get('current_text'),
                        'siblings': [{'method_path': s['method_path'], 'method_sha256': _sha(Path(s['method_path']))} for s in siblings]}
        d.setdefault('helped', 0); d.setdefault('hurt', 0)
        return {'key': key, 'status': 'applied', 'skill': str(method)}
    out = _update(root, chat, key, change)
    applied = read(root, chat, key)
    for folded in (applied.get('proposal') or {}).get('fold', []):
        _update(root, chat, folded, lambda d: d.update(status='folded', folded_into=key, folded_at=time.time()))
    from tabularium.learning import dockets
    dockets.close_for(root, chat, key, applied.get('explains') or [key])
    return out


VERDICTS = ('apply it, no trial needed', 'apply it', 'drop it', 'draft a case first')
# The owner's verdict typed by hand in Telegram. The dashboard's buttons do not come through here: they carry key
# and verdict as fields on the message (2026-11-19), so a note he adds, or a second click folded into the same
# bubble, cannot change what he decided.
GO = re.compile(r"^(?:Skill edit|Harness edit|Harness release) (lesson-\w+): (" + "|".join(VERDICTS) + r")\.?\s*$")


def settle_go(root, chat, key, verdict, source_id, quote, store):
    """The owner's verdict on a proposed edit, settled immediately. drop: retired. apply, no trial: applied. apply: runs a
    paired trial from Lesson #1 onward (approving a calibrated case or driving background case calibration first when a
    TaskStore is present), auto-applying on a clean pass. A wording that fails the trial goes back to its author for a
    different one (trials.revise) and returns to his list as that; a case that cannot be calibrated returns as it is."""
    rec_now = read(root, chat, key)
    prop_now = rec_now.get('proposal') or {}
    if prop_now.get('code_spec'):
        from tabularium.learning import code_changes
        if verdict == 'drop it':
            out = code_changes.discard_code_release(root, chat, key, source_id, quote)
            return f"Harness release {key} retired. {out['note']}".strip()
        if prop_now.get('release_ready'):
            if verdict in ('apply it', 'apply it, no trial needed'):
                rel = code_changes.apply_code_release(Path(root).resolve().parent, root, chat, key, source_id, quote)
                return (f"Harness release {key} merged as {str(rel.get('commit') or '')[:12]}; its release is queued and the "
                        "agents come back on it once its tests pass.")
        if verdict in ('apply it', 'apply it, no trial needed'):
            owner_said(root, chat, source_id, quote)
            build = code_changes.start_code_build(Path(root).resolve().parent, root, chat, key)
            return (f"Harness release {key} rebuild started in isolated engineer worktree task #{build['engineer_task_id']}. "
                    "Once all 4 gates pass, `Harness release` returns to your list for merge approval.")
    if verdict == 'drop it':
        out = retire(root, chat, key, source_id, quote)
        return f"Skill edit {key} retired. {out['note']}".strip()
    if verdict == 'apply it, no trial needed':
        out = approve(root, chat, key, source_id, quote, skip_trial=True, reason=f'{roster.owner()}: no trial needed')
        return f"Skill edit {key} applied to {Path(out['skill']).name}, no trial."
    if verdict == 'draft a case first':
        owner_said(root, chat, source_id, quote)

        def change(d):
            if d.get('status') != 'proposed': raise ValueError('Nothing to draft a case for: the edit is not pending.')
            d['case_requested'] = {'source': f'message:{int(source_id)}', 'quote': quote, 'at': time.time()}
            d.pop('go_blocked', None)
        _update(root, chat, key, change)
        return (f"Skill edit {key}: a case first. The agent fills and calibrates the lesson's case; the edit comes back "
                "to your list with the trial report. The skill is unchanged until then.")
    owner_said(root, chat, source_id, quote)
    from tabularium.learning import lesson_cases, trials
    current = read(root, chat, key)
    if current.get('status') != 'proposed':
        raise ValueError('The edit is no longer pending.')
    if trials.evidence_matches(current):
        out = approve(root, chat, key, source_id, quote)
        return f"Skill edit {key} applied to {Path(out['skill']).name} after its trial."
    lesson_cases.auto_populate(root, chat, key)
    current = read(root, chat, key)
    if store is not None and (current.get('case') or {}).get('status') == 'calibrated':
        lesson_cases.approve(root, chat, key, source_id, quote, 'case')
    case_obj = (read(root, chat, key).get('case') or {})
    if store is not None and not (current.get('proposal') or {}).get('fold') and case_obj.get('status') == 'draft':
        def mark_prep(d):
            if d.get('status') != 'proposed': raise ValueError('The edit is no longer pending.')
            d['case_requested'] = {'source': f'message:{int(source_id)}', 'quote': quote, 'at': time.time()}
            d['auto_apply'] = {'source_id': int(source_id), 'quote': quote, 'at': time.time()}
            d.pop('go_blocked', None)
        _update(root, chat, key, mark_prep)
        if case_obj.get('requirements'):
            calibration = lesson_cases.calibrate(root, chat, key, store)
            return f"Skill edit {key}: calibrating its trial case ({len(calibration['tasks'])} runs); the paired trial and adoption follow automatically."
        store.start(chat, f"[Skill trial prep {key}] Fill the benchmark case for {key} (lesson action=case) with objective requirements and oracle_basis, then start calibration (lesson action=calibrate). Every requirement must be decided by the rule alone: someone who follows the rule, knowing nothing else about the incident, meets it; someone who does not, probably misses it. Do not message {roster.owner()}.", "", extra={'notify_telegram': False, 'meta': True},
                    completion_items=[{"item": f"Benchmark case for {key} filled with objective requirements and oracle_basis",
                                       "check": "lesson action=case accepted the case", "critical": True},
                                      {"item": f"Calibration of {key}'s case started",
                                       "check": "lesson action=calibrate returned its calibration runs", "critical": True}])
        return f"Skill edit {key}: building and calibrating its trial case in the background; the paired trial runs automatically once calibrated."
    try:
        if store is None:
            raise ValueError('No background task store available to run the trial.')
        _update(root, chat, key, lambda d: (d.update(auto_apply={'source_id': int(source_id), 'quote': quote, 'at': time.time()}), d.pop('go_blocked', None)))
        out = trials.start(root, chat, key, {}, store)
        return (f"Skill edit {key}: trial queued, {len(out['tasks'])} runs. A clean pass applies it; if it fails, "
                "you are told and its author writes a different wording for your list.")
    except ValueError as exc:
        reason = str(exc)
        _update(root, chat, key, lambda d: d.pop('auto_apply', None))

    def change(d):
        if d.get('status') != 'proposed': raise ValueError('The edit is no longer pending.')
        d['go_blocked'] = {'reason': reason, 'source': f'message:{int(source_id)}', 'quote': quote, 'at': time.time()}
    _update(root, chat, key, change)
    return (f"Skill edit {key}: not applied. No trial possible: {reason} It stays on your list; say "
            "'apply it, no trial needed' or 'draft a case first'.")


def resolve_receipt(root, chat, task, receipt, method_sha):
    """True when a check is measured: the task's folder is in this agent's records, the receipt resolves there
    (task:<id> with a result, verification:<id> with a completion record, message:<id> from the owner) and the method
    version is a file hash. All three or none; none means a judgement."""
    if task is None and receipt is None and method_sha is None:
        return False
    if not (task and receipt and method_sha):
        raise ValueError('A measured check names task, receipt and method_sha together; leave all three out for a judgement.')
    root = Path(root).resolve()
    tasks = root / 'task_state' / 'background'
    if not (tasks / str(int(task))).is_dir():
        raise ValueError(f'No task {task} in the records.')
    m = RECEIPT.match(str(receipt))
    if not m:
        raise ValueError('receipt is task:<id> (a result), verification:<id> (a completion record) or message:<id> (the owner).')
    kind, ident = m.group(1), int(m.group(2))
    if kind == 'task' and not (tasks / str(ident) / 'result.txt').exists():
        raise ValueError(f'Task {ident} has no result in the records.')
    if kind == 'verification':
        with closing(sqlite_db.connect(tasks / 'jobs.sqlite3', readonly=True, timeout=5, row_factory=None)) as db:
            judged = db.execute('SELECT 1 FROM events WHERE task=? AND data IS NOT NULL LIMIT 1', (ident,)).fetchone()
        if not judged:
            raise ValueError(f'Task {ident} has no completion record.')
    if kind == 'message':
        recall = root / 'task_state/conversation_recall.sqlite3'
        with closing(sqlite_db.connect(recall, readonly=True, row_factory=None)) as db:
            row = db.execute("SELECT 1 FROM messages WHERE id=? AND chat=? AND speaker='user'", (ident, str(chat))).fetchone()
        if not row:
            raise ValueError(f'No owner message {ident} in the conversation record.')
    if not re.fullmatch(r'[0-9a-f]{64}', str(method_sha)):
        raise ValueError('method_sha is the hash of the method file the task ran under (64 hex characters).')
    return True


def record_check(root, chat, key, worked, evidence, task=None, receipt=None, method_sha=None):
    """Step 4: after a real task where the failure could have recurred. A measured check (resolve_receipt) counts for
    the entry (helped or hurt): an applied lesson's first success makes it 'verified'; a failure before any success
    sends it back to 'candidate'; a verified entry keeps being counted and the digest offers it for retirement once it
    hurts more than it helps (ACE, 2026-10-24). One task counts once per lesson. A check without task, receipt and
    method version is a judgement: kept and shown with the lesson, counting nothing (2026-11-10)."""
    if not (evidence or '').strip(): raise ValueError('A check needs evidence: the task and what happened.')
    measured = resolve_receipt(root, chat, task, receipt, method_sha)

    def change(d):
        if d.get('status') not in ('applied', 'verified'): raise ValueError('Only an applied or verified lesson can be checked.')
        entry = {'worked': bool(worked), 'evidence': evidence, 'at': time.time()}
        if not measured:
            entry['judgement'] = True
            d['checks'] = checks_of(d) + [entry]
            return {'key': key, 'status': d['status'], 'helped': d.get('helped', 0), 'hurt': d.get('hurt', 0), 'judgement': True}
        if any(c.get('task') == int(task) for c in checks_of(d) if not c.get('judgement')):
            raise ValueError(f'Task {task} is already counted for this lesson.')
        entry.update(task=int(task), receipt=receipt, method_sha256=method_sha)
        d['checks'] = checks_of(d) + [entry]
        d['helped'] = d.get('helped', 0) + (1 if worked else 0)
        d['hurt'] = d.get('hurt', 0) + (0 if worked else 1)
        if worked:
            d['status'] = 'verified'
        elif d['status'] == 'applied':
            applied = d.get('applied') or {}
            if applied.get('created_script') and applied.get('method_path'):
                Path(applied['method_path']).unlink(missing_ok=True)
            elif applied.get('method_path') and Path(applied['method_path']).is_file():
                method = _skill_file(Path(root).resolve(), applied['method_path'])
                text, removed = remove_entry(method.read_text(encoding='utf-8'), key)
                if removed:
                    method.write_text(_bump_version(text), encoding='utf-8')
            d['status'] = 'candidate'
            d.pop('proposal', None)
            d.pop('applied', None)
        return {'key': key, 'status': d['status'], 'helped': d['helped'], 'hurt': d['hurt']}
    return _update(root, chat, key, change)


def retire(root, chat, key, source_id, quote):
    """Remove a ledger entry on the owner's words (message id + exact quote, as for approve), or drop a proposed edit he
    has said no to (2026-11-02: the dashboard's "Drop"). A lesson that sharpened a rule in place has no entry to
    remove: it is marked retired and the digest says the rule needs a new proposal."""
    root = Path(root).resolve()
    recall = root / 'task_state/conversation_recall.sqlite3'
    row = _owner_message_row(recall, chat, source_id)
    if not quote.strip() or not row or quote not in row['text']:
        raise ValueError('Exact user retirement quote not found.')

    def change(d):
        if d.get('status') not in ('proposed', 'applied', 'verified'):
            raise ValueError('Only a proposed, applied or verified lesson can be retired.')
        dropped = d.get('status') == 'proposed'
        removed = False
        applied = d.get('applied') or {}
        if applied.get('created_script') and applied.get('method_path'):
            target = Path(applied['method_path'])
            removed = target.exists()
            target.unlink(missing_ok=True)
        elif applied.get('method_path') and Path(applied['method_path']).is_file():
            method = _skill_file(root, applied['method_path'])
            text, removed = remove_entry(method.read_text(encoding='utf-8'), key)
            if removed:
                method.write_text(_bump_version(text), encoding='utf-8')
        d['status'] = 'retired'
        d['retired'] = {'source': f'message:{int(source_id)}', 'quote': quote, 'at': time.time(), 'entry_removed': removed}
        return {'key': key, 'status': 'retired', 'entry_removed': removed,
                'note': ('Dropped before it was applied; the skill is unchanged.' if dropped else '' if removed else
                         'This lesson changed a rule in place; the rule stays until a new proposal replaces it.')}
    return _update(root, chat, key, change)


def _lessons(root, chat, statuses):
    path = Path(root) / 'task_state/projects.sqlite3'
    if not path.exists(): return []
    with closing(sqlite_db.connect(path, readonly=True, row_factory=None)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone(): return []
        rows = db.execute("SELECT key,data,updated FROM records WHERE chat=? AND kind='lesson' ORDER BY updated DESC", (chat,)).fetchall()
    out = []
    for key, raw, updated in rows:
        d = json.loads(raw); d['_updated'] = updated
        if d.get('status') in statuses: out.append((key, d))
    return out


TAGS = {'applied': 'APPLIED to the skill: on this task, check whether the failure recurred, then record it (lesson action=checked)',
        'proposed': 'edit proposed, awaiting {owner}\'s go',
        'candidate': 'candidate, unapproved: use judgment'}


def hints(root, chat, task_type='', limit=6, query=''):
    """Open lessons for the next task, ranked by relevance and balanced across applied vs proposed/candidate slots."""
    from tabularium.core import policy as _policy
    if not _policy.current().lesson_hints:
        return ''
    rows = _lessons(root, chat, OPEN)
    if not rows or limit <= 0:
        return ''
    explicit_type = task_type if task_type and task_type != 'other' else ''
    inferred_type = explicit_type or (task_type_for(query) if query else '')
    if explicit_type:
        filtered = [r for r in rows if not r[1].get('task_types') or explicit_type in r[1].get('task_types', [])
                    or 'other' in r[1].get('task_types', [])]
    else:
        filtered = list(rows)
    if not filtered and query:
        filtered = list(rows)
    if not filtered:
        return ''
    bm25_scores = {}
    search_text = f"{inferred_type if inferred_type != 'other' else ''} {query}".strip()
    if search_text:
        from tabularium.memory.fts_index import rank_documents
        docs = [
            (k, f"{d.get('title', '')} {d.get('candidate_change', '')} {((d.get('proposal') or {}).get('method_path') or '')} {((d.get('cause') or {}).get('claim') or '')}")
            for k, d in filtered
        ]
        bm25_scores = dict(rank_documents(docs, search_text, limit=max(limit * 4, 24)))
    if query and not bm25_scores and not any(r[1].get('case_requested') for r in filtered):
        # Foreground chat with no lexical/semantic overlap to any open lesson stays clean rather than injecting noise.
        return ''
    order = {'applied': 0, 'proposed': 1, 'candidate': 2}

    def sort_key(r):
        k, d = r
        case_req = 0 if (d['status'] == 'proposed' and d.get('case_requested')) else 1
        rel = -bm25_scores.get(k, 0.0)
        exact_type = 0 if (inferred_type and inferred_type in d.get('task_types', [])) else 1
        return (case_req, rel, exact_type, order[d['status']], -d.get('_updated', 0))

    applied_rows = sorted([r for r in filtered if r[1]['status'] == 'applied'], key=sort_key)
    open_rows = sorted([r for r in filtered if r[1]['status'] in ('proposed', 'candidate')], key=sort_key)

    if len(filtered) <= limit:
        chosen = sorted(filtered, key=lambda r: (0 if (r[1]['status'] == 'proposed' and r[1].get('case_requested')) else 1,
                                                 order[r[1]['status']], sort_key(r)))
    else:
        max_applied = max(1, limit // 2) if open_rows else limit
        picked_applied = applied_rows[:max_applied]
        rem = limit - len(picked_applied)
        picked_open = open_rows[:rem]
        if len(picked_applied) + len(picked_open) < limit:
            extra = applied_rows[len(picked_applied):len(picked_applied) + (limit - len(picked_applied) - len(picked_open))]
            picked_applied.extend(extra)
        # Case-requested proposals always surface ahead of applied when due
        case_due = [r for r in picked_open if r[1]['status'] == 'proposed' and r[1].get('case_requested')]
        rest_open = [r for r in picked_open if r not in case_due]
        chosen = case_due + picked_applied + rest_open

    def tag(d):
        if d['status'] == 'proposed' and d.get('case_requested'):
            return f"{roster.owner()} wants a case before the trial: fill the lesson's case (lesson action=case), calibrate it, then run the trial"
        return roster.fill(TAGS[d['status']])
    return '\n'.join(f"- [{key}] ({tag(d)}) {d.get('candidate_change') or d.get('title')}" for key, d in chosen[:limit])


def _grams(text):
    t = ' '.join(str(text).lower().split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) > 1 else set()


def similar(root, chat, content, threshold=0.3):
    """Key of an open lesson this content restates (character-bigram Jaccard: a paraphrase scores ~0.75, the same docket
    ~0.33, unrelated lessons ~0.15-0.2), else ''. Information for the agent and for the owner; it authorizes nothing."""
    g = _grams(content)
    if not g: return ''
    best = ('', 0.0)
    for key, d in _lessons(root, chat, OPEN):
        h = _grams(d.get('candidate_change') or d.get('title') or '')
        if not h: continue
        score = len(g & h) / len(g | h)
        if score >= threshold and score > best[1]: best = (key, score)
    return best[0]


TOOL = {"name":"lesson","description":"Turn an observed failure into a change of method, {owner}'s way: name the cause, show him the edit, apply it on his go, then measure whether it worked. A failure is an observation (recorded by remember kind=lesson, or by a task checkpoint); a lesson is a claim about the decision in a method that allowed it. The act is never an append to a list of rules: before proposing, read every skill the cause could touch and ask what should change anywhere; the edit is a deletion, a replacement or a rephrase of what let the failure happen, in one skill or several in the same go, and only where the method is truly silent an addition. propose: (re)draft the edit of a recorded lesson: method_path the skill file; cause {claim: the decision in the method that allowed the failure, not the failure restated, in one or two sentences; anchor: the passage quoted exactly from the method, which current_text must then contain, because the edit rewrites that rule and never lengthens it (new_text is at most as long as current_text); deletes: the words of the anchor that carried that decision, quoted from it, which must be gone from new_text (a rule kept with a new one beside it is a patch and is refused); alternatives: two different designs for this method considered before the edit, one line each, the edit being the one chosen; siblings: the runtime searches your other skills for passages carrying the same rule and refuses the proposal until each is listed here with current_text quoted exactly and new_text (changed in the same go, no longer) or keep (why it stays); or silent_at: where the method says nothing, the only case in which current_text may be empty to add one entry to the skill's '## Lessons' ledger (never past five entries)}; explains: keys of the other open observations this cause accounts for (one instance is enough only when it comes from a task record or {owner}'s message); new_text in the skill's own voice, or empty with current_text quoted to delete that passage outright; siblings may likewise carry delete: true. The runtime checks the anchor and the observations, shows every proposal to {owner} on the dashboard and in a weekly message, and settles his verdict ('Skill edit <key>: apply it' / 'apply it, no trial needed' / 'drop it' / 'draft a case first') before any turn; you see the outcome in the conversation and do nothing for it. fold: ledger entries with measured checks (keys) absorbed into the prose: current_text the prose to rewrite, new_text the prose that now carries them; on his go the runtime rewrites and removes the entries in one write. trial: compare frozen skills on reviewed benchmark cases using disjoint development_cases and heldout_cases IDs, repetitions and max_steps; exposed cases cannot be reused as held-out evidence; small samples are screening, never proof. approve: only after {owner} says yes in his own words (message id and exact quote), normally after the trial; skip_trial=true only if he said no trial is needed; the runtime applies exactly the proposed edit and bumps the skill's version; you never edit the file yourself for a lesson. checked: after the next real task where the failure could have recurred: worked, evidence, and for a measured check the task id, a receipt (task:<id>, verification:<id> or message:<id>) and method_sha (the hash of the method file the task ran under); without those three the check is a judgement, kept but counting nothing; a measured recurrence reopens the lesson. group / ungroup: membership of a docket (docket key, members: observation keys; group also takes method_path and cause): the runtime proposes membership from similarity and opens a method review at three observations in sixty days; only you confirm it, and ungroup reverses it without loss. retire: drop a proposed edit, or remove an applied ledger entry, on {owner}'s quoted words. case: fill in the lesson's drafted benchmark case (oracle_basis, requirements with id, description and a check of kind json/text/csv/xlsx/judgment, and fixtures: input files, a scripted delegate result, a scripted verification result or scripted search results, so a method about delegating, verifying or reading inputs can be exercised) so code can grade it. A case measures one thing, whether the rule changes what you do: a requirement belongs in it only if someone who follows the rule, knowing nothing else about the incident, must meet it and someone who does not would probably miss it. Leave out the quality or content of the deliverable, details of the incident and knowledge the rule does not state; if what {owner} corrected cannot be written as such a requirement, the rule is worded too weakly and the edit needs rewording, not the case; calibrate: isolated runs per arm, after which the runtime refuses a case that mostly fails even with the rule stated or mostly passes without it, and hands it back to you once with what each requirement showed; approve_case: {owner}'s quoted yes adds a calibrated case to the benchmark; recombine: draft a reserved (held-out) case from this and one or two other approved cases of the same skill.",
  "input_schema":{"type":"object","properties":{"action":{"type":"string","enum":["propose","propose_code","gate_code","fold","group","ungroup","trial","approve","checked","retire","case","calibrate","approve_case","recombine"]},"slot":{"type":"string","enum":["case","reserved"]},"request":{"type":"string","description":"case: the task as {owner} would ask it (defaults to the lesson's task request)"},"oracle_basis":{"type":"string","description":"case: how the expected answer was established, independent of the agent"},"requirements":{"type":"array","items":{"type":"object"},"description":"case: benchmark requirements, each with id, description and a check; each one decided by the rule alone (see case above), two to four in all"},"fixtures":{"type":"object","description":"case: what the trial run needs, provided without side effects: files [{path, content}] placed in the run's inputs folder; delegate {result} returned by a scripted delegate; verify {exit_code, output} returned by execute_command; search [{title, url, snippet}] returned by web_search"},"with_keys":{"type":"array","items":{"type":"string"},"description":"recombine: one or two other lesson keys of the same skill"},"key":{"type":"string"},"cause":{"type":"object","properties":{"claim":{"type":"string"},"anchor":{"type":"string"},"silent_at":{"type":"string"},"deletes":{"type":"string"},"alternatives":{"type":"array","items":{"type":"string"}},"siblings":{"type":"array","items":{"type":"object","properties":{"method_path":{"type":"string"},"current_text":{"type":"string"},"new_text":{"type":"string"},"keep":{"type":"string"},"delete":{"type":"boolean"}}}}},"description":"propose: the decision in the method that allowed the failure, anchored in the method (anchor quoted exactly) or silent_at; group: the same object, its claim kept on the docket"},"explains":{"type":"array","items":{"type":"string"},"description":"propose: keys of the other open observations this cause accounts for"},"keys":{"type":"array","items":{"type":"string"},"description":"fold: the ledger entries to absorb"},"docket":{"type":"string","description":"group, ungroup: the docket key (group: empty starts a new docket)"},"members":{"type":"array","items":{"type":"string"},"description":"group, ungroup: observation keys"},"note":{"type":"string","description":"ungroup: why"},"development_cases":{"type":"array","items":{"type":"string"}},"heldout_cases":{"type":"array","items":{"type":"string"}},"repetitions":{"type":"integer","minimum":1,"maximum":5,"description":"trial: runs per wording on each case; 5 when left out"},"max_steps":{"type":"integer","minimum":1,"maximum":60},"skip_trial":{"type":"boolean","description":"approve: only when {owner} said no trial is needed"},"method_path":{"type":"string","description":"propose/fold: skill file, SKILL.md, or delegation contract JSON; propose_code: src/tabularium/*.py"},"current_text":{"type":"string"},"new_text":{"type":"string"},"spec_markdown":{"type":"string","description":"propose_code: change spec markdown (must declare persisted formats touched: none or additive note)"},"test_code":{"type":"string","description":"propose_code: Python unittest module that fails on current LKG snapshot and passes once fixed"},"extra_allowed_paths":{"type":"array","items":{"type":"string"},"description":"propose_code: optional additional src/tabularium/*.py paths needed for the fix"},"engineer_task_id":{"type":"integer","description":"gate_code: engineer worktree task id to run the 4 release gates against"},"source_message_id":{"type":"integer"},"quote":{"type":"string"},"worked":{"type":"boolean"},"evidence":{"type":"string"},"task":{"type":"integer","description":"checked: the task where the failure could have recurred"},"receipt":{"type":"string","description":"checked: task:<id>, verification:<id> or message:<id>"},"method_sha":{"type":"string","description":"checked: the hash of the method file the task ran under"}},"required":["action"]}}


def execute(agent, chat, inputs):
    """The lesson tool for any agent whose role learns (the coordinator since 2026-10-10; the librarian and the engineer since 2026-10-20, when
    the owner's corrections started producing diagnosed lessons for them too)."""
    import json
    try:
        action = inputs.get("action")
        if action == "propose":
            from tabularium.learning import layers as _layers
            home_dir = agent.AGENT_DIR.parent.resolve()
            resolved_layer = _layers.target(agent.AGENT_DIR, inputs["method_path"], anchor=inputs.get("current_text", "") or "", repo_root=home_dir)
            cause_obj = inputs.get("cause")
            claim_txt = cause_obj.get("claim", "") if isinstance(cause_obj, dict) else str(cause_obj or "")
            if resolved_layer.name == "identity_ledger":
                misroute = _layers.check_identity_ledger_misroute(agent.AGENT_DIR, inputs.get("new_text", ""), claim_txt, repo_root=home_dir)
                if misroute:
                    raise ValueError(misroute)
            else:
                date_leak = _layers.check_rule_incident_leak(inputs.get("new_text", ""))
                if date_leak:
                    raise ValueError(date_leak)
            return json.dumps(propose_change(agent.AGENT_DIR, chat, inputs["key"], inputs["method_path"],
                                             inputs.get("current_text", ""), inputs["new_text"],
                                             inputs.get("cause"), inputs.get("explains")), ensure_ascii=False)
        if action == "propose_code":
            from tabularium.learning import code_changes, layers
            cause_obj = inputs.get("cause")
            anchor_txt = (cause_obj.get("anchor") if isinstance(cause_obj, dict) else "") or inputs.get("current_text") or ""
            claim_txt = (cause_obj.get("claim") if isinstance(cause_obj, dict) else str(cause_obj or ""))
            try:
                return json.dumps(code_changes.propose_code_spec(
                    agent.AGENT_DIR.parent,
                    agent.AGENT_DIR,
                    chat,
                    inputs["key"],
                    target_path=inputs["method_path"],
                    anchor=anchor_txt,
                    spec_markdown=inputs["spec_markdown"],
                    test_code=inputs["test_code"],
                    extra_allowed_paths=inputs.get("extra_allowed_paths"),
                    cause_claim=claim_txt,
                    explains=inputs.get("explains"),
                ), ensure_ascii=False)
            except layers.ProtectedTargetError as exc:
                return json.dumps({"key": inputs["key"], "status": "protected_report", "note": str(exc)}, ensure_ascii=False)
        if action == "gate_code":
            from tabularium.learning import code_changes
            return json.dumps(code_changes.gate_and_prepare_release(
                agent.AGENT_DIR.parent,
                agent.AGENT_DIR,
                chat,
                inputs["key"],
                engineer_task_id=inputs.get("engineer_task_id"),
            ), ensure_ascii=False)
        if action in ("group", "ungroup"):
            from tabularium.learning import dockets
            if action == "group":
                return json.dumps(dockets.group(agent.AGENT_DIR, chat, inputs.get("docket", ""), inputs.get("members") or [],
                                               inputs.get("method_path", ""), (inputs.get("cause") or {}).get("claim", "") if isinstance(inputs.get("cause"), dict) else inputs.get("cause", "")), ensure_ascii=False)
            return json.dumps(dockets.ungroup(agent.AGENT_DIR, chat, inputs["docket"], inputs.get("members") or [], inputs.get("note", "")), ensure_ascii=False)
        if action == "fold":
            return json.dumps(propose_fold(agent.AGENT_DIR, chat, inputs["method_path"], inputs.get("current_text", ""),
                                           inputs["new_text"], inputs.get("keys") or []), ensure_ascii=False)
        if action == "trial":
            from tabularium.learning import trials
            return json.dumps(trials.start(agent.AGENT_DIR, chat, inputs["key"], inputs, agent._background),
                              ensure_ascii=False)
        if action == "approve":
            return json.dumps(approve(agent.AGENT_DIR, chat, inputs["key"], inputs["source_message_id"],
                                      inputs["quote"], skip_trial=bool(inputs.get("skip_trial"))), ensure_ascii=False)
        if action == "checked":
            out = record_check(agent.AGENT_DIR, chat, inputs["key"], inputs["worked"], inputs["evidence"],
                               inputs.get("task"), inputs.get("receipt"), inputs.get("method_sha"))
            if not inputs["worked"] and not out.get("judgement"):   # a measured recurrence is a failure the diagnosis should read (2026-10-24)
                from tabularium.learning import corrections
                corrections.start_failure(agent, chat, f"Lesson {inputs['key']} recurred", inputs["evidence"])
            return json.dumps(out, ensure_ascii=False)
        if action == "retire":
            return json.dumps(retire(agent.AGENT_DIR, chat, inputs["key"], inputs["source_message_id"], inputs["quote"]),
                              ensure_ascii=False)
        from tabularium.learning import lesson_cases
        if action == "case":
            return json.dumps(lesson_cases.fill(agent.AGENT_DIR, chat, inputs["key"], inputs.get("slot", "case"),
                                                inputs.get("request"), inputs.get("oracle_basis"), inputs.get("requirements"),
                                                inputs.get("fixtures")), ensure_ascii=False)
        if action == "calibrate":
            return json.dumps(lesson_cases.calibrate(agent.AGENT_DIR, chat, inputs["key"], agent._background,
                                                     inputs.get("slot", "case"), inputs.get("max_steps", 12)), ensure_ascii=False)
        if action == "approve_case":
            return json.dumps(lesson_cases.approve(agent.AGENT_DIR, chat, inputs["key"], inputs["source_message_id"], inputs["quote"],
                                                   inputs.get("slot", "case")), ensure_ascii=False)
        if action == "recombine":
            return json.dumps(lesson_cases.recombine(agent.AGENT_DIR, chat, inputs["key"], inputs.get("with_keys") or []), ensure_ascii=False)
        return "Use action propose, propose_code, gate_code, fold, group, ungroup, trial, approve, checked, retire, case, calibrate, approve_case or recombine."
    except (ValueError, KeyError, TypeError) as exc:
        return f"Not recorded: {exc}"


EXPIRE_DAYS = 30


def expire(root, chat, days=EXPIRE_DAYS, now=None):
    """Candidates untouched for `days` become 'expired': out of hints and out of the backlog, still in history.
    A repeat of an expired lesson creates a fresh candidate, which is the signal that it mattered (2026-10-20).
    An observation that belongs to a docket is evidence and never expires (2026-11-10)."""
    from tabularium.learning import dockets
    now = now or time.time()
    gone = []
    held = dockets.grouped(root, chat)
    for key, d in _lessons(root, chat, ('candidate',)):
        if key not in held and now - d.get('_updated', now) > days * 86400:
            def change(x):
                if x.get('status') == 'candidate':
                    x['status'] = 'expired'; x['expired_at'] = now
            _update(root, chat, key, change)
            gone.append(key)
    return gone


def digest(root, chat, limit=5):
    """The few open lessons worth the owner's eye: proposals awaiting him, then candidates grouped by docket with their
    repeat counts, most repeated first. Text for a weekly message."""
    rows = _lessons(root, chat, OPEN + ('verified',))
    proposed = [(k, d) for k, d in rows if d.get('status') == 'proposed']
    applied = [(k, d) for k, d in rows if d.get('status') == 'applied']
    cands = [(k, d) for k, d in rows if d.get('status') == 'candidate']
    entries = sorted((k, d) for k, d in rows if d.get('status') in ('applied', 'verified') and (d.get('applied') or {}).get('entry'))
    from tabularium.learning import dockets as th   # stored dockets (2026-11-10): membership the agent confirmed, plus proposals
    th.propose_groups(root, chat)
    stored = [(k, d) for k, d in th.dockets(root, chat) if d.get('status') != 'closed']
    held = {m for _, d in stored for m in th.members_of(d)}
    groups = [(k, d.get('title') or '', th.members_of(d), d.get('status')) for k, d in stored]
    groups += [(k, d.get('candidate_change') or d.get('title') or '', [k], '') for k, d in cands if k not in held]
    groups.sort(key=lambda g: (-len(g[2]), g[0]))
    lines = [f"Lessons: {len(proposed)} proposed, {len(applied)} applied (awaiting a check), {len(cands)} candidates in {len(groups)} dockets."]
    for key, d in proposed:
        lines.append(f"- PROPOSED {key}: {(d.get('title') or '')[:120]}  (awaiting your go; a trial runs first)")
    for key, title, members, status in groups[:limit]:
        label = {'review': '  (method review open)', 'open': '  (membership confirmed)', 'proposed': '  (membership proposed, unconfirmed)'}.get(status, '')
        lines.append(f"- x{len(members)} {key}: {title[:140]}{label}")
    if len(groups) > limit:
        lines.append(f"- and {len(groups) - limit} more dockets; ungrouped observations expire after {EXPIRE_DAYS} days unless repeated.")
    from tabularium.learning import lesson_cases   # cases awaiting his yes, and drafts the agent still owes
    lines.extend(lesson_cases.digest_lines(rows))
    from tabularium.learning import regression
    gap = regression.route_gap(root)
    if gap:
        lines.append(gap)
    # Curation of the ledger (ACE): retire what hurts, merge what repeats. Proposals only; the owner decides.
    from tabularium.learning import pruning as _pruning
    for cand in _pruning.retirement_candidates(root, chat):
        lines.append(f"- RETIRE? {cand['key']}: {cand['evidence']}: {cand['title'][:120]}")
    seen = set()
    for i, (k1, d1) in enumerate(entries):
        for k2, d2 in entries[i + 1:]:
            same_skill = (d1.get('applied') or {}).get('method_path') == (d2.get('applied') or {}).get('method_path')
            g, h = _grams(d1.get('title') or ''), _grams(d2.get('title') or '')
            if same_skill and g and h and len(g & h) / len(g | h) >= 0.5 and (k1, k2) not in seen:
                seen.add((k1, k2))
                lines.append(f"- MERGE? {k1} and {k2} say nearly the same thing in {Path((d1.get('applied') or {}).get('method_path', '')).parent.name}")
    return '\n'.join(lines)


def auto_check_settled(root, now=None, grace_seconds=86400):
    """Automatically record measured `verification:<task_id>` receipts for `applied` lessons when a real task
    runs under the edited skill file, passes completion verification, and draws zero owner corrections within
    `grace_seconds` (default 24h). Unblocks `applied -> verified` graduation and ledger folding without manual bookkeeping."""
    root = Path(root).resolve()
    now = now or time.time()
    jobs_db = root / 'task_state' / 'background' / 'jobs.sqlite3'
    proj_db = root / 'task_state' / 'projects.sqlite3'
    if not jobs_db.exists() or not proj_db.exists():
        return []
    with closing(sqlite_db.connect(proj_db, readonly=True, row_factory=None)) as pdb:
        if not pdb.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone():
            return []
        chats = [r[0] for r in pdb.execute("SELECT DISTINCT chat FROM records WHERE kind='lesson'").fetchall()]
    if not chats:
        return []

    inbox_db = root / 'task_state' / 'inbox.sqlite3'
    correction_times = []
    if inbox_db.exists():
        try:
            with closing(sqlite_db.connect(inbox_db, readonly=True, row_factory=None)) as idb:
                correction_times = [float(r[0]) for r in idb.execute("SELECT created FROM usage_events WHERE kind='correction'").fetchall()]
        except sqlite3.Error:
            correction_times = []

    graduated = []
    for chat in chats:
        applied_lessons = _lessons(root, chat, ('applied',))
        if not applied_lessons:
            continue
        with closing(sqlite_db.connect(jobs_db, readonly=True)) as jdb:
            tasks = jdb.execute(
                "SELECT id, request, updated FROM tasks WHERE chat=? AND status='finished' AND updated<=? AND request NOT LIKE '[%' ORDER BY id DESC LIMIT 40",
                (int(chat), now - grace_seconds),
            ).fetchall()
            passed_tasks = []
            for t in tasks:
                ev = jdb.execute("SELECT data FROM events WHERE task=? ORDER BY id DESC LIMIT 1", (int(t['id']),)).fetchone()
                if not ev or not ev[0]:
                    continue
                try:
                    verdict = json.loads(ev[0])
                except ValueError:
                    continue
                if not verdict.get('passed'):
                    continue
                t_end = float(t['updated'])
                # Only treat immediate post-delivery corrections (within 15 min) as invalidating this task's delivery,
                # rather than freezing all skill graduation across unrelated chat turns for 24 hours.
                if any(t_end <= ct <= t_end + min(grace_seconds, 900.0) for ct in correction_times):
                    continue
                passed_tasks.append((int(t['id']), t_end))

        if not passed_tasks:
            continue

        for key, d in applied_lessons:
            app = d.get('applied') or {}
            mpath = resolve_skill_path(root, app['method_path']) if app.get('method_path') else Path('')
            applied_at = float(app.get('at') or 0)
            if not mpath.is_file():
                continue
            current_sha = _sha(mpath)
            mtext = mpath.read_text(encoding='utf-8', errors='replace')
            prop_new = ((d.get('proposal') or {}).get('new_text') or '').strip()
            still_present = (
                (f"- [{key}]" in mtext) if app.get('entry')
                else (current_sha == app.get('method_sha256') or (bool(prop_new) and prop_new in mtext))
            )
            if not still_present:
                continue
            already_tasks = {c.get('task') for c in checks_of(d) if not c.get('judgement')}
            is_root_skill = (mpath.resolve() == (root / 'SKILL.md').resolve())
            skill_folder_name = mpath.parent.name.lower()

            for tid, t_end in passed_tasks:
                if t_end <= applied_at or tid in already_tasks:
                    continue
                touched = is_root_skill
                if not touched:
                    act_dir = root / 'task_state' / 'background' / str(tid) / 'task_state' / 'actions'
                    if act_dir.is_dir():
                        for ap in act_dir.glob('*.json'):
                            try:
                                raw = ap.read_text(encoding='utf-8', errors='replace').lower()
                            except OSError:
                                continue
                            if skill_folder_name in raw or mpath.name.lower() in raw or (skill_folder_name == 'work-delegation' and '"tool": "delegate"' in raw):
                                touched = True
                                break
                if touched:
                    try:
                        out = record_check(
                            root,
                            chat,
                            key,
                            True,
                            f"Auto-verified on finished task #{tid} (passed completion checks, 0 owner corrections within {int(grace_seconds // 3600)}h).",
                            task=tid,
                            receipt=f"verification:{tid}",
                            method_sha=current_sha,
                        )
                        graduated.append((key, tid, out.get('status')))
                        break
                    except ValueError:
                        continue
    return graduated


def task_type_for(request):
    text = str(request or '').casefold()
    if any(w in text for w in ('basket', '篮子', 'workbook')):
        return 'basket_verification' if any(w in text for w in ('verify', 'verification', 'critique')) else 'basket_build'
    if any(w in text for w in ('signal', 'backtest', 'ic ', 'pnl', 'ohlcv', '因子', '回测', '单边', '爆发', '动量')):
        return 'quant_research'
    if any(w in text for w in ('implement', 'debug', 'code', 'fix', 'refactor', 'worktree', 'pytest', 'unittest')):
        return 'engineering'
    if any(w in text for w in ('ppt', 'slide', 'powerpoint', '述职', '幻灯片')):
        return 'presentation'
    if any(w in text for w in ('delegate', 'brief', *(agent.name for agent in roster.current().agents if agent.request_table))):
        return 'delegation'
    if any(w in text for w in ('research', 'sources', 'evidence', 'literature', '研究', '文献', '调研')):
        return 'research'
    return 'other'
