"""Brief-quality rules for the coordinator's delegations: the parts of "give clear orders" that can be enforced.

A chief of staff's brief fails in four ways that have nothing to do with wording: too many jobs in one,
no arithmetic (units x unit cost vs budget), no priority, and not knowing what the delegate can do.
Research request #17 (2026-10-06) had all four with a perfectly articulate brief. These rules refuse such a brief
before dispatch; the work-delegation skill holds the judgment the rules cannot make, plus worked
examples under references/briefs/ that grow from the scorecard.
"""
from tabularium.paths import home as _home
import hashlib
import json
import re
import time
from pathlib import Path

from tabularium.core import roster

ROOT = _home()/roster.role_of('coordinator').name
SKILL = ROOT / 'skills' / 'work-delegation'
CARDS = SKILL / 'references' / 'delegates'
BRIEFS = SKILL / 'references' / 'briefs'
MAX_CRITICAL, MAX_ITEMS = 3, 6
SAVE_WORDS = re.compile(r'\b(save|saved|write|written|output|deliver|put|store|export)\w*\b', re.I)
WIN_PATH = re.compile(r'[A-Za-z]:\\[^\s"\'`<>|,;)\]]+')


def validate_items(items):
    """Numbered definition of done: {item, check, critical[, early]}. Critical first, at most MAX_CRITICAL
    critical and MAX_ITEMS total (more is two requests), and item 1 is the early judgment slice."""
    if not isinstance(items, list) or not items:
        return 'completion_items must be a non-empty list of {item, check, critical}.'
    for n, it in enumerate(items, 1):
        if (not isinstance(it, dict) or not str(it.get('item', '')).strip() or not str(it.get('check', '')).strip()
                or not isinstance(it.get('critical'), bool)):
            return f'completion item {n} needs item, check (how it is verified) and critical (true/false).'
    flags = [it['critical'] for it in items]
    if not any(flags):
        return 'At least one completion item must be critical; otherwise nothing defines done.'
    if flags != sorted(flags, reverse=True):
        return 'List critical completion items first; the delegate works them in order.'
    if sum(flags) > MAX_CRITICAL or len(items) > MAX_ITEMS:
        return (f'{sum(flags)} critical / {len(items)} items: more than {MAX_CRITICAL} critical or {MAX_ITEMS} total is several jobs in one. '
                'Split into sequential requests; write the second brief after the first result is accepted.')
    if items[0].get('early') is not True:
        return ('Item 1 must be the early judgment slice (early: true): the smallest piece whose result lets you judge the whole '
                'job, e.g. "exposure facts for the 8 tier-one names". The delegate finishes and checkpoints it first.')
    from tabularium.records.verification import validate_items as validate_checks
    try:
        validate_checks(items)
    except ValueError as exc:
        return str(exc)
    return None


def guesses_refusal(guesses, verdict):
    """'' when acceptance may proceed, else the text refusing it: a delegate that stated assumptions gets a verdict on them."""
    real = [g for g in (guesses or []) if str(g).strip().lower() not in ('none', '')]
    if not real:
        return ''
    text = str(verdict or '').strip()
    if text.lower() == 'ok' or text.lower().startswith('wrong:'):
        return ''
    return ("accept needs guesses_verdict for the delegate's stated assumptions: 'ok' if each matches " + roster.owner() + "'s intent, or "
            "'wrong: <which assumption and what was meant>' (then rework the items it affected). Assumptions: "
            + '; '.join(str(g)[:140] for g in real))


def load_card(agent, cards_dir=None):
    """What the delegate can do: writable paths, tools, sources, limits. {} when no card exists."""
    from tabularium.learning.trials import overridden
    base = Path(cards_dir) if cards_dir is not None else CARDS
    raw_path = base / f'{agent}.json'
    path = Path(overridden(raw_path) or raw_path)
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _under(path, roots):
    p = path.lower().rstrip('\\')
    return any(p == r.lower().rstrip('\\') or p.startswith(r.lower().rstrip('\\') + '\\') for r in roots)


def path_refusal(agent, card, output_path='', *texts):
    """Refuse a brief that tells the delegate to save somewhere it cannot write (research request #17: the coordinator's scratch)."""
    roots = card.get('writable_paths') or []
    if not roots:
        return None
    if output_path and not _under(output_path, roots):
        return f"{agent} cannot write to {output_path}. Its writable paths: {', '.join(roots)}. Point output_path there; you read it from there."
    for text in texts:
        for match in WIN_PATH.finditer(text or ''):
            path = match.group(0)
            if not path.lower().startswith('d:\\agents\\') or _under(path, roots):
                continue
            before = text[max(0, match.start() - 80):match.start()]
            if SAVE_WORDS.search(before):
                return (f"The brief tells {agent} to save to {path}, which it cannot write. Writable: {', '.join(roots)}. "
                        'Fix the path (a delegate once spent part of its budget discovering this).')
    return None


# ── The decision to delegate at all ─────────────────────────────────────────────────────────────
# Multi-agent costs ~15x a single agent's tokens (Anthropic) and matches a single agent at equal budget
# unless the work is parallel across many units, exceeds one context window, needs a capability the
# orchestrator lacks, or needs a check it cannot do on itself (2026 equal-budget studies). The owner: the coordinator
# must make that call, not delegate by reflex. So the call is written down and priced.


def append_lesson(request_id, agent, lesson, items_unmet, briefs_dir=None, *, agent_root=None, chat=None, task_id=None):
    """Record an unreviewed brief observation in `observations.md` (not read into future briefs) and enter a candidate lesson."""
    base = Path(briefs_dir) if briefs_dir is not None else BRIEFS
    base.mkdir(parents=True, exist_ok=True)
    path = base / 'observations.md'
    header = '# Brief observations (recorded by ' + roster.called('coordinator') + ' at acceptance; promote approved rules to lessons.md via lesson trial)\n\n'
    clean_lesson = ' '.join(str(lesson).split())
    new_line = f"- {time.strftime('%Y-%m-%d')} {agent} {request_id} (unmet items {items_unmet}): {clean_lesson}"
    if not path.exists():
        path.write_text(header + new_line + '\n', encoding='utf-8')
    else:
        existing = path.read_text(encoding='utf-8').splitlines()
        kept = []
        replaced = False
        needle = f" {request_id} "
        for line in existing:
            if line.startswith('- ') and needle in line:
                if not replaced:
                    kept.append(new_line)
                    replaced = True
            else:
                kept.append(line)
        if not replaced:
            kept.append(new_line)
        path.write_text('\n'.join(kept).rstrip('\n') + '\n', encoding='utf-8')

    resolved_root = Path(agent_root).resolve() if agent_root is not None else None
    if resolved_root is None and len(base.resolve().parents) >= 4 and base.resolve().parts[-4:-1] == ('skills', 'work-delegation', 'references'):
        cand_root = base.resolve().parents[3]
        if (cand_root / 'task_state').is_dir():
            resolved_root = cand_root
    if resolved_root is not None:
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        from tabularium.learning import learning
        resolved_chat = OWNER_CHAT_ID if chat is None else chat
        source = f"task:{int(task_id)}" if task_id is not None else str(request_id)
        try:
            learning.propose(
                resolved_root,
                resolved_chat,
                f"Delegation brief observation ({agent}, {request_id}, unmet {items_unmet}): {clean_lesson}",
                source,
                "other",
            )
        except Exception:
            pass
    return path


def pending_lesson_migration(briefs_dir=None) -> list[dict]:
    """List existing unmigrated lines in `lessons.md` so the owner can choose keep-as-guidance vs move-to-observations."""
    base = Path(briefs_dir) if briefs_dir is not None else BRIEFS
    path = base / 'lessons.md'
    if not path.is_file():
        return []
    return [
        {"index": idx, "line": line}
        for idx, line in enumerate(path.read_text(encoding='utf-8', errors='replace').splitlines())
        if line.startswith('- ')
    ]


def retrieve_brief_guidance(agent: str, task_type: str, query: str, briefs_dir=None) -> str:
    """Contrastive retrieval (ExpeL-style): 1 closest accepted brief exemplar + up to 2 matching failure lessons."""
    from tabularium.learning.trials import overridden
    from tabularium.memory.fts_index import rank_documents
    base = Path(briefs_dir) if briefs_dir is not None else BRIEFS
    search_q = f"{agent} {task_type} {query}".strip()
    blocks = []

    raw_lessons = base / 'lessons.md'
    lessons_path = Path(overridden(raw_lessons) or raw_lessons)
    if lessons_path.is_file():
        l_docs = []
        for idx, line in enumerate(lessons_path.read_text(encoding='utf-8', errors='replace').splitlines()):
            if line.startswith('- ') and f" {agent} " in line:
                l_docs.append((idx, line))
        ranked_l = rank_documents(l_docs, search_q, limit=2)
        if ranked_l:
            picked = [dict(l_docs)[idx] for idx, _ in ranked_l]
            blocks.append("Past brief pitfalls to avoid:\n" + "\n".join(picked))

    acc_dir = base / 'accepted'
    if acc_dir.is_dir():
        a_docs = []
        for p in sorted(acc_dir.glob('*.md'))[-60:]:
            target_p = Path(overridden(p) or p)
            try:
                txt = target_p.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            if f"agent: {agent}" in txt:
                a_docs.append((p.name, txt[:1500]))
        ranked_a = rank_documents(a_docs, search_q, limit=1)
        if ranked_a:
            name = ranked_a[0][0]
            body = dict(a_docs)[name]
            snippet = "\n".join(body.splitlines()[:12])[:650]
            blocks.append(f"Closest accepted brief exemplar ({name}):\n{snippet}")

    return "\n\n".join(blocks)


def save_exemplar(row, kind='accepted'):
    """Store a scorecard row's brief as a worked example (accepted = first-pass, critical items all met)."""
    folder = BRIEFS / kind
    folder.mkdir(parents=True, exist_ok=True)
    request = json.loads(row.get('brief') or '{}')
    items = json.loads(row.get('items') or '[]')
    path = folder / f"{row['request_id']}.md"
    lines = [f"# {request.get('title', row['request_id'])}", '',
             f"agent: {row.get('agent')} | type: {row.get('task_type')} | budget {row.get('budget') or 0:,} | spent {row.get('spent') or 0:,} "
             f"| items met {row.get('items_met')}/{row.get('items_total')} | reworks {row.get('reworks') or 0}", '',
             '## Completion items', '']
    lines += [f"{n}. {'[critical] ' if it.get('critical') else ''}{'[early] ' if it.get('early') else ''}{it.get('item')} (check: {it.get('check')})"
              for n, it in enumerate(items, 1)]
    lines += ['', '## Sizing', '', json.dumps(request.get('sizing'), ensure_ascii=False), '', '## Brief', '', request.get('question', '')]
    if row.get('brief_lesson'):
        lines += ['', '## Lesson', '', row['brief_lesson']]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path
