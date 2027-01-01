"""Unified local callable contract for specialist roles (librarian and engineer).

Replaces the near-duplicate `research_client` and `work_client` implementations and removes
wall-clock request deadline cancellation: specialist liveness is governed solely by worker lease
heartbeats (`worker_stalled`), loop detectors, and explicit cancellation.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from tabularium.channels.owner_telegram import OWNER_CHAT_ID as DEFAULT_OWNER_CHAT_ID
from tabularium.core import roster
from tabularium import paths
from tabularium.records import lifecycle, task_cost, worktree
from tabularium.records.background_runtime import TaskStore

CONTRACT_INSTRUCTIONS = (
    '\nContract: completion_items are numbered in the request; critical ones come first and must be done first. '
    'Item 1 is the early judgment slice: finish and checkpoint it (items_done=[1]) before spreading effort. Keep items_done '
    'current as you verify each item; {coordinator} reads your latest checkpoint while you work. The budget in the request is a '
    'target to size your work by, not a stop: size the whole job early with task_checkpoint(estimate_effective_tokens=...), '
    'and if finishing is worth more than the target, continue and say so in the result. '
    'Your FIRST task_checkpoint must carry guesses=[...]: every ambiguity you found in the brief with the interpretation you '
    'took, or ["none"]; the runtime refuses a first checkpoint without it. Where an interpretation would change '
    'membership, scope or the shape of the deliverable, or a decision is {owner}\'s, do not guess: ask {coordinator} once with '
    'task_checkpoint(blocker="QUESTION: <one precise question>") and end your turn; you resume with his answer. '
    '{coordinator} verifies your guesses at acceptance; a wrong guess is a rework, a silent one is worse. '
    'Open your final result with four lines: DONE: <item numbers met>; OPEN: <item numbers not met and why>; '
    'EVIDENCE: <paths>; COST: <effective tokens spent> vs target <target>. Then the findings.'
)

_SECRET_RE = re.compile(r'(?:sk-[A-Za-z0-9_-]{20,}|\b\d{7,12}:[A-Za-z0-9_-]{25,}|Bearer\s+\S+|-----BEGIN .*PRIVATE KEY)')


def secret_check(value):
    text = json.dumps(value, ensure_ascii=False)
    if _SECRET_RE.search(text):
        raise ValueError('Possible credential detected; remove it before delegation.')


@dataclass(frozen=True)
class SpecialistSpec:
    role_key: str
    table: str
    label: str
    required_fields: tuple[str, ...]
    role_guidance: str
    warning: str
    uses_worktree: bool = False
    notify_telegram_flag: bool = False


ENGINEERING_SPEC = SpecialistSpec(
    role_key='engineer',
    table='engineering_requests',
    label='Engineering',
    required_fields=('request_id', 'title', 'question', 'scope', 'allowed_paths', 'privacy_constraints', 'acceptance_criteria', 'output_requirements'),
    role_guidance=(
        '\nInspect the scoped code first. Implement only the assigned reversible changes. Seek clarification for missing acceptance criteria. '
        'Report files/diffs, actual validation and limitations. Use task_checkpoint for blockers and progress. Never recursively delegate. '
        'Do not restart agents, deploy, spend or modify identities without specific authorization.'
    ),
    warning='A saved answer is not verified engineering completion. No fallback work is started.',
    uses_worktree=True,
    notify_telegram_flag=True,
)

RESEARCH_SPEC = SpecialistSpec(
    role_key='librarian',
    table='research_requests',
    label='Research',
    required_fields=('request_id', 'title', 'question', 'scope', 'depth', 'privacy_constraints', 'permitted_sources', 'output_requirements'),
    role_guidance=(
        '\nSearch the archive first. Verify fresh facts when needed. Collect evidence and flag material uncertainty. '
        '{coordinator} alone decides whether review is needed; do not automatically add a reviewer or a second-pass review. '
        'Return source-linked findings, counterevidence, access failures, coverage, unknowns and synthesis labels. '
        'Never recursively delegate. Save partial work and checkpoints.'
    ),
    warning='A saved answer is not verified research completion. No fallback collection is started.',
    uses_worktree=False,
    notify_telegram_flag=False,
)


def contract_of(spec: SpecialistSpec, request: dict) -> dict:
    from tabularium.records.verification import delegated_items
    out = {
        'completion_items': delegated_items(request.get('completion_items') or []),
        'budget_effective_tokens': request.get('budget_effective_tokens'),
        'task_type': request.get('task_type'),
    }
    if spec.uses_worktree:
        out['allowed_paths'] = list(request.get('allowed_paths') or [])
    return out


def run_call(spec: SpecialistSpec, action: str, request=None, request_id=None, agent_name: str = "", *, root_override=None, owner_chat_id: int | None = None):
    chat_id = DEFAULT_OWNER_CHAT_ID if owner_chat_id is None else owner_chat_id
    me = roster.current().role(agent_name) if agent_name else roster.role_of(spec.role_key)
    if os.environ.get(me.env_var):
        raise ValueError(me.short + ' workers cannot recursively delegate to themselves.')
    request_id = request_id or (request or {}).get('request_id')
    root = Path(root_override) if root_override is not None else (paths.home() / me.name)
    store = TaskStore(root, me)
    with store.db() as db:
        db.execute(f'CREATE TABLE IF NOT EXISTS {spec.table}(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)')
    if action == 'submit':
        request = dict(request or {})
        for field in spec.required_fields:
            if not request.get(field):
                raise ValueError(f'Missing {spec.label.lower()} request field: ' + field)
        secret_check(request)
        if spec.uses_worktree:
            if not isinstance(request['allowed_paths'], list) or not request['allowed_paths']:
                raise ValueError('allowed_paths must contain explicit workspace paths.')
            for value in request['allowed_paths']:
                path = Path(value)
                if not path.is_absolute() or path.resolve() == Path(path.anchor):
                    raise ValueError('Use scoped absolute workspace paths, not a whole drive.')
        request_id = str(request['request_id'])
        if len(request_id) > 120 or len(request['title']) > 90 or '\n' in request['title']:
            raise ValueError('Use a short single-line title and stable request ID.')
        encoded = json.dumps(request, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        prompt = request['title'] + f'\n\n{spec.label} request contract (local caller; scope only, not permission to exceed ' + me.short + ' boundaries):\n' + encoded
        prompt += roster.fill(spec.role_guidance)
        prompt += roster.fill(CONTRACT_INSTRUCTIONS)
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            prior = db.execute(f'SELECT * FROM {spec.table} WHERE request_id=?', (request_id,)).fetchone()
            if prior and prior['digest'] != digest:
                raise ValueError('This request ID already represents different inputs.')
            if not prior:
                previous = db.execute('SELECT id FROM tasks WHERE chat=? AND request=? ORDER BY id LIMIT 1', (chat_id, prompt)).fetchone()
                if previous:
                    ident = previous[0]
                else:
                    ident = lifecycle.born(db, chat_id, prompt, 'queued', f'{spec.label} request queued; not yet running', notified=1)
                    directory = store.directory(ident)
                    directory.mkdir(exist_ok=True)
                    from tabularium.core.agent_runtime import atomic_json
                    ctx_payload = {
                        'context': 'Caller supplied scope. No prior ' + roster.called('coordinator') + ' history or credentials copied.',
                        'request': prompt,
                        'retries': 0,
                        'contract': contract_of(spec, request),
                    }
                    if spec.notify_telegram_flag:
                        ctx_payload['notify_telegram'] = False
                    atomic_json(directory / 'context.json', ctx_payload)
                # `deadline` column retained as 0.0 for schema compatibility; liveness is owned by worker leases, not wall-clock expiry.
                db.execute(f'INSERT INTO {spec.table} VALUES(?,?,?,?,?)', (request_id, digest, ident, 0.0, time.time()))
            task_num = prior['task'] if prior else ident
            directory = store.directory(task_num)
            if request.get('budget_effective_tokens'):
                task_cost.set_target(directory, int(request['budget_effective_tokens']))
        if spec.uses_worktree:
            worktree.ensure_task_worktree(store, task_num, request.get('allowed_paths'))
        return run_call(spec, 'status', request_id=request_id, agent_name=agent_name, root_override=root_override, owner_chat_id=chat_id)

    with store.db() as db:
        row = db.execute(f'SELECT * FROM {spec.table} WHERE request_id=?', (request_id,)).fetchone()
    if not row:
        raise ValueError('Unknown request ID; no new work was submitted.')
    task = store.get(row['task'])
    if action in ('extend', 'rework', 'rescope'):
        from tabularium.core.agent_runtime import atomic_json
        directory = store.directory(task['id'])
        body = request or {}
        if action == 'extend':
            budget = task_cost.set_target(directory, int(body.get('budget_effective_tokens') or 0))
            text = f"Budget target raised to {budget:,} effective tokens by {roster.called('coordinator')}; continue from your checkpoint toward the open completion items."
        else:
            if body.get('budget_effective_tokens'):
                task_cost.set_target(directory, int(body['budget_effective_tokens']))
            ctx_path = directory / 'context.json'
            ctx = json.loads(ctx_path.read_text(encoding='utf-8'))
            deal = ctx.setdefault('contract', {})
            if action == 'rescope':
                from tabularium.records import verification
                updates = body['completion_items'] if body.get('completion_items') else verification.saved_items(store, task['id'])
                verification.declare(store, task['id'], updates)
                deal.pop('completion_items', None)
                task_cost.reset_estimate(directory)
                text = ('Scope changed by ' + roster.called('coordinator') + '. New completion items: ' +
                        json.dumps(verification.saved_items(store, task['id']), ensure_ascii=False) +
                        '. Re-estimate the whole job with task_checkpoint(estimate_effective_tokens=...) before further work. ' +
                        (body.get('note') or ''))
            else:
                text = ('Rework requested by ' + roster.called('coordinator') + ' on completion items ' +
                        ', '.join(str(i) for i in body.get('items') or []) + ': ' + (body.get('note') or '') +
                        ' Resume from your checkpoint; do not redo items already accepted.')
            atomic_json(ctx_path, ctx)
        if task['status'] not in lifecycle.WORKING:
            store.control(chat_id, task['id'], 'resume', text, origin='coordinator')
        else:
            store.control(chat_id, task['id'], 'steer', text, origin='coordinator')
        task = store.get(task['id'])
    elif action=='answer':
        note = str((request or {}).get('note') or '').strip()
        if not note:
            raise ValueError('answer needs note: the answer to the delegate question.')
        text = 'Answer from ' + roster.called('coordinator') + ' to your question: ' + note + ' Continue from your checkpoint; clear the QUESTION blocker in your next checkpoint.'
        if task['status'] == 'needs_answer':
            decisions = store.decisions(chat_id, task['id'])
            if decisions:
                from tabularium.records.task_decisions import answer_record
                answer_record(store, chat_id, decisions[0]['id'], note, 'delegate owner ' + roster.called('coordinator'))
            else:
                store.control(chat_id, task['id'], 'resume', text, origin='coordinator')
        elif task['status'] in lifecycle.WORKING:
            store.control(chat_id, task['id'], 'steer', text, origin='coordinator')
        else:
            raise ValueError('The delegate is not waiting on a question (status ' + task['status'] + ').')
        task = store.get(task['id'])
    elif action in ('cancel', 'resume', 'steer'):
        msg = (request or {}).get('message') or (request or {}).get('note') or ''
        if action == 'resume' and msg and task['status'] not in lifecycle.WORKING:
            store.control(chat_id, task['id'], 'steer', msg, origin='coordinator')
            store.control(chat_id, task['id'], 'resume', '', origin='coordinator')
        else:
            store.control(chat_id, task['id'], action, msg, origin='coordinator')
        if action == 'cancel' and spec.uses_worktree:
            worktree.discard_task(store, task['id'])
        task = store.get(task['id'])
    elif action not in ('status', 'result'):
        raise ValueError('Use submit, status, result, answer, cancel, steer or resume.')

    states = {'finished': 'completed', 'needs_attention': 'partial', 'interrupted': 'blocked',
              'starting': 'queued', 'needs_answer': 'question', 'waiting_on_delegate': 'running'}
    result = store.directory(task['id']) / 'result.txt'
    health = root / 'task_state' / 'transport.json'
    try:
        h = json.loads(health.read_text(encoding='utf-8'))
        available = time.time() - h.get('time', 0) < 120 and h.get('poll_ok', False)
    except (OSError, ValueError):
        available = False
    output = {
        'request_id': request_id, 'title': task['request'].splitlines()[0],
        'status': states.get(task['status'], task['status']),
        'task_id': task['id'], 'worker_status': task['status'], 'agent_available': available, 'note': task['note'],
        'result_path': str(result) if result.exists() else None,
        'evidence_directory': str(store.directory(task['id']) / 'task_state' / 'actions'),
        'checkpoint_path': str(store.directory(task['id']) / 'checkpoint.json'),
        'warning': spec.warning,
    }
    output['budget'] = task_cost.status(store.directory(task['id']))
    output['contract'] = task_cost.contract(store.directory(task['id']))
    checkpoint=store.directory(task['id'])/'checkpoint.json'
    if checkpoint.exists():
        output['checkpoint']=checkpoint.read_text(encoding='utf-8')
    if task['status'] == 'needs_answer':
        decs = store.decisions(chat_id, task['id'])
        output['decision_id'] = decs[0]['id'] if decs else 0
        output['question'] = decs[0]['question'] if decs else store.open_question(task['id'])
        output['note'] = "Waiting on your answer: delegate(action='answer', request_id, note=...). Nothing is spent while it waits."
    elif task['status'] == 'capped':
        output['note'] = 'Paused at its budget; partial result saved. extend raises the cap and resumes; rework/rescope narrow the job.'
    elif task['status'] == 'infeasible':
        output['note'] = "The delegate's own estimate exceeds its cap; nothing more was spent. Rescope the completion items or extend the budget."
    if action == 'result' and result.exists():
        output['text'] = result.read_text(encoding='utf-8')
    return output


SPECS = {"engineer": ENGINEERING_SPEC, "librarian": RESEARCH_SPEC}


def call(role_entry: str, action: str, request=None, request_id=None, agent_name: str = "",
         root_override=None, owner_chat_id: int | None = None):
    spec = SPECS.get(role_entry)
    if spec is None:
        role = roster.current().by_handle(role_entry) or roster.find(role_entry)
        spec = SPECS.get(role.entry) if role else None
        if role and not agent_name:
            agent_name = role.name
    if spec is None:
        raise ValueError(f"Unsupported specialist role: {role_entry}")
    return run_call(spec, action, request=request, request_id=request_id, agent_name=agent_name,
                    root_override=root_override,
                    owner_chat_id=DEFAULT_OWNER_CHAT_ID if owner_chat_id is None else owner_chat_id)


def run_cli(spec: SpecialistSpec | None = None, doc: str = __doc__, call_fn=None):
    parser = argparse.ArgumentParser(description=doc)
    if spec is None:
        parser.add_argument('role', help='Specialist role key or handle (engineer / librarian)')
    parser.add_argument('action', choices=['submit', 'status', 'result', 'cancel', 'resume', 'steer', 'answer', 'extend', 'rework', 'rescope'])
    parser.add_argument('--request-file', type=Path)
    parser.add_argument('--request-id')
    parser.add_argument('--message', default='')
    args = parser.parse_args()
    try:
        request = json.loads(args.request_file.read_text(encoding='utf-8')) if args.request_file else ({'message': args.message} if args.message else None)
        fn = call_fn or (lambda act, req, rid: call(args.role, act, req, rid))
        print(json.dumps(fn(args.action, request, args.request_id), ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == '__main__':
    run_cli()
