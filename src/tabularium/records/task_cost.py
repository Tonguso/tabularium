"""Provider usage and a separately labelled heuristic effort score, and the per-turn awareness line.

Only delegates with a brief target pause for coordinator review at twice that target.
The agent's own estimate remains advisory. Loop detection is independent.

Three sources, all already written by the task itself:
- spend: the task's usage_events (task_state/inbox.sqlite3), weighted;
- the agent's own estimate: checkpoint.json (task_checkpoint estimate_effective_tokens);
- a delegate's target: the contract in context.json (budget_effective_tokens from the brief).
"""
import json
import sqlite3
from pathlib import Path
from tabularium.models.usage import aggregate, input_total, decode
from tabularium.records import sqlite_db

EFFECTIVE_WEIGHTS = {'input_uncached': 1.0, 'cache_write': 1.25, 'cache_read': 0.1, 'output': 5.0}
TASK_TYPES = ('basket_build', 'basket_verification', 'research', 'engineering', 'probe', 'other')
PAUSE_MULTIPLE = 2.0
OVER_ESTIMATE_MULTIPLE = 2.0   # past this x the agent's own estimate the line asks for a value-for-cost decision


def query_task_usage(directory, fields, *, kinds=(), order_by="created,id") -> list[tuple]:
    """Read a task's (or standalone inbox's) `usage_events` rows from the agent's single `task_state/inbox.sqlite3`
    (`WHERE task = <tid>`), falling back to a legacy or synthetic `<directory>/task_state/inbox.sqlite3` when present."""
    directory = Path(directory)
    candidates = []
    if directory.name.isdecimal() and directory.parent.name == "background":
        candidates.append((directory.parents[1] / "inbox.sqlite3", int(directory.name)))
    candidates.append((directory / "task_state" / "inbox.sqlite3", 0 if not (directory.name.isdecimal() and directory.parent.name == "background") else None))
    for db_path, wanted_task in candidates:
        if not db_path.is_file():
            continue
        con = sqlite_db.connect(db_path, readonly=True, timeout=5, row_factory=None)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='usage_events'").fetchone():
                continue
            cols = {r[1] for r in con.execute("PRAGMA table_info(usage_events)")}
            select_exprs = [f if f in cols else "''" for f in fields]
            where = []
            args = []
            if kinds:
                where.append(f"kind IN ({','.join('?' for _ in kinds)})")
                args.extend(kinds)
            if wanted_task is not None and wanted_task > 0:
                if "task" not in cols:
                    continue
                where.append("task=?")
                args.append(wanted_task)
            elif wanted_task == 0 and "task" in cols:
                where.append("coalesce(task,0)=0")
            sql = f"SELECT {','.join(select_exprs)} FROM usage_events"
            if where:
                sql += " WHERE " + " AND ".join(where)
            if order_by:
                order_cols = [c for c in order_by.split(",") if c.strip() in cols]
                if order_cols:
                    sql += " ORDER BY " + ",".join(order_cols)
            rows = con.execute(sql, args).fetchall()
            if rows or wanted_task == 0:
                return rows
        finally:
            con.close()
    return []


def effective_tokens(metrics):
    """Heuristic only, never billing or quota. Missing cache splits are conservatively estimated."""
    m = dict((metrics or {}).get("known_subtotals") or {})
    m.update({k: v for k, v in (metrics or {}).items() if v is not None})
    if m.get('input_uncached') is None and m.get('input_total') is not None:
        cached = m.get('cache_read') or 0
        m = dict(m, input_uncached=max(0, (m['input_total'] or 0) - cached - (m.get('cache_write') or 0)))
    return int(round(sum((m.get(k) or 0) * w for k, w in EFFECTIVE_WEIGHTS.items())))


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def contract(directory):
    """Budget metadata plus the task's durable requirements; old files are migration input only."""
    directory = Path(directory)
    value = _read(directory / 'context.json').get('contract') or {}
    path = directory.parent / 'jobs.sqlite3'
    if path.exists() and directory.name.isdecimal():
        db = sqlite_db.connect(path, readonly=True, timeout=5, row_factory=None)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='requirements'").fetchone():
                row = db.execute("SELECT items FROM requirements WHERE task=? AND request=''", (int(directory.name),)).fetchone()
                if row is not None:
                    value['completion_items'] = json.loads(row[0])
        finally:
            db.close()
    return value


def checkpoint(directory):
    return _read(Path(directory) / 'checkpoint.json')


def target(directory):
    value = contract(directory).get('budget_effective_tokens')
    return int(value) if value else None


def set_target(directory, value):
    """Record (or raise) a delegate's target in its contract. Information for the worker's awareness line; nothing
    pauses at it. Returns the value."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError('Target must be a positive integer of effective tokens.')
    from tabularium.core.agent_runtime import atomic_json
    path = Path(directory) / 'context.json'
    data = _read(path)
    data.setdefault('contract', {})['budget_effective_tokens'] = value
    atomic_json(path, data)
    return value


def reset_estimate(directory):
    """After a rescope the delegate must estimate the new scope again."""
    path = Path(directory) / 'checkpoint.json'
    data = checkpoint(directory)
    if 'estimate_effective_tokens' in data:
        data.pop('estimate_effective_tokens')
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def spend(directory):
    """Reported counters and heuristic score; unfinished tools are not additional model calls."""
    rows = query_task_usage(directory, ("kind", "metrics", "role"), kinds=("response", "tool_started"))
    records, pending = [], 0
    for kind, raw, role in rows:
        if kind == 'tool_started':
            pending += 1
        else:
            pending = 0
            records.append(decode(raw, role))
    out = aggregate(records)
    out.update(estimated_effective_tokens=sum(effective_tokens(m) for m in records),
               estimate_incomplete=bool(pending) or any(any(m.get(k) is None for k in EFFECTIVE_WEIGHTS) for m in records),
               unknown_usage=sum(input_total(m) is None or m.get('output') is None for m in records),
               turns=len(records), pending_tools=pending)
    return out


def family(label):
    """The company behind a provider label, so a route through a vendor's own client and its API count as one."""
    label = str(label or "").lower()
    return "anthropic" if "claude" in label or "anthropic" in label else "google" if "gemini" in label else label


def providers(directory):
    """The model providers that answered in a task, from its usage records."""
    rows = query_task_usage(directory, ("provider",), kinds=("response",), order_by="")
    return sorted({family(row[0]) for row in rows if row[0]})


def status(directory):
    """Spend plus the target and estimate, for a client's status reply."""
    out = spend(directory)
    out['target'] = target(directory)
    out['own_estimate'] = checkpoint(directory).get('estimate_effective_tokens')
    if out['target']:
        out['ratio'] = round(out['estimated_effective_tokens'] / out['target'], 2)
    return out


def phase(directory, usage=None):
    """Only a brief target can pause a task. Foreground chats have no phase."""
    if not (Path(directory) / 'context.json').exists():
        return None
    goal = target(directory)
    estimate = None if goal else checkpoint(directory).get('estimate_effective_tokens')
    if not goal and not estimate:
        return 'work'
    spent = (usage or spend(directory))['estimated_effective_tokens']
    if goal:
        if spent >= goal * PAUSE_MULTIPLE:
            return 'paused'
        return 'over_target' if spent >= goal else 'work'
    if estimate and spent >= estimate * OVER_ESTIMATE_MULTIPLE:
        return 'over_estimate'
    return 'work'


INSTRUCTION = {
    'work': 'Spend where another action could change the answer; before a costly step ask whether finishing is worth it, and if not, say so in the result and stop. Repeating a failing step is never worth it.',
    'over_estimate': 'You have spent twice your own estimate. Decide now: finish from what you have, or continue and state in the result why the extra spend was worth it. Repeating a failing step is never worth it.',
    'over_target': 'Past the budget target in the brief. Finish if finishing is worth it and report the cost against the target. At twice the target the runtime pauses you and returns your checkpoint to the coordinator; save task_checkpoint with what is done and what is left now.',
    'paused': 'Paused at twice the brief target. The coordinator can raise the target to resume from this checkpoint.'}


def notice(directory):
    """One awareness line per turn for a background task: spend so far, the agent's own estimate or the brief
    target. Requirements and proof appear only in the task contract. It informs the value-for-cost decision; it never stops anything. '' in the
    foreground chat. The '[Budget ' prefix is what the identical-call guard strips before hashing a result."""
    if not directory:
        return ''
    usage = spend(directory)
    current = phase(directory, usage)
    if current is None:
        return ''
    summary = {k: usage[k] for k in ('input_total', 'output', 'estimated_effective_tokens', 'estimate_incomplete', 'pending_tools')}
    goal = target(directory)
    summary['scope'] = 'request' if goal else 'task'
    if goal:
        summary['brief_target'] = goal
    plan = checkpoint(directory)
    if plan.get('estimate_effective_tokens'):
        summary['own_estimate'] = plan['estimate_effective_tokens']
    if plan.get('estimate_turns'):
        summary['planned_turns'] = plan['estimate_turns']
    return (f'[Budget {current}] ' + json.dumps(summary) + ' ' + INSTRUCTION[current]
            + ' Reported tokens and heuristic estimate; neither measures subscription quota. Pending work is unmeasured.')
