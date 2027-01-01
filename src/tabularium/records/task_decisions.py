"""Durable decisions and evidence-backed task reporting, shared by every agent."""
import json
import sqlite3
import time
from pathlib import Path
from datetime import datetime
from tabularium.core.outcome import Failed
from tabularium.core import roster
from tabularium.records.worker_lease import busy
from tabularium.records import lifecycle, sqlite_db
TOOL = {
    "name": "task_decision",
    "description": "Persist a task's question BEFORE asking it; list unanswered decisions; answer using an exact user quote. When {owner}'s current message is the answer, give decision_id and the quote and leave source_id out; otherwise give source_id from search_conversations. A Telegram reply identifies a candidate question only. Record an answer only when his words actually resolve it; clarification and unrelated instructions leave it pending. Answer queues continuation atomically. Never substitute an assistant suggestion for the user's decision. For an exact action answering a worker's pending question, prepare with its decision_id, tool and inputs: this reuses that decision and requests exact approval. Prepare does not execute or approve anything, and it is never a way to ask approval for your own action: run that action; the runtime parks it by itself if it needs {owner}'s word. Parked actions are approved only by his own yes. When his answer approves an email address the question named, list it in recipients: that is his word for mailing it, so that email is not held for a second yes.",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["list", "ask", "answer", "prepare"]},
        "task_id": {"type": "integer"}, "question": {"type": "string"},
        "decision_id": {"type": "integer"}, "answer": {"type": "string"},
        "source_id": {"type": "integer"}, "quote": {"type": "string"},
        "recipients": {"type": "array", "items": {"type": "string"},
                       "description": "With answer: the email addresses his answer approves. Each must be in the question he was asked."},
        "tool": {"type": "string", "enum": ["send_email", "execute_command"]},
        "inputs": {"type": "object"}},
        "required": ["action"]},
}


RULING_SECONDS = 48 * 3600
LAPSED_SECONDS = 7 * 24 * 3600


def pending(store, chat, task=None, kind=None):
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        query = "SELECT decisions.*, (SELECT status FROM tasks WHERE tasks.id=decisions.task) AS task_state FROM decisions WHERE chat=? AND state='pending'"
        args = [chat]
        if task is not None:
            query += " AND task=?"
            args.append(int(task))
        if kind is not None:
            query += " AND kind=?"
            args.append(kind)
        rows = [dict(r) for r in db.execute(query + " ORDER BY id", args)]
    finally:
        db.close()
    return rows


def lapse(store, chat, before, keep=()):
    """A conversation question (task 0) lives until the owner's next message in the chat. When that message arrives
    and does not identify the question (a reply to it, or the dashboard's decision id), the question lapses: it
    leaves the per-turn evidence, stays in the record, and a later quoted answer still settles it. A task's question
    never lapses; the task waits on it. (2026-11-11: 99 pending conversation questions, 60 older than three days,
    rode every turn as 36,000 characters of evidence, most of them answered in the conversation long before.)"""
    keep = [int(k) for k in keep if k]
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        sql = ("UPDATE decisions SET state='lapsed',updated=? WHERE chat=? AND task=0 AND kind='question' "
               "AND state='pending' AND created<?")
        args = [time.time(), chat, float(before)]
        if keep:
            sql += " AND id NOT IN (" + ",".join("?" * len(keep)) + ")"
            args += keep
        changed = db.execute(sql, args).rowcount
        db.commit()
        return changed
    finally:
        db.close()


def lapsed(store, chat, since=None):
    """Conversation questions the owner has moved past without answering, newest last; `since` limits by creation."""
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute(
            "SELECT * FROM decisions WHERE chat=? AND task=0 AND kind='question' AND state='lapsed' AND created>? ORDER BY id",
            (chat, float(since or 0)))]
    finally:
        db.close()


def ask(store, chat, ident, question, said=False):
    """The pending decision that asks `question`, created when there is none. A task holds one open question.
    `said` marks a question that is already in a reply being delivered: the owner reads those words whatever is
    recorded, so the task's open question takes them (same decision, same messages bound to it). Asked through the
    tool, where nothing has been said yet, different words are refused and the agent can choose."""
    question = question.strip()
    if not question or len(question) > 6000:
        raise ValueError("A decision needs a nonempty question, at most 6000 characters.")
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT * FROM tasks WHERE id=? AND chat=?", (ident, chat)).fetchone()
        if ident and not task:
            raise ValueError("Task is missing.")
        if ident and task["status"] == "finished":
            raise ValueError(f"Task {ident} is finished. A question about it is a conversation question (task_id 0); "
                             "if it needs more work, reopen it first with background_task resume.")
        if ident and store.worker_attempt and (not task or task["attempt"] != store.worker_attempt):
            raise ValueError("Worker no longer owns this task.")
        query = "SELECT * FROM decisions WHERE task=? AND chat=? AND state='pending'"
        args = [ident, chat]
        if not ident:
            query += " AND kind='question' AND question=?"
            args.append(question)
        old = db.execute(query, args).fetchone()
        if old:
            if old["question"] != question:
                if not said or old["kind"] != "question":
                    # Never silently replace a question already shown to the user.
                    raise ValueError("This task already has a pending question; resolve it before asking another.")
                db.execute("UPDATE decisions SET question=?,updated=? WHERE id=?", (question, time.time(), old["id"]))
                db.commit()
                return dict(db.execute("SELECT * FROM decisions WHERE id=?", (old["id"],)).fetchone())
            return dict(old)
        now = time.time()
        key = db.execute("INSERT INTO decisions(task,chat,question,created,updated) VALUES (?,?,?,?,?)",
                         (ident, chat, question, now, now)).lastrowid
        if ident:
            # notified=1: the question is delivered by whoever asked it (the foreground reply that carries it, or
            # the worker's finish move, which resets the flag for the monitor to send result.txt). Leaving the
            # default 0 made the monitor re-send the task's OLD result each time the coordinator asked about it from the
            # foreground: "Portable Tiro is ready to use" went out three times on 2026-10-22 (19:41, 21:03, 21:04).
            lifecycle.move(db, ident, "ask", "needs_answer", "Waiting for decision #" + str(key), notified=1)
        db.commit()
        return dict(db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone())
    finally:
        db.close()


YES = {"yes", "y", "ok", "okay", "go", "好", "好的", "可以", "行", "同意", "确认", "执行", "是"}
NO = {"no", "n", "cancel", "stop", "不", "不要", "不行", "取消", "别", "算了"}


def verdict(text):
    """True for a plain yes, False for a plain no, None for anything else. Punctuation and case do not matter."""
    word = "".join(ch for ch in (text or "").strip().lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    return True if word in YES else False if word in NO else None


def park_action(store, chat, tool, inputs, question, decision_id=None, task=0):
    """Attach the exact action to its existing question; never guess the relationship."""
    now = time.time()
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    action = json.dumps({"tool": tool, "inputs": inputs}, ensure_ascii=False)
    try:
        db.execute("BEGIN IMMEDIATE")
        if decision_id:
            row = db.execute("SELECT * FROM decisions WHERE id=? AND chat=?", (decision_id, chat)).fetchone()
            if not row or row['state'] != 'pending':
                raise ValueError("The originating decision is not pending in this chat.")
            if row['kind'] == 'action':
                if row['action'] != action:
                    raise ValueError("This decision already has a different exact action awaiting approval.")
                return dict(row)
            task = row['task']
            if task:
                state = db.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()[0]
                if state in ('cancelled', 'cancelling', 'superseded', 'finished'):
                    raise ValueError("The task is no longer available for this action.")
            # Old question messages cannot authorize a newly specified exact action.
            db.execute("UPDATE decisions SET kind='action',action=?,message_ids='[]',updated=? WHERE id=?",
                       (action, now, decision_id))
            key = decision_id
        else:
            if task:
                raise ValueError("Create the task question first, then prepare its exact action by decision_id.")
            same = db.execute("SELECT id FROM decisions WHERE chat=? AND state='pending' AND kind='action' AND action=? "
                              "ORDER BY id DESC LIMIT 1", (chat, action)).fetchone()
            if same:                                            # asked again, never parked twice (2026-11-14: #486-#488)
                key = same[0]
            else:
                key = db.execute("INSERT INTO decisions(task,chat,question,created,updated,kind,action) "
                                 "VALUES (0,?,?,?,?,'action',?)", (chat, question, now, now, action)).lastrowid
        db.commit()
        return dict(db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone())
    finally:
        db.close()


def bind_messages(store, decision, message_ids):
    """Record the Telegram messages that asked decision `decision`; a reply to any of them identifies it as a candidate."""
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        row = db.execute("SELECT message_ids FROM decisions WHERE id=?", (int(decision),)).fetchone()
        if row is None:
            return
        ids = json.loads(row[0] or "[]") + [int(m) for m in message_ids]
        db.execute("UPDATE decisions SET message_ids=? WHERE id=?", (json.dumps(ids), int(decision)))
        db.commit()
    finally:
        db.close()


def by_message(store, chat, message_id):
    """The decision that Telegram message `message_id` asked, pending or lapsed, or None."""
    for row in pending(store, chat) + lapsed(store, chat):
        if int(message_id) in json.loads(row.get("message_ids") or "[]"):
            return row
    return None


def approved_recipients(store, chat):
    """The addresses the owner approved in this chat through a decision: the recipients of an exact email he said yes
    to, and an address a question named that his answer approved (answer_record). Either is his word for it."""
    from tabularium.tools.agentmail import addresses
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        rows = db.execute("SELECT action FROM decisions WHERE chat=? AND kind='action' AND state='answered' "
                          "AND json_extract(action,'$.tool')='send_email'", (chat,)).fetchall()
        named = db.execute("SELECT action FROM decisions WHERE chat=? AND kind='question' AND state IN ('answered','delivered') "
                           "AND json_extract(action,'$.recipients') IS NOT NULL", (chat,)).fetchall()
    finally:
        db.close()
    sent = [json.loads(row[0])["inputs"] for row in rows]
    return ({a.lower() for inputs in sent for a in addresses(inputs.get("to")) + addresses(inputs.get("cc"))}
            | {a for row in named for a in json.loads(row[0])["recipients"]})


def settle_action(store, chat, decision, approved, source, outcome=""):
    """Claim approval once before execution. An interrupted claim has an unknown outcome, never an automatic retry."""
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT task FROM decisions WHERE id=? AND chat=? AND state='pending' AND kind='action'",
                         (decision, chat)).fetchone()
        if not row:
            return False
        if row[0]:
            state = db.execute("SELECT status FROM tasks WHERE id=?", (row[0],)).fetchone()
            if not state or state[0] in ('cancelled', 'cancelling', 'superseded', 'finished'):
                db.execute("UPDATE decisions SET state='declined',answer='Task ended; action not executed.',updated=? WHERE id=?",
                           (time.time(), decision))
                db.commit()
                return False
        changed = db.execute("UPDATE decisions SET state=?,answer=?,source=?,updated=? WHERE id=? AND chat=? "
                             "AND state='pending' AND kind='action'",
                             ("answered" if approved else "declined", "Outcome unknown until execution is recorded." if approved else "Declined; not executed.",
                              source, time.time(), int(decision), chat)).rowcount
        if changed and approved and row[0]:
            lifecycle.move(db, row[0], 'stop', 'needs_attention',
                           'Approved action claimed; outcome unknown until recorded', notified=1)
        db.commit()
        return bool(changed)
    finally:
        db.close()


def finish_action(store, chat, decision, outcome):
    """Save the tool outcome and queue the original task in the same transaction."""
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM decisions WHERE id=? AND chat=? AND kind='action'", (decision, chat)).fetchone()
        if not row or row['state'] not in ('answered', 'declined'):
            raise ValueError("Action has no recorded approval or refusal.")
        action = json.loads(row['action'])
        if 'result' in action:
            return
        action['result'] = str(outcome)
        db.execute("UPDATE decisions SET answer=?,action=?,updated=? WHERE id=?",
                   (str(outcome), json.dumps(action, ensure_ascii=False), time.time(), decision))
        task = db.execute("SELECT status FROM tasks WHERE id=?", (row['task'],)).fetchone()
        if task and task[0] not in ('cancelled', 'cancelling', 'superseded', 'finished'):
            control = db.execute("INSERT INTO controls(task,text,origin) VALUES (?,?,'runtime')", (row['task'],
                f"Decision #{decision}: {row['question']}\nRecorded action outcome: {outcome}\n"
                "Use this result; do not repeat the action. Continue the original task from its saved evidence.")).lastrowid
            db.execute("UPDATE decisions SET control=? WHERE id=?", (control, decision))
            state = lifecycle.WAITING if task[0] == lifecycle.WAITING else 'queued'
            lifecycle.move(db, row['task'], 'answer', state, 'Action outcome recorded; continuation queued')
        db.commit()
    finally:
        db.close()


def answer_from_current(agent, chat, decision, answer, quote, recipients=()):
    """Answer a decision from the message the owner sent in this turn: no archive search, the quote is checked against
    that message itself."""
    inbox = agent._inbox
    message_id = inbox.answering() if hasattr(inbox, "answering") else None
    if not message_id:
        raise ValueError(f"No current message from {roster.owner()} in this turn; give source_id from search_conversations.")
    with inbox.db() as db:
        row = db.execute("SELECT payload FROM jobs WHERE chat=? AND message=?", (chat, message_id)).fetchone()
    text = ""
    if row:
        raw = json.loads(row[0])
        text = raw.get("text") or raw.get("caption") or ""
    if not quote.strip() or quote not in text:
        raise ValueError(f"The quote is not in {roster.owner()}'s current message.")
    return answer_record(agent._background, chat, decision, answer,
                         json.dumps({"message_id": message_id, "quote": quote}, ensure_ascii=False), recipients)


def genuine_source(store, chat, source):
    """The owner's own words reach the archive two ways: the chat's conversation file, and the inbox queue for a message
    that arrived while the agent was busy (2026-10-20: his 18:24 answer sat in inbox.sqlite3 and was refused as a
    quote). Both are his. A worker's copy under task_state/background is a brief, not his message."""
    base = source.split("#", 1)[0]
    try:
        path = Path(base).resolve()
    except OSError:
        return False
    if path == (store.agent_dir / f"conversation_{chat}.json").resolve():
        return True
    return path == (store.agent_dir / "task_state" / "inbox.sqlite3").resolve() and "#job=" in source


def answer_user(store, chat, decision, answer, source_id, quote, recipients=()):
    path = store.agent_dir / "task_state/conversation_recall.sqlite3"
    db = sqlite_db.connect(path, readonly=True, row_factory=None)
    try:
        row = db.execute("SELECT speaker,text,source,said_at FROM messages WHERE id=? AND chat=?",
                         (int(source_id), str(chat))).fetchone()
    finally:
        db.close()
    if not quote.strip() or not row or row[0] != "user" or quote not in row[1]:
        raise ValueError("Exact user quote not found in this chat.")
    if not genuine_source(store, chat, row[2]):
        raise ValueError("The quote must come from the user's conversation, not a worker brief or synthetic context.")
    ledger = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        decision_row = ledger.execute("SELECT created FROM decisions WHERE id=? AND chat=?", (decision, chat)).fetchone()
    finally:
        ledger.close()
    if decision_row:
        if not row[3] or datetime.fromisoformat(row[3]).timestamp() + 60 < decision_row[0]:
            raise ValueError("The quoted answer predates this decision.")
    return answer_record(store, chat, decision, answer, json.dumps(
        {"source_id": source_id, "quote": quote}, ensure_ascii=False), recipients)


def answer_record(store, chat, decision, answer, source, recipients=()):
    settled = _settle(store, chat, decision, answer, source, recipients)
    if settled.get("kind") == "question" and str(source).startswith("{") and store.role.learns:
        from tabularium.memory import taste
        from tabularium.memory.conversation_recall import ConversationRecall
        try:
            taste.record_choice(store.agent_dir, ConversationRecall(store.agent_dir), settled)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            print(f"[decision {decision}] choice unavailable ({type(exc).__name__})")
    return settled


def _settle(store, chat, decision, answer, source, recipients):
    """One commit: resolution + durable control + runnable state. Caller verifies authority.
    `recipients` are the email addresses his answer approves. Only an address the question itself named can be one:
    he was shown it and answered. They are kept on the decision and read by approved_recipients, so the email gate
    does not ask him a second time about an address he has just confirmed (2026-12-20, the Kindle address)."""
    if not answer.strip():
        raise ValueError("Supply the answer.")
    approved = sorted({str(a).strip().lower() for a in recipients or () if str(a).strip()})
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM decisions WHERE id=? AND chat=?", (decision, chat)).fetchone()
        if not row:
            raise ValueError("Unknown decision in this chat.")
        if row["state"] in ("answered", "delivered") and row["answer"] == answer and row["source"] == source:
            return dict(row)
        if row["state"] != "pending" and not (row["task"] == 0 and row["state"] == "lapsed"):
            raise ValueError("Decision is no longer pending.")
        if row["kind"] == "action":
            raise ValueError(f"A parked action runs only on {roster.owner()}'s own yes to it, not through task_decision.")
        absent = [a for a in approved if a not in row["question"].lower()]
        if absent:
            raise ValueError("Not in the question he was asked: " + ", ".join(absent) + ". An address he was not shown "
                             "is not approved by his answer; send the email and the runtime asks him about it.")
        if approved:
            db.execute("UPDATE decisions SET action=? WHERE id=?", (json.dumps({"recipients": approved}), decision))
        task = db.execute("SELECT status FROM tasks WHERE id=?", (row["task"],)).fetchone()
        if row["task"] == 0:
            db.execute("UPDATE decisions SET state='answered',answer=?,source=?,updated=? WHERE id=?",
                       (answer, source, time.time(), decision))
            db.commit()
            return dict(db.execute("SELECT * FROM decisions WHERE id=?", (decision,)).fetchone())
        if task[0] in ("cancelled", "cancelling", "superseded"):
            raise ValueError("Task was cancelled or superseded.")
        control = db.execute("INSERT INTO controls(task,text) VALUES (?,?)",
            (row["task"], f"Decision #{decision} answered.\nQuestion: {row['question']}\nAnswer: {answer}\n"
             f"Source: {source}\nContinue from saved evidence; clear the resolved checkpoint blocker.")).lastrowid
        now = time.time()
        db.execute("UPDATE decisions SET state='answered',answer=?,source=?,control=?,updated=? WHERE id=?",
                   (answer, source, control, now, decision))
        # An owner that is still exiting keeps its lease. launch_next cannot start a duplicate.
        if task[0] == lifecycle.WAITING:
            lifecycle.move(db, row["task"], "answer", lifecycle.WAITING, "Decision answered; still waiting on the delegate")
        else:
            lifecycle.move(db, row["task"], "answer", "queued", "Decision answered; continuation queued")
        db.execute("DELETE FROM worker_failures WHERE task=?", (row["task"],))
        db.commit()
        settled = dict(db.execute("SELECT * FROM decisions WHERE id=?", (decision,)).fetchone())
    finally:
        db.close()
    _settle_owner_tier_worktree(store, settled)
    return settled


def _settle_owner_tier_worktree(store, decision_row):
    import re
    m = re.match(r"^Request (\S+) is accepted by " + re.escape(roster.called("coordinator")) + r" and is owner tier\b", str(decision_row.get("question") or ""))
    if not m or not decision_row.get("task"):
        return
    from tabularium.records import verification, worktree
    resolved = verification.delegate(store, int(decision_row["task"]), m.group(1))
    if not resolved:
        return
    ans = str(decision_row.get("answer") or "").strip().lower()
    if ans in ("yes", "y", "ok", "apply", "apply it", "merge", "merge it", "好", "行", "可以", "同意"):
        worktree.merge_task(*resolved)
    elif ans in ("no", "n", "drop", "drop it", "reject", "cancel", "不要", "不", "算了"):
        worktree.discard_task(*resolved)


def record_only(request, context):
    """The runtime's own records (a skill trial, an evaluation rerun, a correction diagnosis, a method review): saved,
    never judged as finished work, so they carry no completion contract. Every other task is judged against the
    contract it is born with (2026-11-20: a hand-off's receiving task was born with none and could never finish)."""
    from tabularium.learning.corrections import is_diagnosis
    return bool(context.get("trial") or context.get("eval") or is_diagnosis(request))


def completion_evidence(store, ident, result, context, checkpoint):
    """One evidence decision. A record-only run ending is not a claim that its work passed."""
    from tabularium.records import verification
    from tabularium.learning import regression
    task = store.get(ident)
    reasons, items = [], []
    benchmark = (context.get("eval") or {}).get("benchmark")
    if record_only(task["request"], context) and not benchmark:
        docket_key = context.get("docket")
        if docket_key:
            from tabularium.learning import dockets as _dockets, learning as _learning
            try:
                doc = _dockets.read(store.agent_dir, task["chat"], docket_key)
                has_prop = any(
                    set(_dockets.members_of(doc)) & set(d.get("explains") or [k])
                    for k, d in _learning._lessons(store.agent_dir, task["chat"], ("proposed", "applied", "verified"))
                )
                if doc.get("status") != "closed" and (doc.get("unreviewed") or doc.get("members")) and not has_prop:
                    return dict(
                        passed=False,
                        verdict="unverified",
                        reasons=[
                            f"Method review {docket_key} has no proposal or closure for its observations (members={doc.get('members')}, unreviewed={doc.get('unreviewed')}): "
                            f"confirm common-cause members with lesson(action='group', docket='{docket_key}', ...) and propose "
                            f"one skill edit via lesson(action='propose', ...), or exclude unrelated observations with lesson(action='ungroup', ...)."
                        ],
                        items=[],
                    )
            except ValueError:
                pass
        return dict(passed=False, verdict="recorded", reasons=["Record saved; not verified task completion."], items=[])
    if getattr(result, "task_outcome", "none") != "completed" or not getattr(result, "complete", False):
        reasons.append("The worker did not declare a complete result.")
    if (getattr(result, "question", "") and getattr(result, "task_outcome", "none") != "completed") or checkpoint.get("blocker"):
        reasons.append("An unresolved question or checkpoint blocker remains.")
    if benchmark:
        try:
            regression.bound_case(store.agent_dir, context)
        except ValueError as exc:
            reasons.append(str(exc))
    else:
        # No bookkeeping test here (2026-10-24, the owner: [quote removed]): whether every instruction carries a
        # declared requirement is guidance in the worker's context, never evidence that work is incomplete. The
        # runtime's own resume note (control 235 on task 348) was counted as an uncovered instruction.
        requirements, _ = verification.contract(store, ident)
        try:
            verification.validate_items(requirements)
            # A requirement without a declared check is the owner's to judge by reading; it never blocks finishing
            # (2026-10-24). A declared check must have passed on the current file.
            items = [dict(id=n, item=it["item"], status="judgment" if verification.is_judgment(it)
                          else verification.status(store, ident, "", n))
                     for n, it in enumerate(requirements, 1)]
            for it in items:
                if it["status"] not in ("passed", "judgment"):
                    reasons.append(f"Check {it['status']}: {it['item']}.")
        except (ValueError, TypeError, KeyError) as exc:
            reasons.append("Completion requirements unavailable: " + str(exc))
    # The same delivery-bound acceptance decision is used here and at review. A reviewed hand-off is closed: what the
    # delegate left unmet is a gap the worker reports in its result, never a reason the task cannot end (2026-11-28:
    # tasks 1038, 716, 989 and 421 delivered their results and stayed open for good, because a review with a gap
    # left the hand-off looking unread, and the rework cap itself told the worker to accept with gaps).
    gaps = []
    for delegation in store.delegations(ident):
        if delegation['status'] == 'cancelled':
            continue
        request = delegation['request_id']
        try:
            _, _, unmet = verification.acceptance(store, ident, request)
            if unmet and delegation['status'] == 'read':
                gaps.append(f"{request}: items {unmet} not met")
            elif unmet:
                reasons.append(f"Delegated requirements not accepted ({request}): {unmet}.")
        except (ValueError, TypeError, KeyError, OSError) as exc:
            reasons.append(f"Dependency {request}: {exc}")
    # Benchmark generation is recorded here; its independent evaluator owns artifact and subjective grading.
    # The reviewer's receipt for exactly this result (delivery_review): a disproved point is a reason like a failed check.
    from tabularium.records import delivery_review
    review = delivery_review.current(store, ident, result) if not reasons and not benchmark else None
    if delivery_review.reason(review):
        reasons.append(delivery_review.reason(review))
    verdict = ("recorded" if benchmark else "passed") if not reasons else "unverified"
    return dict(passed=not reasons and not benchmark, verdict=verdict, reasons=reasons, items=items, gaps=gaps,
                review=delivery_review.summary(review))


def finish(store, ident, result, *, commit=True, notes=None):
    """One decision, previewed before the final reply and rechecked when committing task state. `notes` are the
    runtime's own bookkeeping for the dashboard's task segment (route, the delegate's account, a repeated lesson):
    they never join the text the owner receives (2026-10-26 and 2026-10-31, the owner on COST and [Route] lines)."""
    folder = store.directory(ident)
    errors = []
    values = []
    for name in ("context.json", "checkpoint.json"):
        path = folder / name
        try:
            value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(value, dict):
                raise ValueError("Expected an object")
        except (OSError, ValueError) as exc:
            value = {}
            errors.append(f"Unreadable {name}: {type(exc).__name__}")
        values.append(value)
    context, checkpoint = values
    task = store.get(ident)
    isolated = record_only(task["request"], context)
    if store.worker_attempt and task['attempt'] != store.worker_attempt:
        raise ValueError("Worker no longer owns this task.")
    decision = 0
    if commit and not isolated and task['status'] not in ('cancelled', 'cancelling', 'superseded', 'finished', 'queued'):
        # A completed assignment may propose new work; its question must not reopen this assignment.
        question = getattr(result, 'question', '')
        if question:
            owner = 0 if getattr(result, 'task_outcome', 'none') == 'completed' else ident
            decision = declare_question(store, task['chat'], result, owner)
        elif getattr(result, 'task_outcome', 'none') == 'waiting':
            question = store.legacy_question(ident)
            if question:
                decision = store.ask(task['chat'], ident, question)['id']
    # One inexpensive dependency refresh, never another model turn or a polling loop.
    if commit and store.unread_delegations(ident):
        store.refresh_delegations(ident)
    from tabularium.records import verification
    try:
        verification.saved_items(store, ident)
        for dependency in store.delegations(ident):
            verification.saved_items(store, ident, dependency["request_id"])
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        errors.append("Requirement contract unavailable: " + str(exc))
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE" if commit else "BEGIN")
        task = db.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone()
        if store.worker_attempt and task["attempt"] != store.worker_attempt:
            raise ValueError("Worker no longer owns this task.")
        if not commit and task["status"] != "running":
            return dict(state=task["status"], reasons=[])
        if task["status"] in ("cancelled", "superseded"):
            return task["status"]
        if task["status"] == "cancelling":
            lifecycle.move(db, ident, "cancel", "cancelled", "Worker returned after cancellation")
            db.commit()
            return "cancelled"
        evidence = (dict(passed=False, verdict="unverified", reasons=[], items=[]) if errors
                    else completion_evidence(store, ident, result, context, checkpoint))
        evidence["reasons"].extend(errors)
        pending = list(db.execute("SELECT request_id,status FROM delegations WHERE task=? AND status NOT IN ('read','cancelled')", (ident,)))
        decisions = db.execute("SELECT 1 FROM decisions WHERE task=? AND state='pending'", (ident,)).fetchone()
        controls = db.execute("SELECT 1 FROM controls WHERE task=? AND applied=0", (ident,)).fetchone()
        # Who acts next (2026-11-28). Every ending names one: the worker again, a delegate, the owner, or nobody because
        # the work is done. Until today an ending this table did not name fell into needs_attention, which nobody
        # owns and nothing wakes: 21 of the coordinator's tasks sat there, 12 of them with a hand-off, and on
        # 2026-11-28 a study stood still for three hours because the librarian returned a minute before its worker paused,
        # while the same return a minute later would have woken it (poll_waiting).
        state = "finished" if not errors and (evidence["passed"] or evidence["verdict"] == "recorded") else "needs_attention"
        in_flight = [d for d in pending if d["status"] in ("submitted", "staged")]
        raw_wait_pids = [int(p) for p in ((checkpoint or {}).get("wait_for_pids") or []) if int(p) > 0]
        waiting_pids = store._live_watches(checkpoint) if raw_wait_pids else []
        delegated = store.for_caller(ident, context, db)
        if decisions:
            state = "needs_attention" if isolated else "needs_answer"
            evidence["reasons"].append("An unanswered decision remains.")
        elif controls:
            # The instruction waits for the worker, so the worker goes next.
            state = "queued"
            evidence["reasons"].append("New instructions have not been delivered to the worker.")
        elif in_flight:
            state = lifecycle.WAITING
            evidence["reasons"].append("Unaccepted dependencies: " + ", ".join(d["request_id"] for d in pending))
        elif waiting_pids:
            state = lifecycle.WAITING
            evidence["reasons"].append("Waiting on local process(es): " + ", ".join(str(p) for p in waiting_pids))
        elif raw_wait_pids and state != "finished":
            # Fast-exit race: watched PID(s) finished before finish() checked them; queue immediate continuation.
            if commit:
                cp_path = folder / "checkpoint.json"
                cp_copy = dict(checkpoint or {})
                cp_copy["wait_for_pids"] = []
                from tabularium.core.agent_runtime import atomic_json
                atomic_json(cp_path, cp_copy)
                steer_msg = (f"Watched local process(es) {', '.join(str(p) for p in raw_wait_pids)} have exited. "
                             "Inspect their saved output/logs and continue.")
                db.execute("INSERT INTO controls(task,text,origin) VALUES (?,?,'runtime')", (ident, steer_msg))
            state = "queued"
            evidence["reasons"].append("Watched local process(es) already exited; immediate resume queued.")
        elif pending:
            # Returned and not reviewed: the worker reads it next, told once per delivery, as poll_waiting tells it.
            steers = [text for text in (store.return_steer(ident, d["request_id"]) for d in pending)
                      if not db.execute("SELECT 1 FROM controls WHERE task=? AND text=?", (ident, text)).fetchone()]
            if commit and steers:
                db.executemany("INSERT INTO controls(task,text,origin) VALUES (?,?,'runtime')", [(ident, text) for text in steers])
                state = "queued"
            else:
                state = "needs_attention"
            evidence["reasons"].append("Unaccepted dependencies: " + ", ".join(d["request_id"] for d in pending))
        # A worker that ends short of its brief with nobody else to act rests in needs_attention, and its own message
        # says where the work stands. Until 2026-12-21 the runtime added a question of its own here ("I stopped before
        # this was finished... carry on, or drop it?"): twelve times in three weeks, six never answered, five answered
        # "carry on", and on 2026-12-21 asked again 18 minutes after his "do not ask again", under a result that
        # already said the rest waited for his verdict on the dashboard. What a worker needs from him it asks itself
        # (unasked_feedback, before it ends); a question with nothing in it is not asked for it.
        evidence.update(state=state, checked_at=time.time(), decision_id=decision)
        if state != "finished" or errors:
            evidence.update(passed=False, verdict="unverified")
        if not commit:
            return evidence
        evidence.update(notes or {})
        operation = "park" if state == lifecycle.WAITING else "finish"
        lifecycle.move(db, ident, operation, state, "Completion: " + state + "; " + "; ".join(evidence["reasons"]),
                       notified=1 if state in (lifecycle.WAITING, "queued") else 0, data=evidence)
        db.commit()
        return state
    finally:
        db.close()


UNASKED = ("You are ending this task short of its brief without a question, and nobody else is working on it. "
           "Which is it? (1) Someone must decide something before you can go on: put that exact decision and its options "
           "in `question`. (2) The rest waits on something already in someone's hands: say what and where in the reply, "
           "and end as you are. (3) Neither: nothing stops you, so do the remaining work now instead of reporting it. "
           "An earlier instruction to carry on still stands. This is runtime feedback, not a message from {owner}.")


def completion_feedback(agent, chat, result):
    """Give a repairable final draft its existing completion evidence while tools are still available."""
    from tabularium.core.reply_envelope import retry_note
    if not agent.BACKGROUND_TASK_ID or not getattr(result, 'complete', False):
        return None
    store, ident = agent._background, int(agent.BACKGROUND_TASK_ID)
    seen = agent._completion_feedback.setdefault(chat, [])
    from tabularium.records import delivery_review
    review = delivery_review.reviewed(store, ident)
    if review:
        delivery_review.set_aside(store, ident, len(seen))      # a receipt from before the last repair turn proves nothing now
    decision = finish(store, ident, result, commit=False)
    if review and decision['state'] == 'finished':
        # Everything the worker can show for itself is in order, so the result is about to go out: someone who did
        # not do the work reads it first (2026-12-30). What that reader disproves returns below as evidence.
        if delivery_review.ensure(agent, ident, result, len(seen)):
            decision = finish(store, ident, result, commit=False)
    if decision['state'] != 'needs_attention' or not decision['reasons']:
        return None
    if getattr(result, 'task_outcome', 'none') in ('blocked', 'waiting'):
        # Once: a worker that stops and asks nothing says which of three things it means, or goes on. The runtime
        # used to ask the owner for it, in words that told him nothing (finish).
        if getattr(result, 'question', '') or UNASKED in seen:
            return None
        seen.append(UNASKED)
        return retry_note(agent, 'completion', result, roster.fill(UNASKED))
    reasons = tuple(decision['reasons'])
    # Two repair turns at most; repeating the same failure is not progress. Kept across session limits.
    if reasons in seen or len(seen) >= 2:
        return None
    seen.append(reasons)
    return retry_note(agent, 'completion', result,
                      'Completion evidence: ' + '; '.join(reasons) +
                      '\nRepair these specific gaps using the existing artifacts and tools. Preserve valid proof; '
                      'do not repeat completed actions. If work is complete, declare task_outcome=completed. '
                      'If a real blocker prevents repair, record it and declare blocked or ask the needed question. '
                      'These diagnostics are runtime feedback, not a message from ' + roster.owner() + '.')


def live(store, chat, ident):
    task = store.get(ident)
    if task["chat"] != chat:
        raise ValueError("Task belongs to another chat.")
    folder = store.directory(ident)
    held = busy(folder / "worker.lock")
    try:
        health = json.loads((folder / "task_state/health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        health = {}
    # Lease alone says "owned", not "making progress". A bounded, current heartbeat is required.
    deadline = health.get("deadline") or 0
    healthy = held and health.get("pid") == task.get("pid") and float(deadline) >= time.time()
    state = task["status"]
    decision_pending = bool(store.decisions(chat, ident))
    if decision_pending:
        actual = ('running' if healthy else 'stopped') if held else 'waiting'
    elif state == "running" and healthy:
        actual = "running"
    elif state in ("queued", "starting"):
        actual = "queued"
    elif state in ("needs_answer", "waiting_on_delegate"):
        actual = "waiting"
    elif state == "finished":
        actual = "finished"
    else:
        actual = "stopped"
    return {"task_id": ident, "label": store.label(task), "state": actual, "recorded_state": state, "worker_owned": held,
            "heartbeat_current": bool(healthy), "pause_pending": decision_pending and held, "checked_at": time.time()}


def context(store, chat, task=None):
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    db.row_factory = sqlite3.Row
    try:
        # a worker sees its own task whatever its state; the foreground sees what is in motion, waits on the owner,
        # or stopped since his last message (lifecycle.set_aside)
        raw_rows = list(db.execute(
            "SELECT id, status, updated FROM tasks WHERE chat=? AND status NOT IN ('finished','cancelled','superseded') "
            "AND (id=? OR (? IS NULL AND set_aside IS NULL)) ORDER BY id", (chat, task, task)))
        aside = 0 if task is not None else db.execute(
            "SELECT count(*) FROM tasks WHERE chat=? AND set_aside IS NOT NULL", (chat,)).fetchone()[0]
        outcomes = [dict(r) for r in db.execute(
            "SELECT id,task,question,state,answer FROM decisions WHERE chat=? AND kind='action' AND state<>'pending' "
            "AND (? IS NULL OR task=?) ORDER BY updated DESC LIMIT 6", (chat, task, task))]
        # The owner's recent answers to this chat's questions, whichever turn or worker asked them: a ruling binds every
        # later question, so no one offers again what he refused (2026-11-08: the same "delete the left piece"
        # option came back four times in one morning, from the foreground and from a worker that never saw his no).
        rulings = [dict(id=r['id'], question=r['question'][:300], answer=r['answer'][:300]) for r in db.execute(
            "SELECT id,question,answer FROM decisions WHERE chat=? AND kind='question' AND state<>'pending' "
            "AND answer IS NOT NULL AND answer<>'' AND updated>? ORDER BY updated DESC LIMIT 12",
            (chat, time.time() - RULING_SECONDS))]
        recent_delegations = []
        if task is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='delegations'").fetchone():
            for r in db.execute(
                "SELECT d.request_id, d.agent, d.purpose, d.status, d.task, d.updated, t.status AS owner_status "
                "FROM delegations d JOIN tasks t ON t.id=d.task "
                "WHERE t.chat=? AND d.updated>? ORDER BY d.updated DESC LIMIT 8",
                (chat, time.time() - RULING_SECONDS),
            ):
                recent_delegations.append({
                    "request_id": r["request_id"],
                    "agent": r["agent"],
                    "purpose": (r["purpose"] or "")[:160],
                    "status": r["status"],
                    "owner_task": r["task"],
                    "owner_status": r["owner_status"],
                    "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"] or 0)),
                })
    finally:
        db.close()
    decisions = store.decisions(chat, task)
    if task is not None:
        ids = [r["id"] for r in raw_rows]
    else:
        decision_tasks = {int(d["task"]) for d in decisions if d.get("task")}
        recent_cutoff = time.time() - RULING_SECONDS
        ids = []
        for r in raw_rows:
            tid = int(r["id"])
            ctx = store.task_context(tid)
            if ctx.get("trial") or ctx.get("eval"):
                continue
            upd = float(r["updated"] or 0)
            if r["status"] in lifecycle.IN_FLIGHT or tid in decision_tasks or upd <= 0 or upd >= recent_cutoff:
                ids.append(tid)
            else:
                aside += 1
    unanswered = len(lapsed(store, chat, since=time.time() - LAPSED_SECONDS)) if task is None else 0
    if not ids and not decisions and not outcomes and not rulings and not unanswered and not aside and not recent_delegations:
        return ""
    for outcome in outcomes:
        outcome['answer'] = outcome['answer'][:1500] if outcome['answer'] else 'Outcome unknown.'
    evidence = {"tasks": [store.live(chat, i) for i in ids], "pending_decisions": decisions}
    if recent_delegations:
        evidence['recent_delegations'] = recent_delegations
    if outcomes:
        evidence['action_outcomes'] = outcomes
    if rulings:
        evidence['owner_rulings'] = {'note': roster.owner() + "'s answers in this chat over the last two days, newest first. They bind "
                                             "every later question here and in every worker: never offer again what he refused.",
                                     'answers': rulings}
    if unanswered:
        evidence['questions_not_answered'] = {'count': unanswered, 'note': "Conversation questions of the last week that " + roster.owner() + " "
                                              "moved past without answering; not shown here (task_decision list has them). "
                                              "Ask one again only when its matter is live, never as a reminder."}
    if aside:
        evidence['tasks_set_aside'] = {'count': aside, 'note': "Stopped tasks " + roster.owner() + " has moved past; not shown here "
                                       "(background_task status lists them). Resume one only when he asks for that work."}
    return "[Live task evidence; historical assistant claims are not current status]\n" + json.dumps(evidence, ensure_ascii=False)


def execute(agent, chat, inputs):
    try:
        action = inputs["action"]
        store = agent._background
        if action == "list":
            result = store.decisions(chat) + lapsed(store, chat, since=time.time() - LAPSED_SECONDS)
        elif action == "ask":
            ident = int(inputs.get("task_id") or agent.BACKGROUND_TASK_ID or 0)
            if agent.BACKGROUND_TASK_ID and ident != int(agent.BACKGROUND_TASK_ID):
                raise ValueError("A worker can only ask about its own task.")
            result = store.ask(chat, ident, inputs["question"])
        elif action == "prepare":
            if agent.BACKGROUND_TASK_ID:
                raise ValueError("The foreground prepares exact actions against the worker's decision_id.")
            tool, values = inputs["tool"], inputs["inputs"]
            decision_id = int(inputs.get("decision_id") or 0)
            if not decision_id:
                # 2026-11-13: the coordinator parked a read-only command this way and told the owner the system had held it.
                raise ValueError("Prepare attaches an exact action to a worker's pending question. An action of your own "
                                 f"is run, not prepared: the runtime parks it by itself if it needs {roster.owner()}'s word.")
            schemas = {(t.get('function') or t)['name']: (t.get('function') or t)
                       for t in agent.available_tools('anthropic')}
            if tool not in ('send_email', 'execute_command') or tool not in schemas:
                raise ValueError("This agent cannot prepare that tool.")
            schema = schemas[tool]['input_schema']
            if not isinstance(values, dict) or set(values) - set(schema.get('properties', {})):
                raise ValueError("Unknown action inputs.")
            if any(k not in values for k in schema.get('required', [])):
                raise ValueError("Missing required action inputs.")
            question = next((d["question"] for d in store.decisions(chat) if d["id"] == decision_id), "")
            summary = (f"`{values.get('command', '')[:600]}`" if tool == "execute_command"
                       else f"to {values.get('to', '')}: {values.get('subject', '')}")
            return agent._park(chat, tool, values, f"{question[:300]}\n\nThe exact {'command' if tool == 'execute_command' else 'email'}:\n{summary}",
                               decision_id=decision_id)
        elif action == "answer":
            if agent.BACKGROUND_TASK_ID:
                raise ValueError("The foreground agent records user answers.")
            named = inputs.get("recipients") or ()
            if inputs.get("source_id"):
                result = answer_user(store, chat, inputs["decision_id"], inputs["answer"], inputs["source_id"], inputs["quote"], named)
            else:
                result = answer_from_current(agent, chat, inputs["decision_id"], inputs["answer"], inputs["quote"], named)
        else:
            raise ValueError("Use list, ask, answer or prepare.")
        return json.dumps(result, ensure_ascii=False)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        return Failed("Decision not changed: " + str(exc))


def _log_mismatch(agent, mismatches):
    """A reply whose task statuses disagree with the records is logged, not annotated. Until 2026-10-20 22:09 a
    line like "（状态更正：任务 241 在等您决定）" was appended to the owner's chat: internal task numbers, from records that
    were themselves stale (decision 10 was old and the coordinator was right), stuck even onto the coordinator's apology for them. The
    records are attached to every turn before the agent writes; after it writes, a disagreement is evidence for
    the logs and the trace, never text in his chat."""
    label = "unchecked" if mismatches is None else ";".join(f"{r.get('task_id')}:{r.get('state')}" for r in mismatches)
    print(f"[status audit] reply disagrees with task records: {label}")
    inbox = getattr(agent, "_inbox", None)
    if inbox is not None and hasattr(inbox, "record_event"):
        inbox.record_event("status_mismatch", model=label, role="foreground")


def declaration_error(store, chat, result, task):
    """Why the reply's declared decision cannot be bound, or None. A pure check: the turn loop bounces the draft on
    it once, and verify_reply falls back to a new question instead of ending the turn (2026-10-27 23:27, the
    refusal text reached the owner as "Task stopped")."""
    decision = int(getattr(result, 'decision_id', 0))
    if not decision:
        return None
    if not getattr(result, 'question', ''):
        return "A decision binding must declare the question it asks."
    row = next((d for d in store.decisions(chat) if d['id'] == decision), None)
    if not row or row['task'] != task:
        return "Declared decision is not pending for this chat and task."
    if row['question'] != result.question:
        return "Declared decision asks a different question; use its exact question or create a new decision."
    return None


DECISION_NOTE = ("[System: {error} Set decision_id to the pending decision whose question you repeat word for word, "
                 "or decision_id 0 for a new question.]")


def declare_question(store, chat, result, task):
    """Bind only the declared decision, or create this exact new question. Never infer from task status."""
    error = declaration_error(store, chat, result, task)
    if error:
        raise ValueError(error)
    decision = int(getattr(result, 'decision_id', 0))
    row = next(d for d in store.decisions(chat) if d['id'] == decision) if decision else store.ask(chat, task, result.question, said=True)
    result.decision_id = row['id']
    return row['id']


def verify_reply(agent, messages, chat, result):
    """Record the reply's declared question as a decision, and log any declared status that the task records
    contradict. Status itself comes from the records (live_context is attached to every turn before the agent
    writes); since 2026-10-21 no second model reads the reply to guess at its claims (Codex review item 3)."""
    claims = list(getattr(result, "status_claims", []))
    if not agent.BACKGROUND_TASK_ID and (getattr(result, "question", "") or getattr(result, "decision_id", 0)):
        task = int(getattr(result, 'decision_task_id', 0))
        error = declaration_error(agent._background, chat, result, task)
        if error:
            # The draft was already bounced once in the turn loop; a wrong declaration is recorded, never a crash.
            print(f"[decision] declared decision_id {getattr(result, 'decision_id', 0)} dropped: {error}")
            agent._inbox.record_event("status_mismatch", model="decision_id", role="foreground")
            result.decision_id = 0
        if getattr(result, "question", ""):
            # The reply is written and will be delivered: its question is recorded where it can be, never a reason
            # to drop the reply. 2026-12-26 13:08: a reply that repeated a task's open question in other words was
            # refused here and the owner got "something went wrong" instead of it. A task that cannot hold the
            # question (finished, gone, or waiting on an action) leaves it a conversation question.
            try:
                declare_question(agent._background, chat, result, task)
            except ValueError as exc:
                if not task:
                    raise
                print(f"[decision] question kept as a conversation question; task {task} cannot hold it: {exc}")
                declare_question(agent._background, chat, result, 0)
    if not agent.BACKGROUND_TASK_ID:
        _lapse_conversation_questions(agent, chat, int(getattr(result, "decision_id", 0) or 0))
    mismatches = []
    own = int(agent.BACKGROUND_TASK_ID or 0)
    for claim in claims:
        # A worker drafting its answer is running by definition; what it says about its own task is its outcome,
        # recorded by finish(), not a claim to check against its live state (2026-10-20, task 234).
        if own and str(claim.get("task_id")) == str(own):
            continue
        try:
            actual = agent._background.live(chat, int(claim["task_id"]))
            if actual["state"] != claim["state"]:
                mismatches.append(actual)
        except (ValueError, KeyError, TypeError):
            mismatches.append({"task_id": claim.get("task_id"), "state": "unverified"})
    if mismatches:
        _log_mismatch(agent, mismatches)        # the reply goes out exactly as the agent wrote it
    # The providers save the draft before returning. Keep history consistent with what is actually delivered.
    if messages and messages[-1].get("role") == "assistant":
        messages[-1]["content"] = result
        agent.save_conversation(chat)
    return result


def _lapse_conversation_questions(agent, chat, declared):
    """The owner's message this turn answered closes the earlier conversation questions it did not identify: the
    one this reply declares, one he replied to, one the dashboard named."""
    inbox = agent._inbox
    if not hasattr(inbox, "turn_sources") or not inbox.answering():
        return
    try:
        sources = inbox.turn_sources(chat)
        if not sources:
            return
        before = min(float(s.get("date") or time.time()) for s in sources)
        keep = {declared}
        for s in sources:
            ref = (s.get("reply_to_message") or {}).get("message_id")
            if ref:
                row = by_message(agent._background, chat, ref)
                if row:
                    keep.add(row["id"])
            if s.get("decision_id"):
                keep.add(int(s["decision_id"]))
        lapse(agent._background, chat, before, keep)
        with agent._background.db() as db:          # a task that stopped before this message and is still stopped
            lifecycle.set_aside(db, chat, before)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"[decision] lapse: {type(exc).__name__}: {exc}")


def migrate_questions(store):
    """Existing explicit waiting states predate the ledger; import once, without guessing from prose."""
    db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
    try:
        rows = list(db.execute("SELECT id,chat FROM tasks WHERE status='needs_answer'"))
    finally:
        db.close()
    for ident, chat in rows:
        if not store.decisions(chat, ident):
            question = store.legacy_question(ident)
            if question:
                store.ask(chat, ident, question)
