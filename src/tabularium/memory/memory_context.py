"""Current memory is a projection: durable Markdown facts plus transactional working state.

The original Markdown is retained. Its thread/activity sections seed the existing project
database once, then remain historical snapshots rather than a second writable state store.
"""
from contextlib import closing, contextmanager
from datetime import datetime
import json
from pathlib import Path
from tabularium.core import roster
import re
from tabularium.memory.memory_store import current_facts
import sqlite3

MARKER = '<!-- MEMORY-DETAIL-BELOW'
SECTIONS = re.compile(r'(?ms)^## ([^\n]+)\n(.*?)(?=^## |\Z)')
THREAD = re.compile(r'^- (?:\[(?P<flags>[^]]*)\] )?\[(?P<name>[^]]+)\] (?P<state>.*) \((?P<date>\d{4}-\d{2}-\d{2})\)$')
STATE_TITLES = ('Open Threads', 'Parked Threads', 'Recent Activity', 'Activity Archive')
POLICY_TITLES = ('Standing Instructions', 'Model Routing Policy', 'Restart procedure', 'Audited local delegation', 'Work delegation skill', 'Delegate Budgeting Rebuild')
AFFAIR = re.compile(r'^- \*\*(?P<name>[^*]+)\*\* \[keywords: (?P<keywords>[^\]]+)\]')


def affairs(root):
    """The standing matters of the owner's life, from the core memory section "<owner's name>'s Affairs": (name, keywords) per
    entry. A message that names one of the keywords arrives with that matter's newest archived turns, so a matter
    does not vanish when the conversation window rolls past it (2026-11-01: a month of flat-purchase talk was in the
    archive, the newest turn 32 minutes before the window began, and the coordinator asked the owner who the buyer was)."""
    p = memory_path(Path(root))
    text = p.read_text(encoding='utf-8-sig') if p.exists() else ''
    found = []
    for section in SECTIONS.finditer(text):
        title, body = section.groups()
        if not title.startswith(roster.owner() + "'s Affairs"):
            continue
        for line in body.splitlines():
            m = AFFAIR.match(line.strip())
            if m:
                found.append((m.group('name').strip(),
                              [k.strip().lower() for k in m.group('keywords').split(',') if k.strip()]))
    return found

class WorkingMemory:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'task_state' / 'projects.sqlite3'

    @contextmanager
    def transaction(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from tabularium.records import sqlite_db
        db = sqlite_db.connect(self.path, timeout=30, row_factory=None)
        try:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS memory_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS memory_events(id INTEGER PRIMARY KEY, created TEXT, kind TEXT, value TEXT)')
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("SELECT value FROM memory_state WHERE key='working'").fetchone()
                value = json.loads(row[0]) if row else self.seed()
                yield db, value
                encoded=json.dumps(value, ensure_ascii=False)
                if not row or encoded != row[0]:
                    db.execute("INSERT OR REPLACE INTO memory_state VALUES('working',?)", (encoded,))
        finally:
            db.close()

    def seed(self):
        p = self.root / 'memory.md'
        text = p.read_text(encoding='utf-8-sig') if p.exists() else ''
        result = dict(threads=[], blocked=[], parked=[], activity=[], archive=[])
        for section in SECTIONS.finditer(text):
            title, body = section.groups()
            if title.startswith('Open Threads'):
                for line in body.splitlines():
                    if line.startswith('- NOT TRACKING '):
                        result['blocked'] = [n.strip().lower() for n in line.split(':',1)[1].split(',') if n.strip()]
                    m = THREAD.match(line.strip())
                    if m:
                        item=m.groupdict(); item['pinned']='P' in (item.pop('flags') or '')
                        result['threads'].append(item)
            for prefix,key in [('Parked Threads','parked'),('Recent Activity','activity'),('Activity Archive','archive')]:
                if title.startswith(prefix):
                    result[key] = [line for line in body.splitlines() if line.startswith('- ')]
        return result

    def snapshot(self):
        with self.transaction() as (_, value): return value

    def thread(self, name, state='', done=False, pinned=False, owner_asked=False):
        name = (name or '').strip()[:40]
        if not name: return 'A thread needs a name.'
        key=name.lower()
        with self.transaction() as (db,v):
            threads=v['threads']; blocked=set(v['blocked'])
            old=next((t for t in threads if t['name'].lower()==key),None)
            if done:
                v['threads']=[t for t in threads if t['name'].lower()!=key]
                if owner_asked: blocked.add(key)
                note=f"Closed '{name}'."
            else:
                if key in blocked and not owner_asked: return f"'{name}' is NOT TRACKING by {roster.owner()}'s instruction; do not re-add without his request."
                state=re.sub(r'\s+',' ',state or '').strip()[:200] or (old['state'] if old else '')
                if not state: return 'A thread needs its position and next action.'
                updated=[t for t in threads if t['name'].lower()!=key]
                updated.insert(0,dict(name=name,state=state,date=datetime.now().strftime('%Y-%m-%d'),pinned=bool(pinned or owner_asked or (old and old['pinned']))))
                parked=[]
                while len(updated)>10:
                    victim=next((t for t in reversed(updated) if not t['pinned'] and t['name'].lower()!=key),None)
                    if victim is None: return f'All working slots are pinned; ask {roster.owner()} which thread to park.'
                    updated.remove(victim); parked.append(victim)
                v['threads']=updated
                v['parked']=parked+v['parked']
                blocked.discard(key)
                note=f"Tracking '{name}'."
            v['blocked']=sorted(blocked)
            db.execute('INSERT INTO memory_events(created,kind,value) VALUES(?,?,?)',
                       (datetime.now().isoformat(),'thread',json.dumps(v,ensure_ascii=False)))
            return note

    def activity(self, note):
        note=re.sub(r'\s+',' ',note or '').strip()
        if not note: return 'No activity supplied.'
        entry=f"- {datetime.now():%Y-%m-%d}: {note}"
        with self.transaction() as (db,v):
            db.execute('INSERT INTO memory_events(created,kind,value) VALUES(?,?,?)',(datetime.now().isoformat(),'activity',entry))
            v['activity'].insert(0,entry)
            v['archive']=v['activity'][4:]+v['archive']; v['activity']=v['activity'][:4]
        return 'Activity recorded. Continue the conversation without announcing the bookkeeping.'

    def unpin(self, name):
        with self.transaction() as (db,v):
            match=next((t for t in v['threads'] if t['name']==name),None)
            if not match: return 'Thread no longer exists; list current threads again.'
            match['pinned']=False
            db.execute('INSERT INTO memory_events(created,kind,value) VALUES(?,?,?)',
                       (datetime.now().isoformat(),'unpin',json.dumps(v,ensure_ascii=False)))
        return f"Unpinned '{name}'."

    def render(self, historical=False):
        v=self.snapshot()
        lines=['## Open Threads (current working state)']
        for t in v['threads']:
            lines.append(f"- {'[P] ' if t['pinned'] else ''}[{t['name']}] {t['state']} ({t['date']})")
        if v['blocked']: lines.append('- NOT TRACKING: '+', '.join(v['blocked']))
        lines+=['\n## Recent Activity']+[line[:240] for line in v['activity']]
        with closing(sqlite3.connect(self.path)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone():
                projects=[]
                for key,raw in db.execute("SELECT key,data FROM records WHERE kind='project' ORDER BY updated DESC"):
                    record=json.loads(raw)
                    if record.get('status') in ('active','blocked'):
                        projects.append(f"- [{key}] {record['status']}: {record.get('title',key)}; next: {record.get('next_action','unspecified')}")
                if projects: lines+=['\n## Current projects (project register)']+projects[:10]
        if historical:
            lines+=['\n## Parked Threads']+[json.dumps(t,ensure_ascii=False) if isinstance(t,dict) else t for t in v['parked']]
            lines+=['\n## Activity Archive']+v['archive']
        return '\n'.join(lines)+'\n'

def without_state(text, policy=False):
    return SECTIONS.sub(lambda m: '' if m.group(1).startswith(STATE_TITLES+(POLICY_TITLES if policy else ())) else m.group(0),text)

def memory_path(root):
    """memory.md, or the candidate standing in for it during a consolidation trial (tabularium.learning.trials)."""
    from tabularium.learning import trials
    p=Path(root)/'memory.md'
    return Path(trials.overridden(p) or p)


def current_context(root, include_working=True, *, snapshot=None, include_rules=False):
    if snapshot is None:
        p = memory_path(root)
        text = p.read_text(encoding='utf-8-sig') if p.exists() else ''
    else:
        text = snapshot
        include_working = False
    prefix=text.split(MARKER)[0] if MARKER in text else text.split('## Detail')[0]
    from tabularium.memory import taste
    core=without_state(taste.RULE_SECTION.sub("", prefix),policy=True).strip()
    # Sourced facts below the detail marker are otherwise invisible at session start.
    pref_rows, decision_rows, domain = [], [], []
    today=datetime.now().strftime('%Y-%m-%d')
    current=current_facts(text)
    for match in re.finditer(r'(?ms)^### Fact ([0-9a-f]+)\n```json\n(.*?)\n```',current):
        try: record=json.loads(match.group(2))
        except ValueError: continue
        if record.get('valid_from') and record['valid_from']>today: continue
        if record.get('valid_to') and record['valid_to']<today: continue
        src=record.get('evidence',{}).get('source','source unknown')
        cond = f"[{record['condition']}] " if record.get('condition') else ''
        line=f"- {cond}{record['content']} [fact {match.group(1)}; {src}]"
        if record.get('kind') == 'user_preference':
            pref_rows.append((record, line))
        elif record.get('kind') == 'user_decision':
            decision_rows.append((record, line))
        elif record.get('kind') == 'domain_fact':
            domain.append(line)
    # When live sourced preferences + decisions exceed ALWAYS_ON_THRESHOLD, keep only universal Always-On rules in the
    # cached opening header (`window[0]`) and let per-turn `work_facts` attach matching situational rules on `window[-1]`.
    # Offline `memory_exam` (`snapshot is not None`) always receives the full list.
    filter_situational = snapshot is None and (len(pref_rows) + len(decision_rows) > taste.ALWAYS_ON_THRESHOLD)
    if filter_situational:
        prefs = [ln for rec, ln in pref_rows if taste.is_always_on_fact(rec)]
        omitted_p = len(pref_rows) - len(prefs)
        if omitted_p > 0:
            prefs.append(f"- ({omitted_p} task-specific preferences indexed for per-turn retrieval and searchable via read_memory)")
        decisions = [ln for rec, ln in decision_rows if taste.is_always_on_fact(rec)]
        omitted_d = len(decision_rows) - len(decisions)
        if omitted_d > 0:
            decisions.append(f"- ({omitted_d} task-specific decisions indexed for per-turn retrieval and searchable via read_memory)")
    else:
        prefs = [ln for _, ln in pref_rows]
        decisions = [ln for _, ln in decision_rows]
    if prefs: core+='\n\n## Sourced preferences\n'+'\n'.join(prefs)
    if decisions: core+='\n\n## Sourced decisions\n'+'\n'.join(decisions)
    if domain: core+='\n\n## Sourced domain facts\n'+'\n'.join(domain)
    context = core + ('\n\n' + WorkingMemory(root).render() if include_working else '')
    section = taste.RULE_SECTION.search(text) if include_rules else None
    return context + "\n\n" + section.group().strip() if section else context

def read_view(root, *, snapshot=None):
    if snapshot is None:
        p = memory_path(root)
        text = p.read_text(encoding='utf-8-sig') if p.exists() else ''
    else:
        text = snapshot
    text=SECTIONS.sub(lambda m: '## Historical policy snapshot: '+m.group(1)+'\nNot current authority; consult POLICY.md and routing.json.\n'+m.group(2) if m.group(1).startswith(POLICY_TITLES) else m.group(0),text)
    return without_state(text) + ('' if snapshot is not None else '\n' + WorkingMemory(root).render(historical=True))


# One tool contract for every agent; callers receive separate dictionaries.
def memory_tool_schema():
    """The schema with the owner's name as the roster has it; the text below carries the {owner} token."""
    return roster.fill(_memory_tool_schema())


def _memory_tool_schema():
    return {'name': 'remember',
     'description': 'Your one memory writer. Memory is for what you would want to know next time: what {owner} '
                    'decided and prefers, where a matter stands, what worked and what did not. You judge what is '
                    'worth keeping; the rules here are about how a record is made, not what to record. '
                    'kind=user_decision|user_preference|domain_fact|assistant_proposal|observation|inference saves '
                    'a SOURCED fact: content + source (message:<archive id> from search_conversations, '
                    'or a saved task_state actions JSON path) + exact quote; the speaker and the quote '
                    'are checked, the truth is not; supersedes=<fact id> replaces a prior sourced fact '
                    'and keeps its history. kind=note appends a dated unsourced note (never for '
                    "{owner}'s decisions or preferences: those need a source and quote). kind=lesson "
                    'records a lesson across any layer: (1) a skill (`skills/<name>/SKILL.md` or `skills/<name>/checks/*.py`), '
                    '(2) `SKILL.md` (`## Lessons` ledger only, for a habit of conversation), (3) a delegation contract '
                    '(`skills/work-delegation/references/delegates/<agent>.json` or `skills/work-delegation/SKILL.md`), or '
                    '(4) runtime code (`src/tabularium/<module>.py` outside `layers.PROTECTED`). For text layers (1-3), pass '
                    'source (`message:<id>` or task checkpoint path), content (the failure in one line), cause (the decision that allowed it), '
                    'anchor (exact passage from method_path, which old must contain) or silent_at, explains, method_path, old, and new. '
                    'For runtime code (4), pass content, source, cause, method_path (`src/tabularium/...`), anchor (exact code line/snippet from method_path), '
                    'spec_markdown (change spec including `persisted formats touched: none` or additive backward-compatible note), and '
                    'test_code (a unittest regression test that fails on current code and passes once fixed): the runtime runs the Red Check '
                    "against LKG, builds in an isolated engineer worktree, and shows `Harness release <key>` to {owner} on the dashboard once all 4 gates pass (targets in `layers.PROTECTED` automatically write a protected report instead). "
                    'Nothing changes until {owner} approves it. A reminder in SKILL.md for something runtime code caused or should enforce is a patch: fix the layer where the cause lives. '
                    'Use it whenever you find you would do something '
                    'differently next time, in the foreground too. kind=thread keeps working memory: '
                    'name, state (position + next step), done, pinned, owner_asked=true when {owner} '
                    'asked to track or drop it. old+new alone (omit kind and state) immediately corrects one exact sentence and '
                    'archives the old wording. Read the relevant section first (read_memory) so you do '
                    'not duplicate. Removing whole sections is a maintenance script {owner} runs, not a '
                    'tool. kind=consolidate is for the weekly review clean-ups (merging duplicates, retiring '
                    'stale sections): old+new (new empty removes) accumulate into a candidate copy that is not '
                    'live; state=trial queues the memory exam on live and candidate alike (about two minutes); '
                    "state=status shows edits and scores; state=apply asks {owner} to approve that exact change and runs it only on yes; state=rebase when memory.md changed "
                    "since the candidate; state=discard drops it.",
     'input_schema': {'type': 'object',
                      'properties': {'kind': {'type': 'string',
                                              'enum': ['user_preference',
                                                       'user_decision',
                                                       'domain_fact',
                                                       'assistant_proposal',
                                                       'observation',
                                                       'inference',
                                                       'note',
                                                       'thread',
                                                       'lesson',
                                                       'consolidate']},
                                     'content': {'type': 'string'},
                                     'source': {'type': 'string'},
                                     'quote': {'type': 'string'},
                                     'valid_from': {'type': 'string',
                                                    'description': 'YYYY-MM-DD or empty; do not guess'},
                                     'valid_to': {'type': 'string',
                                                  'description': 'YYYY-MM-DD or empty'},
                                     'supersedes': {'type': 'string',
                                                    'description': 'Prior current fact ID, or empty'},
                                     'old': {'type': 'string',
                                             'description': 'Correction: exact current text occurring '
                                                            'once'},
                                     'new': {'type': 'string'},
                                     'reason': {'type': 'string'},
                                     'name': {'type': 'string',
                                              'description': 'thread: short stable id'},
                                     'state': {'type': 'string',
                                               'description': 'thread: position + next step'},
                                     'done': {'type': 'boolean'},
                                     'pinned': {'type': 'boolean'},
                                     'owner_asked': {'type': 'boolean'},
                                     'method_path': {'type': 'string',
                                                     'description': 'lesson: skill file, SKILL.md, delegation contract JSON, or src/tabularium/*.py'},
                                     'cause': {'type': 'string', 'description': 'lesson: the decision in the method or code that allowed the failure'},
                                     'anchor': {'type': 'string', 'description': 'lesson: exact passage or code snippet quoted from method_path'},
                                     'silent_at': {'type': 'string', 'description': 'lesson: where the method says nothing, when there is no anchor'},
                                     'deletes': {'type': 'string', 'description': 'lesson: words from anchor that carried the wrong decision and do not survive in new'},
                                     'alternatives': {'type': 'array', 'items': {'type': 'string'}, 'description': 'lesson: two distinct designs considered for an anchored rewrite'},
                                     'siblings': {'type': 'array', 'items': {'type': 'object'}, 'description': 'lesson: edits or keep reasons for twin rules in other skills'},
                                     'explains': {'type': 'array', 'items': {'type': 'string'}, 'description': 'lesson: keys of the other open observations this cause accounts for'},
                                     'spec_markdown': {'type': 'string', 'description': 'code lesson: change spec markdown (must declare persisted formats touched: none or additive note)'},
                                     'test_code': {'type': 'string', 'description': 'code lesson: Python unittest module that fails on current LKG snapshot and passes once fixed'},
                                     'extra_allowed_paths': {'type': 'array', 'items': {'type': 'string'}, 'description': 'code lesson: optional additional src/tabularium/*.py paths needed for the fix'}},
                      'required': []}}
