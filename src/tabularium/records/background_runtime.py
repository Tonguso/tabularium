"""Shared background runtime for all agents (converged 2026-10-07 from four per-agent copies).

One background worker per agent plus the normal foreground chat; durable SQLite controls. Roles are
declared in tabularium.core.roster and passed to TaskStore: the coordinator owns delegate requests (delegation parking,
delivery gate, scorecard), the librarian and the engineer run delegate requests under the caller's cap and notify through
the request tables, the private agent runs its own tasks. Workers are started as `tabularium worker <id> --agent <dir> --role <name>`."""
from tabularium.paths import child_env
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from tabularium.records.worker_lease import WorkerLease, busy as lease_busy
from contextlib import contextmanager

# This file lives in the shared Agents/ directory; make sure it is importable when run as a worker.
from tabularium.core.agent_runtime import atomic_json
from tabularium.core import roster
from tabularium.records import lifecycle, sqlite_db
from tabularium.core.outcome import Refused

# The read_only task mode (tool whitelist + keyword gate on the brief + two automatic retries) was removed on
# 2026-10-07: in 90 tasks it was used 7 times, its automatic recovery never fired, and its keyword gate killed a
# request. Crash recovery now decides from the action records of the task itself (retry_interrupted).
import re

READ_ONLY_ACTIONS = frozenset({
    "read_file", "code_outline", "code_references", "search_archived", "read_memory", "skill", "task_checkpoint", "task_evidence",
    "list_images", "search_conversations", "read_conversation_excerpt", "list_research_reports",
    "read_research_reports", "email_status", "verify_artifact", "view_image", "browser_screenshot", "browser_close",
})
TERMINAL = ("finished", "cancelled", "superseded")       # cancel on these is a no-op, said so in the summary
# A worker whose delivery waits on an in-flight delegate request parks here. It holds no worker slot,
# so queued tasks can run; the monitor polls delegate status (no model tokens) and requeues it.
WAITING = "waiting_on_delegate"
DELEGATE_POLL_SECONDS = 15
# Measured 2026-10-06 over 19 real delegate jobs (reports/task_cost_history_2026-10-06.md): median 4 min,
# p90 7 min, longest 26 min. 2 x p90 (14 min) would cut off the longest real job, so 45 min covers every
# observed job with margin while still flagging a stuck delegate the same evening, not three hours later.
DELEGATE_MAX_WAIT_SECONDS = 45 * 60
# "capped": the delegate paused at its budget with a partial result; the coordinator reads it and decides on an extension.
REMOTE_RETURNED = ("completed", "partial", "blocked", "timed_out", "cancelled", "capped", "infeasible")
# Work the runtime starts about the agent's work (a correction diagnosis, a lesson trial, an eval rerun). It runs in
# its own lane so it never holds the slot ahead of the owner's own tasks (2026-10-21: a diagnosis blocked a Tiro fix
# for half an hour), and it is not precedent for a skill's track record.
META_PREFIXES = ("[Correction diagnosis]", "[Method review]", "[Trial ", "[Eval ", "[Evaluation ", "[Calibration ", "[Skill trial prep ")


def meta(request, context=None):
    if context:
        from tabularium.records.task_decisions import record_only
        if context.get("meta") or record_only(request, context):
            return True
    return str(request or "").startswith(META_PREFIXES)


DECLINED_NOTE = "the AI provider's safety filter blocked a request"
NEEDS_ANSWER = "needs_answer"          # a delegate stopped on a question for the coordinator (2026-10-08); resume carries the answer
QUESTION_PREFIX = "QUESTION:"
# While a delegate is in flight a worker must park, not burn model turns sleeping/polling.
# Lesson: a task looped execute_command 'Start-Sleep 55; read the librarian's health.json', ~55k tokens per turn.
IN_FLIGHT_REFUSAL = Refused("A delegate is in flight. Save task_checkpoint and end your turn; "
                            "the runtime parks you and resumes when the result returns.")
# Only actual wait commands: a sleep/ping *command with a duration*, not any token containing the word
# (task 70 found 'sleep_study.py' and 'ping_check' refused). Relative '..\<another agent>\task_state' is caught too.
WAIT_COMMAND_RE = re.compile(r"(?:^|[;&|(]\s*|\bstart-)sleep\b\s*(?:-s(?:econds)?\s+)?\d|\btimeout(?:\.exe)?\s+/t\b|"
                             r"\bwait-\w+|\bping(?:\.exe)?\s+-(?:n|t|c)\b|\btime\.sleep\(|\bwaitforexit\b|"
                             r"thread\]::sleep|delegate_local\.py\b.*\bstatus\b", re.IGNORECASE)


def other_agent_re(own):
    """A path into an agent folder that is not `own` (the key of the store's agent): absolute or by '..'."""
    mine = re.escape(own)
    return re.compile(rf"agents[\\/]+(?!{mine}\b)\w|\.\.[\\/]+(?!{mine}\b)\w+[\\/]", re.IGNORECASE)


STATE_FILE_RE = re.compile(r"task_state|checkpoint|health\.json", re.IGNORECASE)
STATUS_REPEAT_SECONDS = 300

class TaskStopped(Exception):
    pass


class BudgetPaused(TaskStopped):
    pass


# Register only the worker's budget handoff, not a general stop from queued or waiting.
lifecycle.OPS['budget_pause'] = ({'running'}, {'capped'})

STALL_GRACE = 300

def worker_stalled(health, now, grace=STALL_GRACE):
    """True when a worker's health file shows a deadline passed by more than `grace` seconds (and a pid to stop)."""
    deadline = health.get("deadline")
    return bool(health.get("pid")) and bool(deadline) and now > float(deadline) + grace

# Text constants that name someone carry identity tokens; they are read filled from the roster, as REPEAT_NOTE and
# DECISION_QUOTE_RULE (module __getattr__, at the end of this file), at the time they are used.
_REPEAT_NOTE = ("This lesson restates candidate {key}. The same lesson twice means the method needs changing, not another note: "
                "draft the skill edit and show it to {owner} (lesson action=propose); his go applies it (lesson action=approve). "
                "Until then it stays a candidate.")

class TaskStore:
    def __init__(self, agent_dir, role=None, display=None):
        """role: the agent's Role from tabularium.core.roster; display: the name used in messages to the owner.
        Callers pass the role; without one the store is the coordinator's (tests on temp folders)."""
        self.agent_dir = Path(agent_dir)
        self.role = role = role or roster.role_of("coordinator")
        self.display = display or role.display
        self.monitoring = False
        self.answering = None           # set by the agent: () -> the Telegram message id the running turn answers
        self.root = self.agent_dir / "task_state" / "background"
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "jobs.sqlite3"
        self.processes = {}
        self.worker_attempt = None
        self.last_monitor = 0
        self.last_delegate_poll = 0
        self.delegate_poll_thread = None
        self.status_calls = {}  # (task, request_id) -> time of last allowed delegate status call
        self.status_checker = self.remote_delegate_status
        from tabularium.records.project_store import ProjectStore
        self.projects = ProjectStore(self.agent_dir)
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, chat INTEGER, request TEXT, status TEXT, created REAL, updated REAL, pid INTEGER, note TEXT, notified INTEGER DEFAULT 0)")
            task_columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            if "attempt" not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN attempt TEXT")
            if "release" not in task_columns:                    # the Git commit the worker ran (tabularium.ops.release)
                db.execute("ALTER TABLE tasks ADD COLUMN release TEXT")
            if "self_work" not in task_columns:                  # a coordinator's own worker wrote code outside its folder (2026-11-15)
                db.execute("ALTER TABLE tasks ADD COLUMN self_work TEXT")
            if "set_aside" not in task_columns:                  # when a stopped task left the per-turn evidence (lifecycle.set_aside)
                db.execute("ALTER TABLE tasks ADD COLUMN set_aside REAL")
            db.execute("CREATE TABLE IF NOT EXISTS worker_failures(task INTEGER PRIMARY KEY, note TEXT, created REAL, notified INTEGER DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, task INTEGER NOT NULL, chat INTEGER NOT NULL, question TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', answer TEXT, source TEXT, control INTEGER, created REAL NOT NULL, updated REAL NOT NULL)")
            decision_columns = {r[1] for r in db.execute("PRAGMA table_info(decisions)")}
            # 2026-10-21: one record for everything the owner is asked. kind 'action' is a parked tool call (the exact tool
            # and inputs) that runs only on his yes, replacing the 60-second in-memory confirmation; message_ids are the
            # Telegram messages that asked it, so his reply to one of them answers it directly.
            for column in ("kind TEXT NOT NULL DEFAULT 'question'", "action TEXT", "message_ids TEXT"):
                if column.split()[0] not in decision_columns:
                    db.execute("ALTER TABLE decisions ADD COLUMN " + column)
            db.execute("DROP INDEX IF EXISTS one_pending_decision")
            old_index = db.execute("SELECT sql FROM sqlite_master WHERE name='one_pending_question'").fetchone()
            if old_index and 'task<>0' not in old_index[0]:
                db.execute("DROP INDEX one_pending_question")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_pending_question ON decisions(task,chat) "
                       "WHERE state='pending' AND kind='question' AND task<>0")
            db.execute("CREATE TABLE IF NOT EXISTS controls(id INTEGER PRIMARY KEY, task INTEGER, text TEXT, applied INTEGER DEFAULT 0, origin TEXT NOT NULL DEFAULT 'owner')")
            control_columns = {r[1] for r in db.execute("PRAGMA table_info(controls)")}
            if "origin" not in control_columns:
                db.execute("ALTER TABLE controls ADD COLUMN origin TEXT NOT NULL DEFAULT 'owner'")
            db.execute(lifecycle.EVENTS)                         # every status change, appended by lifecycle.move
            db.execute("CREATE INDEX IF NOT EXISTS events_task ON events(task, id)")
            db.execute("CREATE TABLE IF NOT EXISTS delegations(task INTEGER, request_id TEXT, agent TEXT, purpose TEXT, source TEXT, status TEXT, created REAL, updated REAL, PRIMARY KEY(task, request_id))")
            # Durable status-call timer: a resumed worker used to get one free status poll per restart.
            columns = {r[1] for r in db.execute("PRAGMA table_info(delegations)")}
            if "last_status" not in columns:
                db.execute("ALTER TABLE delegations ADD COLUMN last_status REAL")
            if "acceptance" not in columns:
                db.execute("ALTER TABLE delegations ADD COLUMN acceptance TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS requirements(task INTEGER NOT NULL, request TEXT NOT NULL DEFAULT '', items TEXT NOT NULL, PRIMARY KEY(task,request))")
            # Outcome ledger per delegate request: what was asked, what it cost, what was verified as met.
            db.execute("CREATE TABLE IF NOT EXISTS scorecard(request_id TEXT PRIMARY KEY, task INTEGER, agent TEXT, task_type TEXT, "
                       "budget INTEGER, items TEXT, spent INTEGER, items_total INTEGER, items_met INTEGER, critical_total INTEGER, "
                       "critical_met INTEGER, reworks INTEGER DEFAULT 0, verdicts TEXT, created REAL, accepted REAL, brief TEXT, brief_lesson TEXT)")
            score_columns = {r[1] for r in db.execute("PRAGMA table_info(scorecard)")}
            for column in ("brief TEXT", "brief_lesson TEXT", "reason TEXT", "direct_cost INTEGER", "guesses TEXT", "guesses_verdict TEXT", "rework_log TEXT"):
                if column.split()[0] not in score_columns:
                    db.execute("ALTER TABLE scorecard ADD COLUMN " + column)
            # Older rows: an acceptance whose delivery was later replaced or reopened was left standing in the scorecard.
            db.execute("UPDATE scorecard SET " + ",".join(c + "=NULL" for c in self.REVIEW_OUTCOME) + " WHERE accepted IS NOT NULL "
                       "AND EXISTS(SELECT 1 FROM delegations d WHERE d.task=scorecard.task AND d.request_id=scorecard.request_id "
                       "AND d.status IN ('submitted','returned'))")
            # Once (2026-11-28): a review with a gap used to leave its request 'returned', the same as unread. A review
            # of the current delivery now closes it; a new delivery clears the verdicts, so only current reviews move.
            db.execute("UPDATE delegations SET status='read' WHERE status='returned' AND acceptance IS NOT NULL "
                       "AND json_array_length(json_extract(acceptance,'$.verdicts'))>0")

        from tabularium.records.task_decisions import migrate_questions
        migrate_questions(self)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            lifecycle.adopt(db, self._completion_file)

    def _completion_file(self, ident):
        """The verdict a task's folder held before the journal carried it (read once, by lifecycle.adopt)."""
        try:
            value = json.loads((self.directory(ident) / "completion.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def completion(self, ident):
        """The completion verdict the task stands on now, or None (lifecycle.completion)."""
        with self.db() as db:
            return lifecycle.completion(db, ident)

    def history(self, ident):
        with self.db() as db:
            return lifecycle.history(db, ident)

    @contextmanager
    def db(self):
        from tabularium.records import sqlite_db
        db = sqlite_db.connect(self.database, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def label(task):
        text = " ".join(task.get("request", "").splitlines()[0].split()) if task.get("request") else ""
        return text[:100] + ("…" if len(text) > 100 else "") if text else "Background work"

    def resolve(self, chat, reference):
        with self.db() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM tasks WHERE chat=? ORDER BY id DESC", (chat,))]
        if reference.isdecimal():
            matches = [row for row in rows if row["id"] == int(reference)]
        else:
            key = reference.casefold().strip()
            matches = [row for row in rows if key == self.label(row).casefold()
                       or key == row["request"].casefold().strip()]
            if not matches and key:
                matches = [row for row in rows if key in row["request"].casefold()]
        if not matches:
            raise ValueError("No matching task. Use /tasks to see the descriptions.")
        if len(matches) != 1:
            raise ValueError("Several tasks match. Please give a more specific description.")
        return matches[0]["id"]

    def directory(self, ident):
        return self.root / str(int(ident))

    def task_context(self, ident):
        try:
            data = json.loads((self.directory(ident) / "context.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def for_caller(self, ident, context=None, db=None):
        """True when the task's result goes back to whoever in the runtime asked for it (another agent's request, or
        the runtime's own work on itself: a diagnosis, a method review, a trial), not to the owner. The one place
        that says so: delivery, the worker's finish and the dashboard all ask here. Until 2026-12-22 delivery and
        finish each worked it out and the dashboard did not ask at all, so its Checks list, addressed to the owner,
        showed a method review's instruction to the agent and another agent's research request."""
        context = self.task_context(ident) if context is None else context
        if context.get("notify_telegram") is False:
            return True
        table = self.role.request_table
        if not table:
            return False
        def asked(db):
            return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
                        and db.execute(f"SELECT 1 FROM {table} WHERE task=?", (int(ident),)).fetchone())
        if db is not None:
            return asked(db)
        with self.db() as own:
            return asked(own)

    def get(self, ident):
        with self.db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (int(ident),)).fetchone()
        if not row:
            raise ValueError("Unknown background task.")
        return dict(row)

    def move(self, ident, op, status, note="", quiet=False, *, status_in=lifecycle._ANY, attempt_is=lifecycle._ANY):
        """The one way this store changes a task's status outside a larger transaction: operation `op` of
        tabularium.records.lifecycle, refused if the table does not allow it (2026-10-21). Returns True when made."""
        with self.db() as db:
            if self.worker_attempt:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT attempt FROM tasks WHERE id=?", (int(ident),)).fetchone()
                if not current or current[0] != self.worker_attempt:
                    raise RuntimeError("Worker no longer owns this task attempt")
            eff_attempt = self.worker_attempt if (self.worker_attempt and attempt_is is lifecycle._ANY) else attempt_is
            caller = self.for_caller(ident, db=db)
            made = lifecycle.move(
                db,
                ident,
                op,
                status,
                note,
                notified=1 if caller else 0,
                quiet=quiet,
                attempt_is=eff_attempt,
                status_in=status_in,
            )
            if made and status == "interrupted" and not str(note).startswith("Worker error"):
                # A stop no automatic rerun will lift (a guard, a deadline, an abrupt exit) is final now; a crash is
                # recorded by retry_interrupted only when it gives up (2026-10-31).
                db.execute("INSERT OR IGNORE INTO worker_failures(task,note,created) VALUES (?,?,?)",
                           (int(ident), note, time.time()))
            return made

    def start(self, chat, request, context="", extra=None, parked_on=None, completion_items=None):
        """parked_on={'agent','request_id','purpose'}: the task is born waiting on that delegate (2026-10-21). A
        foreground hand-off to the librarian or the engineer used to need a coordinator task to RUN first, just to submit and park; with one
        worker slot busy, the hand-off itself queued behind unrelated work (Tiro, task 264). Now the delegate
        starts at once and the owner waits without a slot until poll_waiting wakes it with the result."""
        from tabularium.records.task_decisions import record_only
        if completion_items is not None or not record_only(request, extra or {}):
            from tabularium.records.verification import validate_items
            try:
                validate_items(completion_items)
            except ValueError as exc:
                raise ValueError("A task is judged against the completion_items it starts with: list every deliverable "
                                 "and constraint, each with item, check and critical. " + str(exc)) from None
            if any(it.get("source", 0) != 0 for it in completion_items):
                raise ValueError("Initial requirements belong to source 0, the original brief.")
        if not request.strip():
            raise ValueError("A task needs an explicit scope.")
        if parked_on:
            now = time.time()
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                ident = lifecycle.born(db, chat, request, WAITING, f"Waiting on delegate: {parked_on['agent']} {parked_on['request_id']}",
                                       notified=1)
                db.execute("INSERT INTO requirements(task,request,items) VALUES (?,'',?)",
                           (ident, json.dumps(completion_items or [], ensure_ascii=False)))
                self.directory(ident).mkdir(exist_ok=True)
                atomic_json(self.directory(ident) / "context.json", {"context": context, "request": request, "retries": 0,
                                                                     **(extra or {})})
            self.add_delegation(ident, parked_on["agent"], parked_on["request_id"], parked_on.get("purpose", ""), "owner_decision")
            task = self.get(ident)
            task["summary"] = (f"task {ident} waits on {parked_on['agent']} request {parked_on['request_id']} without holding a "
                               "worker slot; it resumes by itself when the result returns")
            return task
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM tasks WHERE chat=? AND request=? AND status IN ('queued','starting','running','cancelling','pausing','waiting_on_delegate')", (chat, request)).fetchone()
            if prior:
                return dict(prior)
            ident = lifecycle.born(db, chat, request, "queued", "Waiting for background worker")
            db.execute("INSERT INTO requirements(task,request,items) VALUES (?,'',?)",
                       (ident, json.dumps(completion_items or [], ensure_ascii=False)))
            self.directory(ident).mkdir(exist_ok=True)
            extra = dict(extra or {})
            if self.answering and not extra.get("message_id"):
                extra["message_id"] = self.answering()         # the result quotes this message if the owner has moved on
            atomic_json(self.directory(ident) / "context.json", {"context": context, "request": request, "retries": 0, **extra})
        # Start it now when a slot is free, so the reply describes what happened rather than what will (the owner,
        # 2026-10-11: "when a person says he is about to do something, he does it right after saying it").
        started = self.monitoring and self.launch_next() == ident      # only while this process serves the queue
        task = self.get(ident)
        if started:
            task["summary"] = f"Launch requested for task {ident}; use live status to confirm the worker is running."
        else:
            with self.db() as db:
                ahead = [r[0] for r in db.execute("SELECT id FROM tasks WHERE status IN ('starting','running','cancelling','pausing') AND id<>? ORDER BY id", (ident,))]
            task["summary"] = (f"queued: task {ident} waits behind task {', '.join(map(str, ahead))} and starts automatically when a slot frees"
                               if ahead else f"queued: task {ident} will start at the next monitor tick")
        return task

    def _kill_watched_pids(self, ident) -> None:
        """Terminate detached child processes recorded in `checkpoint.json` (`wait_for_pids`) when a task is cancelled."""
        cp_path = self.directory(ident) / "checkpoint.json"
        try:
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        if not cp.get("wait_for_pids"):
            return
        from tabularium.core import execution_host
        for pid in self._live_watches(cp):
            if not execution_host.kill_tree(pid, started_before=cp.get("updated")):
                raise RuntimeError(f"Could not confirm cancellation of process {pid}. Checkpoint retained.")
        cp["wait_for_pids"] = []
        atomic_json(cp_path, cp)

    def control(self, chat, ident, action, text="", origin="owner"):
        if origin not in ("owner", "coordinator", "runtime"):
            raise ValueError("origin must be owner, coordinator or runtime.")
        task = self.get(ident)
        if task["chat"] != chat:
            raise ValueError("Task belongs to another chat.")
        with self.db() as db:
            if action == "steer":
                if not text.strip():
                    raise ValueError("Supply the changed scope or instruction.")
                db.execute("INSERT INTO controls(task,text,origin) VALUES (?,?,?)", (int(ident), text, origin))
            elif action == "cancel":
                db.execute("UPDATE decisions SET state='cancelled',updated=? WHERE task=? AND state='pending'", (time.time(), int(ident)))
                # A steer not yet delivered dies with the run it was for; a later resume starts from the request and its
                # own instruction, not from instructions written for the cancelled run (2026-11-12: ten such steers waited
                # on the coordinator's cancelled tasks, and a worker takes every undelivered control at start).
                db.execute("UPDATE controls SET applied=1 WHERE task=? AND applied=0", (int(ident),))
                # Cancel means "I no longer want this", whatever state it is in (2026-10-12). Before, a task that had
                # already stopped (needs_attention, interrupted, needs_answer, capped, infeasible) was returned
                # unchanged without an error: the coordinator told the owner "killed" twice while task 143 stayed open and was
                # injected into every message as live background work, so he kept asking about it.
                if task["status"] in TERMINAL:
                    task["summary"] = f"nothing to cancel: task {ident} is already {task['status']}"
                    return task
                if task["status"] in ("running", "starting"):
                    lifecycle.move(db, ident, "cancel", "cancelling")
                else:
                    note = ("Cancelled while waiting on a delegate." if task["status"] == WAITING
                            else f"Cancelled by request (was {task['status']}).")
                    lifecycle.move(db, ident, "cancel", "cancelled", note)
                from tabularium.records import worktree
                self._kill_watched_pids(ident)
                worktree.discard_task(self, ident)
            elif action == "resume":
                if task["status"] == "superseded":
                    raise ValueError("This task was superseded. Follow its recorded successor: " + task["note"])
                if db.execute("SELECT 1 FROM decisions WHERE task=? AND state='pending'", (int(ident),)).fetchone():
                    raise ValueError("Task awaits a recorded decision. Use task_decision answer with the user's source quote.")
                if task["status"] in lifecycle.WORKING:
                    raise ValueError("Task is already active.")
                # A finished task gets more work only by reopening it, by name (2026-10-21).
                op = "reopen" if task["status"] == "finished" else "resume"
                lifecycle.move(db, ident, op, "queued", ("Reopened" if op == "reopen" else "Resume queued")
                               + "; waiting for previous worker ownership to release")
                db.execute("DELETE FROM worker_failures WHERE task=?", (int(ident),))
                if text:
                    db.execute("INSERT INTO controls(task,text,origin) VALUES (?,?,?)", (int(ident), text, origin))
            else:
                raise ValueError("Use steer, cancel or resume.")
        task = self.get(ident)
        if action == "steer":
            placeholders = ",".join("?" for _ in TERMINAL)
            with self.db() as db:
                siblings = db.execute(
                    "SELECT id, status, request FROM tasks WHERE chat=? AND id!=? "
                    f"AND status NOT IN ({placeholders}) ORDER BY id", (chat, int(ident), *TERMINAL)
                ).fetchall()
            task["open_elsewhere"] = []
            lines = []
            for sibling, status, request in siblings:
                try:
                    checkpoint = json.loads((self.directory(sibling) / "checkpoint.json").read_text(encoding="utf-8"))
                except (OSError, ValueError, RecursionError):
                    checkpoint = {}
                step = checkpoint.get("next_action") if isinstance(checkpoint, dict) else None
                step = step[:400] if isinstance(step, str) else ""
                task["open_elsewhere"].append({"id": sibling, "status": status, "request": request[:200], "next_action": step})
                lines.append(f"Task {sibling} ({status}): " + " ".join(step.splitlines()))
            if lines:
                task["summary"] = "; ".join(lines) + " Reconcile: carry, close or explicitly drop each pending step that touches the same deliverable before the steered worker acts."
        return task


    def pending_controls(self, ident):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, text, coalesce(origin, 'owner') AS origin FROM controls WHERE task=? AND applied=0 ORDER BY id",
                (int(ident),),
            )]

    def acknowledge(self, ids):
        with self.db() as db:
            db.executemany("UPDATE controls SET applied=1 WHERE id=?", [(i,) for i in ids])
            db.executemany("UPDATE decisions SET state='delivered',updated=? WHERE control=? AND state='answered'", [(time.time(), i) for i in ids])

    def scope_updates(self, ident):
        """Instructions added to a task after it started (owner/coordinator steer and resume texts, never runtime wakeups)."""
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, text FROM controls WHERE task=? AND applied=1 AND coalesce(origin, 'owner')<>'runtime' ORDER BY id",
                (int(ident),),
            )]

    def preset_case(self, ident):
        from tabularium.learning import regression
        path = self.directory(ident) / "context.json"
        context = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return regression.bound_case(self.agent_dir, context)

    def contract(self, ident):
        """The task's contract: its brief plus every instruction added since, as one block of text (2026-10-12).
        Long workers only see the last 30-50 messages; on 2026-10-11 task 144 lost its brief at message 52 and
        the owner's added carrier basket at message 73, then delivered towers only. The engine pins this block into
        every trimmed request and the finish check sets it next to the answer."""
        task = self.get(ident)
        brief = task["request"]
        lines = ["[Task contract: the brief and every instruction added later. Older messages are trimmed from your "
                 "view; this block is not. Your final answer must deliver all of it, or say plainly what was not done and why.]",
                 "Brief:", brief]
        for update in self.scope_updates(ident):
            text = update["text"]
            lines += ["", f"Added instruction (scope update #{update['id']}):", text]
        checkpoint = self.directory(ident) / "checkpoint.json"
        if checkpoint.exists():
            value = json.loads(checkpoint.read_text(encoding="utf-8"))
            current = {k: value[k] for k in ("completed", "next_action", "evidence", "blocker", "facts", "guesses", "decisions") if value.get(k)}
            if current:
                lines += ["Current checkpoint (agent record, not new user authorization):", json.dumps(current, ensure_ascii=False)]
        episodes_dir = self.directory(ident) / "task_state" / "episodes"
        episodes = sorted(episodes_dir.glob("episode_*.json")) if episodes_dir.exists() else []
        if episodes:
            lines += ["Archived prior episodes (raw tool transcripts on disk; read_file only if an exact earlier detail is needed):",
                      json.dumps([str(p) for p in episodes], ensure_ascii=False)]
            settled = self.settled_actions_summary(ident)
            if settled:
                lines += ["Settled actions from prior episodes (already executed; do not repeat side effects):", settled]
        from tabularium.records import verification
        case = self.preset_case(ident)
        if case is not None:
            lines += ["Preset acceptance criteria: the runtime checks the delivered files against this fixed contract. "
                      "Do not create a second checkpoint checklist or duplicate its verification calls.",
                      json.dumps([dict(id=r["id"], item=r["description"]) for r in case["requirements"]], ensure_ascii=False)]
            return "\n".join(lines)
        items = verification.saved_items(self, ident)
        lines += ["Durable requirements (source 0 = brief; source N = added instruction N). Checkpoints merge, never remove. "
                  "Declare obligations for every instruction, including constraints. Verify failed or unverified items; passed proof remains valid until its requirement, file or dependency changes.",
                  json.dumps([dict(it, id=n, status=verification.status(self, ident, "", n)) for n, it in enumerate(items, 1)], ensure_ascii=False)]
        missing = verification.uncovered_sources(self, ident, items)
        if missing:
            lines.append("Instructions without declared requirements: " + str(missing))
        return "\n".join(lines)

    # ── Pending delegations (delegate requests attached to a background task) ──
    DELEGATION_RANK = {"staged": -1, "submitted": 0, "returned": 1, "read": 2, "cancelled": 2}

    @staticmethod
    def delegate_name(handle):
        """What the delegate a request went to is called: the roster entry its recorded handle names, else the handle."""
        agent = roster.current().by_handle(str(handle or "").lower())
        return agent.short if agent else str(handle or "")

    def add_delegation(self, ident, agent, request_id, purpose, source, status="submitted"):
        if source not in ("owner_decision", "worker_judgment"):     # rows written before 2026-11-30 carry the owner's name: read as "not worker_judgment"
            raise ValueError("source must be owner_decision or worker_judgment")
        now = time.time()
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO delegations(task,request_id,agent,purpose,source,status,created,updated) VALUES (?,?,?,?,?,?,?,?)",
                       (int(ident), request_id, agent, purpose, source, status, now, now))

    def stage_delegation(self, ident, agent, request_id, purpose, source, inputs_from, request_payload):
        """Queue a downstream delegation behind `inputs_from` upstream request IDs so `poll_waiting` wires verified
        upstream artifact paths/hashes and dispatches it automatically without waking the coordinator in between."""
        self.add_delegation(ident, agent, request_id, purpose, source, status="staged")
        folder = self.directory(ident) / "staged_delegations"
        folder.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", request_id) + ".json"
        atomic_json(folder / safe_name, {"agent": agent, "request_id": request_id,
                                         "inputs_from": list(inputs_from), "request": dict(request_payload)})

    def extract_upstream_inputs(self, ident, upstream_ids):
        """Read delivered artifact paths, SHA-256 hashes and head lines directly from completed upstream delegations."""
        import hashlib
        from tabularium.records import verification, worktree
        out = []
        for up_id in upstream_ids:
            card = self.scorecard(up_id) or {}
            brief = json.loads(card.get("brief") or "{}") if (card.get("brief") or "").startswith("{") else {}
            resolved = verification.delegate(self, ident, up_id)
            paths, head = [], []
            if brief.get("output_path"):
                paths.append(str(brief["output_path"]))
            if resolved:
                r_store, r_task = resolved
                res_file = r_store.directory(r_task) / "result.txt"
                if res_file.is_file():
                    txt = res_file.read_text(encoding="utf-8", errors="replace")
                    for line in txt.splitlines()[:8]:
                        if line.startswith(self.ACCOUNT_LINES):
                            head.append(line[:300])
                        if line.startswith("EVIDENCE:"):
                            for m in re.finditer(r"([A-Za-z]:[\\/][^\s,;\"'<>|]+)", line):
                                paths.append(m.group(1).rstrip(".)];:"))
            artifacts = {}
            for p in dict.fromkeys(paths):
                actual = Path(worktree.resolve_for_task(resolved[0], resolved[1], p)) if resolved else Path(p)
                if actual.is_file():
                    artifacts[str(Path(p))] = hashlib.sha256(actual.read_bytes()).hexdigest()
            out.append({"request_id": up_id, "artifacts": artifacts, "head": head})
        return out

    def delegations(self, ident):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT agent,request_id,purpose,source,status,created,updated,acceptance FROM delegations WHERE task=? ORDER BY created",
                (int(ident),))]

    def command_refusal(self, ident, command):
        """IN_FLIGHT_REFUSAL if a delegate is in flight and the command sleeps/waits or reads
        another agent's task_state/checkpoint/health files; else None. Local DB only, no remote call."""
        if not any(d["status"] == "submitted" for d in self.delegations(ident)):
            return None
        if WAIT_COMMAND_RE.search(command or "") or (
                other_agent_re(self.role.name).search(command or "") and STATE_FILE_RE.search(command or "")):
            return IN_FLIGHT_REFUSAL
        return None

    def path_refusal(self, ident, path):
        """IN_FLIGHT_REFUSAL when read_file targets another agent's task_state/checkpoint/health while a
        delegate is in flight. Relative paths resolve against the worker's cwd (the agent directory), so
        '..\\<another agent>\\task_state\\...' is caught; the worker's own files and project files stay readable."""
        if not any(d["status"] == "submitted" for d in self.delegations(ident)):
            return None
        text = str(path or "")
        try:
            resolved = str((Path(text) if Path(text).is_absolute() else self.agent_dir / text).resolve())
        except (OSError, ValueError):
            resolved = text
        probe = text + "\n" + resolved   # the raw '..\<another agent>\...' form and where it actually points
        if other_agent_re(self.role.name).search(probe) and STATE_FILE_RE.search(probe):
            return IN_FLIGHT_REFUSAL
        return None

    def status_refusal(self, ident, request_id, now=None):
        """IN_FLIGHT_REFUSAL for a repeated status call on the same request within STATUS_REPEAT_SECONDS.
        The timer lives in the delegations row, so it survives a worker restart."""
        now = time.time() if now is None else now
        key = (int(ident), request_id)
        with self.db() as db:
            row = db.execute("SELECT last_status FROM delegations WHERE task=? AND request_id=?", key).fetchone()
            last = row["last_status"] if row and row["last_status"] is not None else self.status_calls.get(key)
            if last is not None and now - last < STATUS_REPEAT_SECONDS:
                return IN_FLIGHT_REFUSAL
            db.execute("UPDATE delegations SET last_status=? WHERE task=? AND request_id=?", (now, *key))
        self.status_calls[key] = now
        return None

    def delegation_tasks(self, request_id):
        with self.db() as db:
            return [r[0] for r in db.execute("SELECT task FROM delegations WHERE request_id=?", (request_id,))]

    def delegation_returned_at(self, request_id, ident=0):
        """When the request's result was recorded as returned (the delegation row's update time once past submitted);
        None when nothing is recorded for it (a request submitted outside the register, or still in flight)."""
        with self.db() as db:
            q, args = "SELECT updated FROM delegations WHERE request_id=? AND status IN ('returned','read')", [request_id]
            if ident:
                q += " AND task=?"; args.append(int(ident))
            rows = db.execute(q + " ORDER BY updated", args).fetchall()
        return rows[0][0] if rows else None

    ACCOUNT_LINES = ("DONE:", "OPEN:", "EVIDENCE:", "COST:")

    def save_delegate_result(self, ident, request_id, text):
        """The delegate's result text as fetched, under the owner task (delegate_results/<request_id>.txt)."""
        import re
        from tabularium.records import verification
        from tabularium.memory.memory_store import atomic_text
        snapshot = verification.delivery(self, ident, request_id)
        remote, child = verification.delegate(self, ident, request_id)
        if text != (remote.directory(child) / 'result.txt').read_text(encoding='utf-8'):
            raise ValueError('The returned text is stale; fetch the current delivery.')
        folder = self.directory(ident) / "delegate_results"
        folder.mkdir(parents=True, exist_ok=True)
        atomic_text(folder / (re.sub(r"[^A-Za-z0-9_.-]", "_", request_id) + ".txt"), text or "")
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        try:
            previous = verification.review_record(self, ident, request_id)
            if previous.get('delivery') != snapshot:          # a new delivery: the review of the old one no longer stands
                self._review(db, ident, request_id, dict(delivery=snapshot, verdicts=[]), 'returned')
                db.commit()
        finally:
            db.close()
        return verification.delivery_id(snapshot)

    def delegate_account(self, ident):
        """The delegate's own head lines (DONE / OPEN / EVIDENCE / COST), unedited, for the dashboard's task segment
        (2026-10-24, item 2 of the plan: Tiro was called ready three times on the coordinator's reading of the engineer's reports; now
        the engineer's account sits next to the verdict, so the owner can read what the engineer actually claimed and what he left open)."""
        import re
        parts = []
        for d in self.delegations(ident):
            if d.get("status") not in ("returned", "read"):
                continue
            path = self.directory(ident) / "delegate_results" / (re.sub(r"[^A-Za-z0-9_.-]", "_", d["request_id"]) + ".txt")
            if not path.exists():
                continue
            lines = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(self.ACCOUNT_LINES):
                    lines.append(line.strip()[:400])
                elif lines:
                    break                                       # the head block ends at the first other line
            who = self.delegate_name(d.get("agent", ""))
            if lines:
                parts.append(f"{who}'s own account ({d.get('purpose', '')}), unedited:\n" + "\n".join(lines))
            else:
                parts.append(f"{who}'s result for {d.get('purpose', '')} carried no DONE / OPEN / EVIDENCE / COST lines; only {roster.called('coordinator')}'s reading above.")
        return "\n\n".join(parts)

    def mark_delegation(self, ident, request_id, status):
        """Advance status; never moves a read/cancelled entry backwards."""
        with self.db() as db:
            row = db.execute("SELECT status FROM delegations WHERE task=? AND request_id=?",
                             (int(ident), request_id)).fetchone()
            if not row or self.DELEGATION_RANK[status] <= self.DELEGATION_RANK.get(row["status"], 0):
                return row["status"] if row else None
            db.execute("UPDATE delegations SET status=?,updated=? WHERE task=? AND request_id=?",
                       (status, time.time(), int(ident), request_id))
        return status

    # ── Acceptance: a result counts as read only after a verdict per completion item ──
    VERDICTS = ("met", "partial", "not_met")
    REVIEW_OUTCOME = ("spent", "items_total", "items_met", "critical_total", "critical_met", "verdicts", "accepted")

    def _review(self, db, ident, request_id, record, status, outcome=None):
        """The one place the review of a request is written. The delegation row holds the review of the current
        delivery and the scorecard its outcome; they change in the caller's transaction, so a new delivery or a reopen
        cannot leave the scorecard showing an acceptance of work that was replaced (2026-11-24)."""
        db.execute("UPDATE delegations SET acceptance=?,status=?,updated=? WHERE task=? AND request_id=?",
                   (None if record is None else json.dumps(record, ensure_ascii=False), status, time.time(), int(ident), request_id))
        db.execute("UPDATE scorecard SET " + ",".join(c + "=?" for c in self.REVIEW_OUTCOME) + " WHERE request_id=?",
                   (*(outcome or [None] * len(self.REVIEW_OUTCOME)), request_id))

    def record_submission(self, request_id, task, agent, task_type, budget, items, brief=None, reason="", direct_cost=0):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO scorecard(request_id,task,agent,task_type,budget,items,created,brief,reason,direct_cost) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (request_id, int(task or 0), agent, task_type, int(budget or 0), None, time.time(),
                        brief if isinstance(brief, str) or brief is None else json.dumps(brief, ensure_ascii=False), reason, int(direct_cost or 0)))
        from tabularium.records import verification
        if not verification.delegate(self, int(task or 0), request_id):
            db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
            try:
                db.execute("INSERT OR IGNORE INTO requirements(task,request,items) VALUES (?,?,?)",
                           (int(task or 0), request_id, json.dumps(items, ensure_ascii=False)))
                db.commit()
            finally:
                db.close()

    def record_guesses(self, request_id, guesses):
        """The delegate's stated assumptions, copied from its checkpoint when the coordinator fetches status or result."""
        with self.db() as db:
            db.execute("UPDATE scorecard SET guesses=? WHERE request_id=?", (json.dumps(list(guesses), ensure_ascii=False), request_id))

    def guesses(self, request_id):
        with self.db() as db:
            row = db.execute("SELECT guesses FROM scorecard WHERE request_id=?", (request_id,)).fetchone()
        try:
            return json.loads(row["guesses"]) if row and row["guesses"] else []
        except (ValueError, TypeError):
            return []

    def record_guesses_verdict(self, request_id, verdict):
        with self.db() as db:
            db.execute("UPDATE scorecard SET guesses_verdict=? WHERE request_id=?", (verdict, request_id))

    def record_lesson(self, request_id, lesson):
        with self.db() as db:
            db.execute("UPDATE scorecard SET brief_lesson=? WHERE request_id=?", (lesson, request_id))

    def contract_items(self, request_id):
        from tabularium.records import verification
        card = self.scorecard(request_id)
        return verification.saved_items(self, int(card["task"]), request_id) if card else []

    def bump_rework(self, request_id, items=None, count=True, sent=None, snapshot=None):
        """sent: the item numbers sent back, with the hashes of their artifacts as delivered, so the next review can
        record whether the delegate changed anything (2026-10-27)."""
        from tabularium.records import verification
        if items is not None:
            card = self.scorecard(request_id)
            verification.declare(self, int(card["task"]), items, request_id)
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        try:
            if count:
                db.execute("UPDATE scorecard SET reworks=COALESCE(reworks,0)+1 WHERE request_id=?", (request_id,))
                if sent:
                    row = db.execute("SELECT reworks, rework_log FROM scorecard WHERE request_id=?", (request_id,)).fetchone()
                    log = json.loads((row[1] if row else None) or "[]")
                    log.append(dict(round=row[0] if row else 1, items=list(sent), artifacts=snapshot or {}))
                    db.execute("UPDATE scorecard SET rework_log=? WHERE request_id=?", (json.dumps(log, ensure_ascii=False), request_id))
            db.commit()
        finally:
            db.close()

    def accept_delegation(self, ident, request_id, verdicts, delivery_id="", reviewer=""):
        """Review one fetched delivery. The review closes the hand-off; proof and judgment stay distinct. The review records
        what the request has cost the delegate so far, from the delegate task's own usage records and in the
        effective tokens its target is stated in. Until 2026-11-25 nothing wrote it: the column was empty in all 109
        requests while real cost ran ten times the targets, and a task's usage records are archived after two weeks.
        With `reviewer`, the provider the reviewing model runs on, the review also records the providers that did
        the work, so the scorecard can count reviews made by the worker's own provider (2026-11-26)."""
        from tabularium.records import verification, task_cost
        record, critical_unmet, unmet = verification.acceptance(self, ident, request_id, verdicts, delivery_id)
        resolved = verification.delegate(self, ident, request_id)
        spent = task_cost.spend(resolved[0].directory(resolved[1]))["estimated_effective_tokens"] if resolved else None
        verdicts = record['verdicts']
        if reviewer:
            record['providers'] = dict(reviewer=task_cost.family(reviewer),
                                       worker=task_cost.providers(resolved[0].directory(resolved[1])) if resolved else [])
        items = self.contract_items(request_id)
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        try:
            critical_total = sum(bool(it.get('critical')) for it in items)
            # A review closes the hand-off, met or not; rework reopens it (2026-11-28). Until then a review with a gap
            # left the request 'returned', the same as unread, and its task could never end.
            self._review(db, ident, request_id, record, 'read',
                         (spent, len(items), len(items) - len(unmet), critical_total, critical_total - len(critical_unmet),
                          json.dumps(verdicts, ensure_ascii=False), None if unmet else time.time()))
            row = db.execute("SELECT rework_log FROM scorecard WHERE request_id=?", (request_id,)).fetchone()
            log = json.loads((row[0] if row else None) or "[]")
            if log and 'outcome' not in log[-1]:           # the review after a rework: did the delegate change anything?
                log[-1]['outcome'] = verification.rework_outcome(log[-1], record['delivery'], items)
                db.execute("UPDATE scorecard SET rework_log=? WHERE request_id=?", (json.dumps(log, ensure_ascii=False), request_id))
            db.commit()
        finally:
            db.close()
        return critical_unmet, unmet

    def scorecard(self, request_id=None):
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        db.row_factory = sqlite3.Row
        try:
            query = ("SELECT s.*,r.items AS durable_items FROM scorecard s LEFT JOIN requirements r "
                     "ON r.task=s.task AND r.request=s.request_id")
            rows = db.execute(query + (" WHERE s.request_id=?" if request_id else " ORDER BY s.created"),
                              (request_id,) if request_id else ()).fetchall()
            result = []
            for row in rows:
                card = dict(row)
                saved = card.pop("durable_items")
                if saved is not None:
                    card["items"] = saved
                from tabularium.records import verification
                resolved = verification.delegate(self, card['task'], card['request_id'])
                if resolved:
                    card['items'] = json.dumps(verification.saved_items(*resolved), ensure_ascii=False)
                    # The target lives in the delegate's contract, where an extension raises it; the column is what was first asked.
                    from tabularium.records import task_cost
                    card['budget'] = task_cost.target(resolved[0].directory(resolved[1])) or card['budget']
                result.append(card)
            return (result[0] if result else None) if request_id else result
        finally:
            db.close()

    def reopen_delegation(self, ident, request_id):
        """A capped delegate resumed after a budget extension is in flight again."""
        with self.db() as db:
            self._review(db, ident, request_id, None, 'submitted')

    def unread_delegations(self, ident):
        return [d for d in self.delegations(ident) if d["status"] not in ("read", "cancelled")]

    def delivery_block(self, ident, final_text=None):
        """A dependency cannot be accepted or bypassed by prose in a final reply."""
        pending = self.unread_delegations(ident)
        if not pending:
            return None
        items = "; ".join(f"{d['agent']} {d['request_id']} ({d['purpose']}, {d['source']}, {d['status']})" for d in pending)
        return ("DELIVERY BLOCKED: these delegated requests are attached to this task and have not been reviewed: " + items +
                ". Fetch each with delegate(action='result', agent=..., request_id=...), verify it, then record "
                "delegate(action='accept', agent=..., request_id=..., verdicts=[one per completion item with evidence]) before using it. "
                "If one is still running, do not deliver solo and do NOT wait for it yourself: no sleep/Start-Sleep/"
                "timeout commands, no repeated delegate status calls, no reading other agents' task_state, checkpoint "
                "or health files. Finish any independent work, save a task_checkpoint, then end your turn with a short "
                "interim note; the runtime parks the task (no model calls) and resumes you when the result returns. "
                "A review with items not met closes the request: say in your result exactly what is missing, or rework it.")

    # ── Waiting on a long-running delegate: park, poll cheaply, resume ──
    def remote_delegate_status(self, agent, request_id):
        """Remote status string via delegate_local (in-process SQLite read; no model or subprocess cost); None if unreadable."""
        try:
            from tabularium.delegation import delegate_local as _dl
            from tabularium.paths import home as _home
            expected_coord = _home() / _dl.coordinator().name
            if self.agent_dir.resolve() == expected_coord.resolve():
                data, rc = _dl.invoke_inprocess(agent, "status", request_id=request_id)
                if rc != 0 or not isinstance(data, dict):
                    data = {}
            else:
                proc = subprocess.run([sys.executable, "-m", "tabularium.delegation.delegate_local", agent, "status",
                                       "--request-id", request_id], capture_output=True, encoding="utf-8", errors="replace",
                                      timeout=45, env=child_env(home_dir=self.agent_dir.parent, PYTHONIOENCODING="utf-8"),
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                data = json.loads(proc.stdout) if proc.returncode == 0 else {}
            if data.get("status") == "question":
                return {"status": "question", "question": data.get("question", ""), "decision_id": data.get("decision_id", 0)}
            return data.get("status") or None
        except Exception:
            return None

    def decisions(self, chat, task=None):
        from tabularium.records.task_decisions import pending
        return pending(self, chat, task)

    def ask(self, chat, ident, question, said=False):
        from tabularium.records.task_decisions import ask
        return ask(self, chat, ident, question, said)

    def answer(self, chat, decision, answer, source_id, quote):
        from tabularium.records.task_decisions import answer_user
        return answer_user(self, chat, decision, answer, source_id, quote)

    def finish(self, ident, result, *, notes=None):
        from tabularium.records.task_decisions import finish
        return finish(self, ident, result, notes=notes)

    def live(self, chat, ident):
        from tabularium.records.task_decisions import live
        return live(self, chat, ident)

    def live_context(self, chat, task=None):
        from tabularium.records.task_decisions import context
        return context(self, chat, task)

    def open_question(self, ident):
        rows = self.decisions(self.get(ident)["chat"], ident)
        if rows:
            return rows[0]["question"]
        return self.legacy_question(ident)

    def legacy_question(self, ident):
        """Import legacy questions only until a task has a decision ledger; answered questions stay answered."""
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        try:
            if db.execute("SELECT 1 FROM decisions WHERE task=?", (int(ident),)).fetchone():
                return ""
        finally:
            db.close()
        try:
            data = json.loads((self.directory(ident) / "checkpoint.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        blocker = str(data.get("blocker") or "").strip()
        return blocker[len(QUESTION_PREFIX):].strip() if blocker.startswith(QUESTION_PREFIX) else ""

    def force_dispatch_staged(self, ident, request_id):
        d = next((row for row in self.delegations(ident) if row['request_id'] == request_id), None)
        if not d or d['status'] != 'staged':
            return False
        return self._dispatch_staged(ident, d, {}, force=True)

    def _dispatch_staged(self, ident, d, remote_by_id, *, force=False):
        """Advance a staged downstream delegation once all its `inputs_from` upstreams have completed."""
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", d["request_id"]) + ".json"
        staged_path = self.directory(ident) / "staged_delegations" / safe_name
        if not staged_path.is_file():
            return False
        spec = json.loads(staged_path.read_text(encoding="utf-8"))
        up_ids = spec.get("inputs_from") or []
        by_id = {row["request_id"]: row for row in self.delegations(ident)}
        holds = []
        waiting = False
        for up_id in ([] if force else up_ids):
            row = by_id.get(up_id, {})
            rem = remote_by_id.get(up_id) or self.status_checker(row.get('agent') or getattr(roster.by_role('librarian'), 'handle', ''), up_id)
            if rem in ('blocked', 'timed_out', 'cancelled', 'infeasible'):
                self.mark_delegation(ident, d['request_id'], 'cancelled')
                return False
            if rem in ('partial', 'capped'):
                holds.append((up_id, rem))
            if row.get('status') not in ('returned', 'read') or rem not in ('completed', None):
                waiting = True
        for up_id, rem in holds:
            self.relay_staged_hold(ident, d, up_id, rem)
        if waiting:
            return True
        upstream = self.extract_upstream_inputs(ident, up_ids)
        req = dict(spec["request"])
        req["upstream_inputs"] = upstream
        note_block = "\n\nVerified upstream artifacts (chained directly by runtime):\n" + json.dumps(upstream, ensure_ascii=False)
        req["question"] = req.get("question", "") + note_block
        req["scope"] = req.get("scope", "") + note_block
        temp = self.directory(ident) / "staged_delegations" / f"submit_{safe_name}"
        atomic_json(temp, req)
        argv = [sys.executable, "-m", "tabularium.delegation.delegate_local", d["agent"], "submit", "--request-file", str(temp)]
        try:
            runner = getattr(self, "_chain_runner", None)
            proc = (runner(argv) if runner else
                    subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=58,
                                   env=child_env(PYTHONIOENCODING="utf-8"), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
            if proc.returncode == 0:
                self.mark_delegation(ident, d["request_id"], "submitted")
                return True
            self.mark_delegation(ident, d["request_id"], "cancelled")
            return False
        finally:
            temp.unlink(missing_ok=True)

    def _refresh_delegations_detail(self, ident):
        in_flight, asked = [], []
        remote_by_id = {}
        for d in self.delegations(ident):
            if d["status"] != "submitted":
                continue
            remote = self.status_checker(d["agent"], d["request_id"])
            remote_by_id[d["request_id"]] = remote
            if remote in REMOTE_RETURNED:
                self.mark_delegation(ident, d["request_id"], "returned")
                continue
            if isinstance(remote, dict) and remote.get("status") == "question":
                self.relay_question(ident, d, remote.get("question", ""), remote.get("decision_id", 0))
                asked.append(d)
            in_flight.append(d)
        for d in self.delegations(ident):
            if d["status"] == "staged":
                if self._dispatch_staged(ident, d, remote_by_id):
                    in_flight.append(self.delegations(ident)[[x["request_id"] for x in self.delegations(ident)].index(d["request_id"])])
        return in_flight, asked

    def refresh_delegations(self, ident):
        """Mark finished remote requests returned; advance staged chained requests; return those still in flight."""
        return self._refresh_delegations_detail(ident)[0]

    def unanswered(self, ident, delegations):
        """True when one of these delegations' questions was relayed but no answer control has been applied since."""
        for d in delegations:
            with self.db() as db:
                row = db.execute("SELECT 1 FROM controls WHERE task=? AND applied=0 AND text LIKE ?",
                                 (int(ident), f"%{d['request_id']}%stopped on a question%")).fetchone()
            if row:
                return True
        return False

    def _new_relay(self, ident, key):
        path = self.directory(ident) / 'context.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        seen = data.setdefault("questions_relayed", [])
        if key in seen:
            return False
        seen.append(key)
        atomic_json(path, data)
        return True

    def relay_staged_hold(self, ident, d, up_id, rem):
        rid = d['request_id']
        if not self._new_relay(ident, f'{rid}\x00held:{up_id}:{rem}'):
            return False
        args = f"agent='{d['agent']}', request_id='{rid}'"
        text = (f"Staged request {rid} ({d['purpose']}) is held because upstream {up_id} ended as {rem}. "
                f"Use delegate(action='resume', {args}) to dispatch now with whatever the upstream delivered, "
                f"or delegate(action='cancel', {args}) to drop it if authorized.")
        task = self.get(ident)
        self.control(task['chat'], ident, 'steer', text)
        return True

    def relay_question(self, ident, delegation, question, decision_id=0):
        """Steer this task with the delegate's question, once per distinct decision; returns True when relayed."""
        if not question:
            return False
        key = (f"{delegation['request_id']}\x00id:{int(decision_id)}" if decision_id
               else f"{delegation['request_id']}\x00{question}")
        if not self._new_relay(ident, key):
            return False
        who = self.delegate_name(delegation["agent"])
        task = self.get(ident)
        tag = f" (decision #{int(decision_id)})" if decision_id else ""
        self.control(task["chat"], ident, "steer",
            f"{who} request {delegation['request_id']} ({delegation['purpose']}) has stopped on a question{tag} for you: {question}\n"
            f"Answer it with delegate(action='answer', agent='{delegation['agent']}', request_id='{delegation['request_id']}', "
            "note=<your answer>); the delegate resumes from its checkpoint. If you cannot answer, say so in the note and it will deliver what it has.")
        return True

    def return_steer(self, ident, request_id):
        """The one instruction that hands a returned delivery to its worker, from the poll and from the worker's own
        ending alike (task_decisions.finish). It names the delivery by its return time, so each delivery is handed
        over once."""
        d = next(x for x in self.delegations(ident) if x["request_id"] == request_id)
        who = self.delegate_name(d["agent"])
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["updated"] or 0))
        return (f"{who} request {request_id} returned ({at}); read it with delegate(action='result', agent='{d['agent']}', "
                f"request_id='{request_id}'), review it with delegate(action='accept', ...) and use it ({d['purpose']}).")

    def _resolve_delegate_task(self, delegation):
        """Resolve a delegation record (`agent` handle + `request_id`) directly to `(delegate_store, task_id)`,
        working identically for foreground `parked_on` handoffs and background `scorecard` delegations."""
        delegate_role = roster.current().by_handle(delegation.get("agent") or "")
        if delegate_role is None or not delegate_role.request_table:
            return None
        folder = self.agent_dir.parent / delegate_role.name
        database = folder / "task_state" / "background" / "jobs.sqlite3"
        if not database.is_file():
            return None
        db = sqlite_db.connect(database, readonly=True, timeout=30, row_factory=None)
        try:
            table = delegate_role.request_table
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                return None
            row = db.execute(f"SELECT task FROM {table} WHERE request_id=?", (delegation.get("request_id"),)).fetchone()
        finally:
            db.close()
        if not row:
            return None
        return TaskStore(folder, delegate_role), int(row[0])

    def _delegate_last_progress(self, ident, d, stall_seen):
        ts = max(float(d.get("created") or 0), float(d.get("updated") or 0),
                 float(stall_seen.get(d["request_id"]) or 0))
        try:
            resolved = self._resolve_delegate_task(d)
            if resolved:
                w_store, w_tid = resolved
                if w_store.waiting_on_live_pids(w_tid):
                    return time.time()
                w_row = w_store.get(w_tid) or {}
                ts = max(ts, float(w_row.get("updated") or 0))
                cp = w_store.directory(w_tid) / "checkpoint.json"
                if cp.is_file():
                    ts = max(ts, cp.stat().st_mtime)
        except Exception:
            pass
        return ts

    def local_pid_alive(self, pid):
        from tabularium.core import execution_host
        return execution_host.pid_alive(pid)

    def _live_watches(self, checkpoint):
        from tabularium.core import execution_host
        live = []
        for pid in dict.fromkeys(int(p) for p in checkpoint.get("wait_for_pids") or []):
            if pid <= 0:
                continue
            if sys.platform == "win32":
                created = execution_host.process_created(pid)
                if created is None or (created and created <= (checkpoint.get("updated") or float("inf"))):
                    live.append(pid)
            elif self.local_pid_alive(pid):
                live.append(pid)
        return live

    def waiting_on_live_pids(self, ident) -> list[int]:
        """Live local OS PIDs declared in this task's checkpoint `wait_for_pids`."""
        cp_path = self.directory(ident) / "checkpoint.json"
        try:
            cp_data = json.loads(cp_path.read_text(encoding="utf-8")) if cp_path.is_file() else {}
        except (OSError, ValueError):
            return []
        return self._live_watches(cp_data)

    def poll_waiting(self):
        with self.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM tasks WHERE status=? OR (status IN ('needs_attention','finished') "
                "AND EXISTS (SELECT 1 FROM delegations d WHERE d.task=tasks.id AND d.status IN ('submitted','staged')))",
                (WAITING,))]
        for task in rows:
            ident = task["id"]
            was_waiting = (task["status"] == WAITING)
            in_flight, asked = self._refresh_delegations_detail(ident)
            cur = self.get(ident)["status"]
            if was_waiting and cur != WAITING:
                continue
            if not was_waiting and cur not in ("needs_attention", "finished"):
                continue
            if asked and self.unanswered(ident, asked):
                with self.db() as db:
                    lifecycle.move(db, ident, "wake", "queued", "Delegate asked a question; resume queued", notified=1, quiet=True)
                continue
            if was_waiting:
                cp_path = self.directory(ident) / "checkpoint.json"
                try:
                    cp_data = json.loads(cp_path.read_text(encoding="utf-8")) if cp_path.is_file() else {}
                except (OSError, ValueError):
                    cp_data = {}
                watched = [int(p) for p in (cp_data.get("wait_for_pids") or []) if int(p) > 0]
                if watched:
                    if self.waiting_on_live_pids(ident):
                        continue
                    cp_data["wait_for_pids"] = []
                    atomic_json(cp_path, cp_data)
                    self.control(task["chat"], ident, "steer",
                        f"Watched local process(es) {', '.join(str(p) for p in watched)} have exited. "
                        "Inspect their saved output/logs and continue.",
                        origin="runtime")
                    if not in_flight:
                        with self.db() as db:
                            lifecycle.move(db, ident, "wake", "queued", "Local process finished; resume queued", notified=1, quiet=True)
                        continue
            if not in_flight:
                returned = [d for d in self.delegations(ident) if d["status"] == "returned"]
                if not was_waiting and not returned:
                    continue
                pending_texts = {c["text"] for c in self.pending_controls(ident)}
                for d in returned:
                    text = self.return_steer(ident, d["request_id"])
                    if text not in pending_texts:
                        self.control(task["chat"], ident, "steer", text, origin="runtime")
                with self.db() as db:
                    lifecycle.move(db, ident, "wake", "queued", "Delegate returned; resume queued", notified=1, quiet=True)
                continue
            if not was_waiting:
                continue
            ctx_path = self.directory(ident) / "context.json"
            try:
                ctx_data = json.loads(ctx_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                ctx_data = {}
            stall_seen = ctx_data.setdefault("stall_relayed", {})
            now = time.time()
            stalled = [d for d in in_flight if now - self._delegate_last_progress(ident, d, stall_seen) > DELEGATE_MAX_WAIT_SECONDS]
            if stalled:
                for d in stalled:
                    stall_seen[d["request_id"]] = now
                    who = self.delegate_name(d["agent"])
                    self.control(task["chat"], ident, "steer",
                        f"{who} request {d['request_id']} ({d['purpose']}) has made no checkpoint or status progress for "
                        f"{DELEGATE_MAX_WAIT_SECONDS // 60} minutes while in flight. Inspect its delegate status, checkpoint, "
                        "logs, or running processes and resolve the stall (steer, rework, rescope, or cancel/replace); "
                        f"do not stop without resolving it unless {roster.owner()} must make a scope decision.",
                        origin="runtime")
                atomic_json(ctx_path, ctx_data)
                with self.db() as db:
                    lifecycle.move(db, ident, "wake", "queued", "Delegate stalled without progress; owner woken to inspect", notified=1, quiet=True)

    def activated_since(self, chat, since):
        """True when a task of this chat went to work at or after `since` (a turn's start time), however it was set
        going: the turn's "work started" claim is checked against this (lifecycle.went_to_work)."""
        with self.db() as db:
            return lifecycle.went_to_work(db, chat, since)

    def mailing(self, chat, wanted):
        """The task under way in this chat whose brief, or an instruction or answer added since, names one of these
        email addresses, or None: that task sends its own email. The runtime's own work and measurement runs send none."""
        from tabularium.learning import trials
        with self.db() as db:
            rows = [dict(r) for r in db.execute(
                f"SELECT id,request FROM tasks WHERE chat=? AND status IN ({','.join('?' * len(lifecycle.IN_FLIGHT))}) ORDER BY id DESC",
                (chat, *lifecycle.IN_FLIGHT))]
            added = {row["id"]: [r["text"] for r in db.execute(
                "SELECT text FROM controls WHERE task=? AND coalesce(origin, 'owner')<>'runtime'", (row["id"],))] for row in rows}
        for row in rows:
            path = self.directory(row["id"]) / "context.json"
            context = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            said = " ".join([row["request"] or "", *added[row["id"]]]).lower()
            if not trials.isolated(context) and not meta(row["request"], context) and any(a in said for a in wanted):
                return row["id"]
        return None

    def newest(self, chat):
        """The highest task id for the chat, or 0."""
        with self.db() as db:
            return db.execute("SELECT COALESCE(MAX(id),0) FROM tasks WHERE chat=?", (chat,)).fetchone()[0]

    def status(self, chat):
        """The ten most recent real pieces of work in this chat, plus at most one in-flight measurement run so
        the dashboard's Live Now reflects an active trial/benchmark worker without letting a 50-run trial queue
        evict real owner tasks from the 10-task window."""
        real_rows = []
        active_eval = None
        queued_eval = None
        with self.db() as db:
            for r in db.execute("SELECT * FROM tasks WHERE chat=? ORDER BY id DESC", (chat,)):
                context = self.task_context(r["id"])
                if context.get("trial") or context.get("eval"):
                    if r["status"] in ("starting", "running", "cancelling", "pausing") and active_eval is None:
                        active_eval = dict(r)
                    elif r["status"] in lifecycle.IN_FLIGHT and queued_eval is None:
                        queued_eval = dict(r)
                    continue
                if len(real_rows) < 10:
                    real_rows.append(dict(r))
                if len(real_rows) == 10 and active_eval is not None:
                    break
        chosen_eval = active_eval or queued_eval
        rows = sorted(real_rows + ([chosen_eval] if chosen_eval else []), key=lambda x: x["id"], reverse=True)
        for row in rows:
            row["for_caller"] = self.for_caller(row["id"])
            row["delegations"] = self.delegations(row["id"])
            if row["delegations"]:
                row["delegation_note"] = "Check these: unread requests block the worker's delivery."
            if row["status"] == WAITING:
                row["waiting_note"] = (f"Parked (no worker slot held) until the in-flight delegate returns; polled every "
                                       f"{DELEGATE_POLL_SECONDS}s, auto-resumes, needs_attention after {DELEGATE_MAX_WAIT_SECONDS // 60} min.")
            folder = self.directory(row["id"])
            result = folder / "result.txt"
            row["result_file"] = str(result) if result.exists() else None
            row["result_exists"] = result.exists()
            row["result_saved_at"] = result.stat().st_mtime if result.exists() else None
            row["worker_alive"] = self.lease_busy(row["id"]) if row["status"] in ("starting", "running", "cancelling", "pausing") else False
            row["evidence_directory"] = str(folder / "task_state" / "actions")
            row["evidence_note"] = "Saved answer is not verified task completion; inspect action outcomes and artifacts."
            review = (self.completion(row["id"]) or {}).get("review")
            if review:
                row["independent_review"] = review

            health = self.directory(row["id"]) / "task_state" / "health.json"
            if health.exists():
                try:
                    row["progress"] = json.loads(health.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        return rows

    def overview(self, chat):
        """What background_task(status) returns: one short row per recent task. The full rows from status() carry every
        brief in full (23 KB for ten tasks on 2026-10-12), and stale text inside an old brief came back as if it were
        current state. The brief, actions and result stay one call away in evidence()."""
        def when(ts):
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else None
        rows = []
        for row in self.status(chat):
            first = (row.get("request") or "").strip().splitlines()
            label = first[0] if first else ""
            item = {"id": row["id"], "status": row["status"],
                    "label": label[:100] + ("..." if len(label) > 100 else ""),
                    "created": when(row.get("created")), "updated": when(row.get("updated")),
                    "result_saved": bool(row.get("result_exists"))}
            live = self.live(chat, row["id"])
            item["observed_state"] = live["state"]
            item["worker_alive"] = live["worker_owned"]
            item["heartbeat_current"] = live["heartbeat_current"]
            if row.get("note"):
                item["note"] = str(row["note"])[:160]
            for key in ("delegation_note", "waiting_note"):
                if row.get(key):
                    item[key] = row[key]
            rows.append(item)
        with self.db() as db:      # stopped tasks he moved past: one line each, so one can be found and resumed
            aside = [{"id": r["id"], "status": r["status"], "label": self.label(dict(r))[:100], "stopped": when(r["updated"])}
                     for r in db.execute("SELECT * FROM tasks WHERE chat=? AND set_aside IS NOT NULL ORDER BY id DESC", (chat,))
                     if r["id"] not in {row["id"] for row in rows}]
        out = {"tasks": rows, "detail": "task_evidence(id) for a task's full brief, actions and result."}
        if aside:
            out["set_aside"] = aside
        return out

    def evidence(self, chat, ident, limit=8):
        task = self.get(ident)
        if task["chat"] != chat:
            raise ValueError("Task belongs to another chat.")
        folder = self.directory(ident)
        counts, recent = {}, []
        paths = sorted((folder / "task_state" / "actions").glob("*.json"), reverse=True)
        for path in paths:
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            status = item.get("status", "unknown")
            counts[status] = counts.get(status, 0) + 1
            if len(recent) < min(20, max(1, int(limit))):
                recent.append({"tool": item.get("tool"), "status": status, "record": str(path),
                               "saved_at": path.stat().st_mtime})
        task.update(worker_alive=self.lease_busy(ident) if task["status"] in lifecycle.WORKING else False,
                    action_counts=counts, recent_actions=recent,
                    result_file=str(folder / "result.txt") if (folder / "result.txt").exists() else None,
                    interpretation="finished action means the tool returned, not that its requested outcome succeeded. Read the record and verify artifacts; started-only actions have unknown outcomes.")
        return task

    def lease_busy(self, ident):
        return lease_busy(self.directory(ident) / "worker.lock")

    def owner_alive(self, ident):
        proc = self.processes.get(ident)
        return bool(proc is not None and proc.poll() is None) or self.lease_busy(ident)

    def checkpoint(self, chat, ident, completed, next_action, evidence, blocker="", estimate_effective_tokens=None, items_done=None,
                   plan=None, estimate_turns=None, done_when="", task_type="", lesson="",
                   facts=None, guesses=None, decisions=None, completion_items=None, wait_for_pids=None):
        task=self.get(ident)
        if task["chat"] != chat:
            raise ValueError("Task belongs to another chat.")
        value={"completed":completed,"next_action":next_action,"evidence":evidence,
               "blocker":blocker,"updated":time.time()}
        previous = {}
        try:
            previous = json.loads((self.directory(ident)/"checkpoint.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if wait_for_pids is not None:
            value["wait_for_pids"] = [int(p) for p in wait_for_pids if int(p) > 0]
        elif previous.get("wait_for_pids"):
            alive = self._live_watches(previous)
            if alive:
                value["wait_for_pids"] = alive
        # Feasibility estimate and completed items persist across checkpoints unless restated.
        if estimate_effective_tokens is not None:
            value["estimate_effective_tokens"] = int(estimate_effective_tokens)
        elif previous.get("estimate_effective_tokens") is not None:
            value["estimate_effective_tokens"] = previous["estimate_effective_tokens"]
        value["items_done"] = sorted({int(i) for i in (items_done if items_done is not None else previous.get("items_done") or [])})
        # The plan (plan-first regime, 2026-10-08) persists like the estimate; a new one replaces it whole.
        # Ledger (Magentic-One task ledger, 2026-10-08): facts established, guesses still open, decisions with their owner
        # (the owner's name or the coordinator's, then a colon). Each list replaces the previous one whole when given, so the checkpoint is the current truth.
        bad = unquoted_owner_decisions(decisions)
        if bad:
            raise ValueError(roster.fill(_DECISION_QUOTE_RULE) + " Offending: " + bad)
        for key, given in (("plan", plan), ("estimate_turns", estimate_turns), ("done_when", done_when), ("task_type", task_type),
                           ("facts", facts), ("guesses", guesses), ("decisions", decisions)):
            if given:
                value[key] = given
            elif previous.get(key):
                value[key] = previous[key]
        from tabularium.records import verification   # All checkpoint validation precedes the durable declaration; progress is no longer its owner.
        if completion_items is not None:
            if not isinstance(completion_items, list):
                raise ValueError("completion_items must be a list.")
            if completion_items:
                verification.declare(self, ident, completion_items)
        atomic_json(self.directory(ident)/"checkpoint.json",value)
        if lesson.strip():
            from tabularium.learning.learning import propose, similar
            earlier = similar(self.agent_dir, chat, lesson)           # before propose, or it would match itself
            value["candidate_lesson"] = propose(self.agent_dir, chat, lesson,
                str(self.directory(ident) / "checkpoint.json"), value.get("task_type") or "other")
            if earlier and earlier != value["candidate_lesson"]:
                value["repeat_lesson"] = {"key": earlier, "time": time.time()}
                value["lesson_note"] = roster.fill(_REPEAT_NOTE).format(key=earlier)
            atomic_json(self.directory(ident)/"checkpoint.json", value)
        return dict(saved=True, task=ident, **{k: value[k] for k in ("candidate_lesson", "repeat_lesson", "lesson_note") if k in value})

    def repeat_lesson_open(self, ident):
        """The repeated-lesson note for the dashboard's task segment when a lesson restated an earlier candidate this task;
        information for the owner, never an authorization to change a method (2026-10-10)."""
        try:
            rep = json.loads((self.directory(ident)/"checkpoint.json").read_text(encoding="utf-8")).get("repeat_lesson") or {}
        except (OSError, ValueError):
            return ""
        key = rep.get("key") if isinstance(rep, dict) else None
        return f"lesson restates candidate {key}; propose the skill edit to {roster.owner()}" if key else ""

    def route_line(self, ident):
        """'[Route] provider/billing N turns; ...' from the task's usage events, so the reader sees which model did the work."""
        from collections import Counter
        from tabularium.records.task_cost import query_task_usage
        rows = query_task_usage(self.directory(ident), ("provider", "billing"), kinds=("response",), order_by="")
        if not rows:
            return ""
        counts = Counter((p, b) for p, b in rows)
        return "[Route] " + "; ".join(f"{p}/{b} {n} turns" for (p, b), n in counts.most_common())

    def lessons(self, chat, task_type="", skills=(), limit=6, query=""):
        """Open lessons as labelled hints: applied ones to check on this task, proposals awaiting the owner, candidates
        (the owner, 2026-10-10: a lesson the agent wrote yesterday should reach it today, marked as unapproved)."""
        from tabularium.learning.learning import hints
        return hints(self.agent_dir, chat, task_type, limit, query=query)

    def unfinished_actions(self, ident):
        """Action records that started and never finished: their outcome is unknown, so a rerun could repeat them."""
        folder = self.directory(ident) / "task_state" / "actions"
        out = []
        for path in sorted(folder.glob("*.json")) if folder.exists() else []:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if record.get("status") == "started":
                out.append(record.get("tool", "?"))
        return out

    def archive_episode(self, ident, messages, reason):
        """Persist a finished episode's raw conversation on disk before starting the next episode cleanly."""
        folder = self.directory(ident) / "task_state" / "episodes"
        folder.mkdir(parents=True, exist_ok=True)
        num = len(list(folder.glob("episode_*.json"))) + 1
        path = folder / f"episode_{num:03d}.json"
        atomic_json(path, {"episode": num, "reason": str(reason), "saved_at": time.time(),
                           "message_count": len(messages), "messages": messages})
        return num, path

    def _recent_owner_chat_block(self, chat, *, limit=8, max_age_seconds=43200) -> str:
        """Compact read-only excerpt of recent conversational owner turns from `inbox.sqlite3` so background workers
        never start blind to instructions the owner stated minutes earlier in chat."""
        inbox_path = Path(self.agent_dir) / "task_state" / "inbox.sqlite3"
        if not inbox_path.is_file():
            return ""
        from tabularium.memory import memory_store
        cutoff = time.time() - max_age_seconds
        lines = []
        try:
            with closing(sqlite_db.connect(inbox_path, readonly=True, timeout=5)) as db:
                rows = db.execute(
                    "SELECT payload, created FROM jobs WHERE chat=? AND created>=? ORDER BY id DESC LIMIT ?",
                    (int(chat), cutoff, int(limit) * 3),
                ).fetchall()
            for r in rows:
                payload = json.loads(r["payload"] or "{}")
                if payload.get("channel") == "button":
                    continue
                txt = " ".join(str(payload.get("text") or payload.get("caption") or "").split()).strip()
                if not txt or txt.startswith(("/", "Skill edit lesson-", "Harness edit lesson-", "Harness release lesson-")):
                    continue
                if memory_store.contains_secret(txt):
                    continue
                ts = time.strftime("%H:%M", time.localtime(float(r["created"] or time.time())))
                lines.append(f"- [{ts}] {txt[:400]}")
                if len(lines) >= limit:
                    break
        except Exception:
            return ""
        if not lines:
            return ""
        lines.reverse()
        return "[Recent owner messages in this chat (verbatim context, oldest first):\n" + "\n".join(lines) + "\n]"

    def episode_seed(self, ident, chat, memory_seed=(), *, continuation=False):
        """Build the clean starting message list for an initial or rolled-over worker episode."""
        task = self.get(ident)
        folder = self.directory(ident)
        ctx_path = folder / "context.json"
        context = json.loads(ctx_path.read_text(encoding="utf-8")) if ctx_path.exists() else {"context": ""}
        ctx = str(context.get("context") or "")
        if (context.get("eval") or {}).get("benchmark") or context.get("trial"):
            ctx += f"\nEvaluation output directory: {folder / 'trial_output'}. Write the requested deliverables there."
        from tabularium.learning.learning import task_type_for
        from tabularium.records.task_decisions import record_only
        is_isolated = bool(context.get("trial") or (context.get("eval") or {}).get("benchmark"))
        # A trial arm gets no lesson hints: the proposed edit is the only difference between its two runs.
        lessons = "" if is_isolated else self.lessons(chat, task_type_for(task["request"]), query=task["request"])
        lesson_block = ("\n\nLessons from earlier tasks, each labelled with its status:\n" + lessons) if lessons else ""
        if not is_isolated and not record_only(task["request"], context):
            recent_chat = self._recent_owner_chat_block(chat)
            if recent_chat:
                lesson_block += "\n\n" + recent_chat
            try:
                from tabularium.memory import work_facts
                shared_facts = work_facts.format_block(
                    self.agent_dir,
                    task["request"],
                    limit=10,
                    exclude_agent=Path(self.agent_dir).resolve().name,
                )
                if shared_facts:
                    lesson_block += "\n\n" + shared_facts
            except Exception:
                pass
        if not continuation:
            prompt = task["request"] + "\n\nTask context:\n" + ctx + lesson_block
        else:
            prompt = (
                "Continue from the current task contract, settled action receipts, and proof status in this fresh session. "
                "Prior episode transcripts are archived on disk; do not repeat completed side effects or resend emails."
                + ("\n\nTask context:\n" + ctx if ctx else "")
                + lesson_block
            )
        return list(memory_seed) + [{"role": "user", "content": prompt}]

    def settled_actions_summary(self, ident, limit=40):
        """Compact summary of settled mutating, check, and external actions plus touched git working tree state."""
        folder = self.directory(ident) / "task_state" / "actions"
        entries, repos = [], []
        for path in sorted(folder.glob("*.json")) if folder.exists() else []:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            tool = record.get("tool", "")
            inputs = record.get("inputs") if isinstance(record.get("inputs"), dict) else {}
            if tool in ("write_file", "edit_file", "run_checks"):
                raw_target = inputs.get("cwd") if tool == "run_checks" else inputs.get("path")
                if raw_target:
                    try:
                        p = Path(str(raw_target)).resolve()
                        for cand in ([p] if p.is_dir() else []) + list(p.parents):
                            if (cand / ".git").exists():
                                if cand not in repos:
                                    repos.append(cand)
                                break
                    except OSError:
                        pass
            if tool in READ_ONLY_ACTIONS:
                continue
            item = {"tool": tool, "status": record.get("status", "?")}
            for field in ("path", "cwd", "kind", "target", "task_id", "item", "requirement_id", "to", "action", "command"):
                if inputs.get(field) is not None:
                    item[field] = str(inputs[field])[:160]
            raw_res = record.get("result")
            parsed = None
            if isinstance(raw_res, str) and raw_res.startswith("{"):
                try:
                    parsed = json.loads(raw_res)
                except ValueError:
                    parsed = None
            if isinstance(parsed, dict):
                for k in ("exit", "passed", "status", "reused", "exists", "bytes", "archive"):
                    if k in parsed:
                        item[k] = parsed[k]
            elif record.get("error"):
                item["error"] = str(record["error"])[:160]
            elif raw_res is not None:
                item["outcome"] = str(raw_res)[:160]
            entries.append(item)
        parts = []
        if entries:
            if len(entries) > limit:
                parts.append(f"Earlier settled actions omitted: {len(entries) - limit}")
            parts.extend(json.dumps(e, ensure_ascii=False) for e in entries[-limit:])
        for repo in repos[:3]:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo), "status", "--short"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode == 0:
                    lines = proc.stdout.strip().splitlines()[:30]
                    parts.append(f"Git working tree ({repo}): " + ("; ".join(lines) if lines else "clean"))
            except (OSError, subprocess.SubprocessError):
                pass
        return "\n".join(parts)

    def retry_interrupted(self):
        """Requeue a worker that crashed (status interrupted by a worker error) when its own records show nothing
        started-but-unfinished, at most twice with backoff. Replaces the read_only mode: the evidence decides whether
        a rerun is safe, not a label chosen at the start. A stop this method will not rerun is recorded as a failure
        for report_worker_failures; a crash that reruns itself is never announced (2026-10-31, task 421: the notice
        reached the owner's phone and the task was running again before he read it)."""
        with self.db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM tasks WHERE status='interrupted'")]
        for task in rows:
            if self.owner_alive(task["id"]) or self.decisions(task["chat"], task["id"]):
                continue
            if not str(task.get("note", "")).startswith("Worker error"):
                continue                                   # stopped by a guard or an abrupt exit: final at the move, never rerun
            path = self.directory(task["id"]) / "context.json"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.failed_for_good(task)
                continue
            if data.get("trial"):
                self.failed_for_good(task)  # Failed experimental attempts count; retries would bias the comparison.
                continue
            retries = data.get("retries", 0)
            if retries >= 2:
                self.failed_for_good(task)
                continue
            if time.time() - task["updated"] < 30 * (retries + 1):
                continue
            pending = self.unfinished_actions(task["id"])
            if pending:
                note = f"Worker error; not rerun automatically: {pending[-1]} started and never reported. Inspect, then resume."
                with self.db() as db:
                    db.execute("UPDATE tasks SET note=? WHERE id=? AND status='interrupted'", (note, task["id"]))
                self.failed_for_good(dict(task, note=note))
                continue
            data["retries"] = retries + 1
            atomic_json(path, data)
            with self.db() as db:
                lifecycle.move(db, task["id"], "recover", "queued",
                               "Recovery queued: worker crashed with no unfinished external action", quiet=True)

    def pause_running(self):
        """A release drains: every worker is asked to stop at its next safe point; its task is queued again once it has
        (2026-11-14: a release waited an hour behind one engineering worker, twice, until the task was cancelled by hand)."""
        with self.db() as db:
            rows = [r[0] for r in db.execute("SELECT id FROM tasks WHERE status IN ('starting','running')")]
            for ident in rows:
                lifecycle.move(db, ident, "pause", "pausing", "Pausing for a release at the next safe point.", quiet=True)
        return rows

    def note_self_work(self, ident, folder):
        """A coordinator's own worker wrote a file outside the agent's folder: the task says so on the dashboard
        (2026-11-15, the owner: engineering is for the engineer; the exception is visible, never forbidden)."""
        with self.db() as db:
            db.execute("UPDATE tasks SET self_work=? WHERE id=? AND (self_work IS NULL OR self_work='')", (str(folder), int(ident)))

    def failed_for_good(self, task):
        """Record a stop that no automatic rerun will lift; report_worker_failures tells the owner once."""
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO worker_failures(task,note,created) VALUES (?,?,?)",
                       (int(task["id"]), task.get("note", ""), time.time()))

    def worker_limit(self):
        toml_path = self.agent_dir / "agent.toml"
        try:
            st = toml_path.stat()
            cached = getattr(self, "_worker_limit_cache", None)
            if cached and cached[0] == st.st_mtime_ns:
                return cached[1]
            import tomllib
            cfg = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            val = cfg.get("workers")
            limit = max(1, min(16, int(val))) if isinstance(val, int) and not isinstance(val, bool) and val > 0 else self.role.workers
            self._worker_limit_cache = (st.st_mtime_ns, limit)
            return limit
        except (OSError, ValueError):
            return self.role.workers

    def stop_stalled(self):
        """A worker past its own health deadline by more than STALL_GRACE seconds is hung (a model call that never
        returns, 2026-10-10): terminate its tree and mark the task interrupted; retry_interrupted resumes it."""
        with self.db() as db:
            rows = db.execute("SELECT id,status,attempt FROM tasks WHERE pid IS NOT NULL AND status='running'").fetchall()
        for row in rows:
            ident = row["id"]
            try:
                health = json.loads((self.directory(ident) / "task_state" / "health.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (worker_stalled(health, time.time()) and self.lease_busy(ident)
                    and health.get("pid") == self.get(ident).get("pid")):
                from tabularium.core import execution_host
                execution_host.kill_tree(health["pid"])
                self.move(
                    ident,
                    "stop",
                    "interrupted",
                    f"Worker stopped at {health.get('phase')}: no progress past its deadline. "
                    "Saved tool outcomes must be checked before repeating an action.",
                    quiet=True,
                    status_in=("running",),
                    attempt_is=row["attempt"],
                )
                self.processes.pop(ident, None)

    def reap_orphans(self):
        """Reconcile durable task state with the same lease used by launch and workers."""
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        db.row_factory = sqlite3.Row
        try:
            rows = list(db.execute("SELECT id,status,updated,attempt FROM tasks WHERE status IN ('starting','running','cancelling','pausing')"))
        finally:
            db.close()
        for row in rows:
            ident = row["id"]
            if row["status"] == "starting" and time.time() - row["updated"] < 30:
                continue
            if not self.owner_alive(ident):
                self.move(
                    ident,
                    "cancel" if row["status"] == "cancelling" else "stop",
                    "cancelled" if row["status"] == "cancelling" else "interrupted",
                    "Worker exited; inspect saved evidence before resume.",
                    quiet=True,
                    status_in=(row["status"],),
                    attempt_is=row["attempt"],
                )
                self.processes.pop(ident, None)

    def launch(self, row):
        """Spawn the worker process for a claimed row."""
        ident = row["id"]
        current = self.get(ident)
        if current.get("attempt") != row["attempt"] or current["status"] != "starting":
            return
        if (self.agent_dir / "task_state" / "drain").exists():
            self.move(ident, "defer", "queued", "Launch deferred until manager restart", quiet=True)
            return
        directory = self.directory(ident)
        env = child_env(**{self.role.env_var: str(ident)})
        try:
            with (directory / "worker.log").open("ab") as output:
                argv = [sys.executable, "-m", "tabularium", "worker", str(ident), "--agent", str(self.agent_dir),
                        "--role", self.role.name, "--attempt", row["attempt"]]
                proc = subprocess.Popen(argv,
                                        cwd=self.agent_dir, env=env, stdout=output, stderr=subprocess.STDOUT,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.processes[ident] = proc
        except Exception as exc:
            self.move(ident, "stop", "interrupted", "Could not start worker: " + type(exc).__name__, quiet=True)

    def launch_next(self):
        """Claim the oldest queued task if a slot is free and start its worker; the task id, or None."""
        row = self.claim_next()
        if row:
            self.launch(row)
            return row["id"]
        return None

    def claim_next(self):
        """Reserve one launch identity atomically. A held lease occupies a slot regardless of task status."""
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            if (self.agent_dir / "task_state" / "drain").exists():
                return None
            rows = [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY id")]
            by_id = {r["id"]: r for r in rows}
            owners = {r["id"] for r in rows if self.owner_alive(r["id"])}
            occupied = owners | {r["id"] for r in rows if r["status"] in ("starting", "running", "cancelling", "pausing")}
            queued = [r for r in rows if r["status"] == "queued" and r["id"] not in owners]
            # Two lanes: the owner's work has the worker slots; runtime work (diagnoses, trials, eval reruns) has one lane
            # of its own, so neither waits behind the other.
            is_meta = lambda r: meta(r["request"], self.task_context(r["id"]))
            real_busy = sum(1 for i in occupied if not is_meta(by_id[i]))
            meta_busy = len(occupied) - real_busy
            row = next((r for r in queued if not is_meta(r)), None) if real_busy < self.worker_limit() else None
            meta_cap = 2 if real_busy == 0 else 1
            if row is None and meta_busy < meta_cap:
                row = next((r for r in queued if is_meta(r)), None)
            if row is None:
                return None
            row["attempt"] = uuid.uuid4().hex
            lifecycle.move(db, row["id"], "claim", "starting", notified=None, attempt=row["attempt"], pid=None)
            db.commit()
            return row
        finally:
            db.close()

    def report_worker_failures(self, send):
        """One plain notice when an owner-facing background task has stopped for good (retry_interrupted will not rerun it),
        acknowledged only after sending succeeds. Caller-owned tasks (`for_caller`: delegated requests, trials, diagnoses,
        worktree harness builds) record their failure on the dashboard/caller ledger without messaging the owner's chat."""
        from tabularium.core.agent_runtime import runtime_words
        db = sqlite_db.connect(self.database, timeout=30, row_factory=None)
        db.row_factory = sqlite3.Row
        try:
            rows = list(db.execute("SELECT f.task,f.note,t.chat,t.request,t.status FROM worker_failures f "
                                   "JOIN tasks t ON t.id=f.task WHERE f.notified=0"))
            for row in rows:
                task = dict(row)
                if self.for_caller(task["task"], db=db):
                    db.execute("UPDATE worker_failures SET notified=1 WHERE task=?", (task["task"],))
                    db.commit()
                    continue
                kind = "worker_failed_declined" if DECLINED_NOTE in (task["note"] or "") else "worker_failed"
                msg = runtime_words(kind, task.get("request") or "", label=self.label(task), task=task["task"])
                delivered = send(task["chat"], msg)
                if delivered is False:
                    raise OSError("Worker failure notification was not delivered")
                db.execute("UPDATE worker_failures SET notified=1 WHERE task=?", (task["task"],))
                db.commit()
        finally:
            db.close()

    def tick(self, send, trial_send=None):
        self.retry_interrupted()
        if time.time()-self.last_monitor>60:
            self.last_monitor=time.time()
            self.projects.monitor(send,self)
        if time.time() - self.last_delegate_poll > DELEGATE_POLL_SECONDS and not (
                self.delegate_poll_thread and self.delegate_poll_thread.is_alive()):
            self.last_delegate_poll = time.time()
            # Off the 2-second monitor loop: a status subprocess can take tens of seconds.
            self.delegate_poll_thread = threading.Thread(target=self.poll_waiting, daemon=True, name="delegate-poll")
            self.delegate_poll_thread.start()
        for ident, proc in list(self.processes.items()):
            if proc.poll() is not None and self.get(ident)["status"] not in lifecycle.WORKING:
                self.processes.pop(ident, None)
        with self.db() as db:
            active = [dict(r) for r in db.execute("SELECT * FROM tasks WHERE status IN ('starting','running','cancelling','pausing')")]
        for task in active:
            ident = task["id"]
            proc = self.processes.get(ident)
            if task["status"] == "cancelling" and proc and proc.poll() is None:
                # Only terminate the process object launched by this manager, including reader children.
                from tabularium.core import execution_host
                execution_host.kill_tree(proc.pid)
            dead = (proc is not None and proc.poll() is not None and not self.lease_busy(ident))
            if proc is None and time.time() - task["updated"] > 30:
                dead = not self.lease_busy(ident)
            if dead and task["status"] == "pausing":
                self.move(
                    ident,
                    "paused",
                    "queued",
                    "Paused for a release; resumes on the new build.",
                    quiet=True,
                    status_in=("pausing",),
                    attempt_is=task.get("attempt"),
                )
                self.processes.pop(ident, None)
            elif dead:
                self.move(
                    ident,
                    "cancel" if task["status"] == "cancelling" else "stop",
                    "cancelled" if task["status"] == "cancelling" else "interrupted",
                    "Worker stopped. Saved tool outcomes must be checked before repeating an action.",
                    quiet=True,
                    status_in=(task["status"],),
                    attempt_is=task.get("attempt"),
                )
                self.processes.pop(ident, None)
        self.stop_stalled()
        self.reap_orphans()
        from tabularium.learning import trials
        from tabularium.learning import lesson_cases
        trials.reconcile(self, trial_send or send)
        lesson_cases.reconcile(self)
        self.report_worker_failures(send)
        self.launch_next()
        with self.db() as db:
            notices = [dict(r) for r in db.execute("SELECT * FROM tasks WHERE status NOT IN ('queued','starting','running','cancelling','pausing') AND notified=0")]
        for task in notices:
            if self.lease_busy(task["id"]):
                continue  # A decision may be durable before its worker has saved the final result.
            if task["status"] == "interrupted":
                continue  # failure ledger owns crash delivery, including delegated work
            if task["status"] in ("cancelled", "superseded"):
                with self.db() as db:
                    db.execute("UPDATE tasks SET notified=1 WHERE id=?", (task["id"],))
                continue
            # Delivery ownership is checked here for every state producer, including atomic decision transitions.
            context = self.task_context(task["id"])
            if self.for_caller(task["id"], context):             # reports to the caller, not the chat
                with self.db() as db:
                    db.execute("UPDATE tasks SET notified=1 WHERE id=?", (task["id"],))
                continue
            result = self.directory(task["id"]) / "result.txt"
            if result.exists() and task["status"] in ("finished", "needs_attention", "needs_answer", "capped", "infeasible"):
                text = result.read_text(encoding="utf-8")
            elif task["status"] in ("finished", "needs_attention", "needs_answer", "capped"):
                text = task["note"]
            else:
                from tabularium.core.agent_runtime import runtime_words
                text = runtime_words("task_stopped", task.get("request") or "")
            verdict = self.completion(task['id']) or {}
            unconfirmed = (verdict.get('review') or {}).get('unconfirmed')
            if unconfirmed and task["status"] == "needs_attention":
                # The runtime's own words under the worker's, and only here: a reviewer who did not do the work
                # disproved a point and the repair turns did not settle it (delivery_review, 2026-12-30).
                from tabularium.core.agent_runtime import runtime_words
                text = text + "\n\n" + runtime_words("review_unconfirmed", text, findings=unconfirmed)
            decision = verdict.get('decision_id', 0)
            if decision and any(d['id'] == decision for d in self.decisions(task['chat'])):
                from tabularium.core.reply_envelope import Reply
                text = Reply(text, decision_id=decision)
            quoted = context.get("message_id")                 # the result quotes its request when the owner has moved on
            delivered = send(task["chat"], text, quoted) if quoted else send(task["chat"], text)
            if delivered is False:
                raise OSError("Task result notification was not delivered")
            with self.db() as db:
                db.execute("UPDATE tasks SET notified=1 WHERE id=?", (task["id"],))

    def monitor(self, send, trial_send=None):
        self.monitoring = True          # start() may launch directly once the queue is being served
        def loop():
            while True:
                try:
                    self.tick(send, trial_send=trial_send)
                except Exception as exc:
                    print("[background] monitor:", type(exc).__name__)
                time.sleep(2)
        threading.Thread(target=loop, daemon=True, name="background-monitor").start()

_DECISION_QUOTE_RULE = ("A decision labelled '{owner}:' must contain his words in quotation marks; "
                        "otherwise label it '{coordinator}:' (your assumption) or 'System:' (a runtime rule).")
QUOTE_MARKS = ('"', '\u201c', '\u201d', '\u300c', '\u300d', '\u00ab', '\u00bb')

def __getattr__(name):
    """REPEAT_NOTE and DECISION_QUOTE_RULE, with the installation's names in them."""
    if name in ("REPEAT_NOTE", "DECISION_QUOTE_RULE"):
        return roster.fill(globals()["_" + name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def unquoted_owner_decisions(decisions):
    """Comma-joined decisions labelled with the owner's name that carry no quoted words; '' when all are fine."""
    items = decisions if isinstance(decisions, (list, tuple)) else ([decisions] if decisions else [])
    bad = [str(d).strip() for d in items
           if re.match(r"\s*" + re.escape(roster.owner()) + r"\s*:", str(d), re.I) and not any(q in str(d) for q in QUOTE_MARKS)]
    return "; ".join(b[:80] for b in bad)

def unquoted_owner_lines(text):
    """Same check over the lines of a brief."""
    label = re.compile(r"\s*(-\s*)?" + re.escape(roster.owner()) + r"\s*:", re.I)
    return unquoted_owner_decisions([re.sub(r"^\s*-\s*", "", l) for l in (text or "").splitlines() if label.match(l)])



def skill_output_contracts(store, ident, agent):
    """[(skill name, its '## Output' section)] for every skill this task loaded, in load order."""
    names = []
    folder = store.directory(ident) / "task_state" / "actions"
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("tool") == "skill" and record.get("status") == "finished":
            name = (record.get("inputs") or {}).get("name")
            if name and name not in names:
                names.append(name)
    if not names:
        return []
    try:
        skills = agent.discover_skills()
    except Exception:
        return []
    out = []
    for name in names:
        body = (skills.get(name) or {}).get("body", "")
        head = re.search(r"^## Output\b.*$", body, re.M)
        if not head:
            continue
        section = body[head.start():]
        nxt = re.search(r"^## ", section[head.end() - head.start():], re.M)
        if nxt:
            section = section[:head.end() - head.start() + nxt.start()]
        out.append((name, section.strip()))
    return out


def worker(ident, agent_dir, role, attempt=None):
    store = TaskStore(agent_dir, role)
    folder = store.directory(ident)
    lease = WorkerLease(folder / "worker.lock")
    if not lease.acquire():
        return  # Another worker owns the task; never overwrite its state or its PID.
    try:
        task = store.get(ident)
        if attempt is None:
            # A pre-upgrade manager may have spawned us while draining. Adopt only its unclaimed row,
            # under the OS lease, and assign the same identity every new launch requires.
            if task.get("attempt") is not None or task["status"] != "starting":
                return
            attempt = uuid.uuid4().hex
            db = sqlite_db.connect(store.database, timeout=30, row_factory=None)
            try:
                changed = db.execute("UPDATE tasks SET attempt=? WHERE id=? AND attempt IS NULL AND status='starting'",
                                     (attempt, ident)).rowcount
                db.commit()
            finally:
                db.close()
            if not changed:
                return
        elif task.get("attempt") != attempt:
            return
        store.worker_attempt = attempt
        if task["status"] == "cancelling":
            store.move(ident, "cancel", "cancelled", "Cancelled before model execution.")
            return
        with store.db() as db:
            from tabularium.ops import release
            claimed = lifecycle.move(db, ident, "run", "running", "Worker started", notified=None, quiet=True,
                                     attempt_is=attempt, pid=os.getpid(), release=release.commit())
        if not claimed:
            return
        try:
            from tabularium.learning import trials
            task_context = json.loads((folder / "context.json").read_text(encoding="utf-8")) if (folder / "context.json").exists() else {}
            trials.prepare_worker(task_context, folder)          # a trial arm reads the edited skill, before the agent loads
            from tabularium.agents import build
            agent = build(store.agent_dir, store.role.name)
            chat = task["chat"]
            agent.load_model_prefs(chat)
            agent._background = store
            if trials.isolated(task_context):
                trials.scope(agent, task_context)
            agent._inbox.active_job = ident
            agent._inbox.active_chat = chat
            agent._inbox.local.job = ident
            saved = agent._conversation_path(chat).exists()
            messages = agent.load_conversation(chat)
            if not saved:
                messages = store.episode_seed(ident, chat, messages)
            elif (getattr(agent, "BACKGROUND_TASK_ID", "") and callable(getattr(agent, "load_memory_context", None))
                  and any(isinstance(m.get("content"), list) for m in messages)):
                serialised = agent._serialise_messages(messages)
                answering = any(u["text"].startswith("Decision #") and "answered." in u["text"] for u in store.pending_controls(ident))
                if answering and len(json.dumps(serialised, ensure_ascii=False)) <= getattr(agent, "WORKER_REQUEST_BYTES", 160_000) // 2:
                    from tabularium.learning.learning import task_type_for
                    lessons = "" if task_context.get("trial") else store.lessons(chat, task_type_for(task["request"]))
                    messages.append({"role": "user", "content": "Continue from the current task contract and its proof status. Inspect actions with missing outcomes before repeating them; never automatically resend emails." + ("\n\nLessons from earlier tasks, each labelled with its status:\n" + lessons if lessons else "")})
                else:
                    store.archive_episode(ident, serialised, "worker_restart")
                    messages = store.episode_seed(ident, chat, agent.load_memory_context(), continuation=True)
            else:
                from tabularium.learning.learning import task_type_for
                lessons = "" if task_context.get("trial") else store.lessons(chat, task_type_for(task["request"]))
                messages.append({"role": "user", "content": "Continue from the current task contract and its proof status. Inspect actions with missing outcomes before repeating them; never automatically resend emails." + ("\n\nLessons from earlier tasks, each labelled with its status:\n" + lessons if lessons else "")})
            agent.conversations[chat] = messages
            agent.save_conversation(chat)
            agent.SYSTEM_PROMPT = agent.SYSTEM_PROMPT + (
                "\nYour final response goes directly to the user as a normal chat message. "
                "Use your own established persona and the user's conversational language. "
                "Start with the actual outcome and name the subject naturally when needed. "
                "Do not recite the internal task prompt, task number, status label or workflow. "
                "If blocked, say what you could not do, the practical reason, and the next useful step. "
                "Translate internal errors into plain language; quote diagnostics only when the user asks "
                "or the exact detail is needed to act. Never say finished or done unless the requested "
                "work actually succeeded. Do not promise recovery unless it has actually been started. "
                "Keep relevant findings, evidence and deliverables; avoid an administrative preamble."
            )
            if trials.isolated(task_context):
                agent.SYSTEM_PROMPT = trials.worker_prompt(task_context, agent.SYSTEM_PROMPT)
            from tabularium.memory.memory_store import atomic_text
            from tabularium.records import worktree
            wt_info = None if task_context.get("trial") else worktree.ensure_task_worktree(store, ident)
            try:
                with worktree.activate_env(wt_info):
                    result = agent.run_turn(messages, chat)
            except agent.RunawayStop as exc:
                # Runtime's own words only. The model's last text is not a reply (it can be working notes), and only
                # the declared reply field or a runtime status ever reaches the owner (2026-10-12).
                atomic_text(folder / "result.txt", "I stopped this background task: it kept repeating tool calls that "
                            "failed or were refused, so continuing would not have changed the result. Everything it "
                            "completed is saved. Detail: " + str(exc))
                store.move(ident, "stop", "needs_attention", "Stopped: repeated failed or refused tool calls; see the result.")
                return
            agent.save_conversation(chat)
            if store.get(ident)["status"] == "pausing":
                # Paused for a release as the turn ended: no result is written and nothing is judged. Until 2026-12-06
                # result.txt was written first and the finish move then refused the state, so a queued task carried
                # the text of a turn that had been cut short.
                raise TaskStopped()
            atomic_text(folder / "result.txt", result or "No final answer generated; inspect saved tool records.")
            # The result reaches the owner as the agent wrote it. The runtime's bookkeeping (which route did the work, the
            # delegate's own DONE / OPEN / EVIDENCE / COST lines, a repeated lesson) is a dashboard segment in
            # completion.json, never lines under his message (2026-10-26 "why are you showing me"; 2026-10-31).
            notes = dict(route=store.route_line(ident), account=store.delegate_account(ident),
                         repeat_lesson="" if task_context.get("trial") else store.repeat_lesson_open(ident))
            state = store.finish(ident, result, notes={k: v for k, v in notes.items() if v})
            if state == WAITING:
                return
            if state == "needs_attention":
                decision = store.completion(ident) or {}
                # The result reaches the owner as written; what the checks found is a dashboard segment (the verdict),
                # never a prefix on his message (2026-10-24, the owner: [quote removed]).
                failed = [r for r in decision.get("reasons", []) if r.startswith("Check failed")]
                if failed and not task_context.get("trial"):     # a failed declared check joins the next diagnosis (2026-10-24)
                    from tabularium.learning import corrections
                    corrections.start_failure(agent, chat, f"Task {ident}: a declared check failed", "; ".join(failed))
        except BudgetPaused:
            from tabularium.records import task_cost
            checkpoint = task_cost.checkpoint(folder)
            lines = [f"Completed: {checkpoint.get('completed') or 'No progress recorded.'}",
                     f"Next action: {checkpoint.get('next_action') or 'Not recorded.'}",
                     'Evidence:', *(checkpoint.get('evidence') or []), task_cost.notice(folder)]
            atomic_text(folder / 'result.txt', '\n'.join(lines))
            store.move(ident, 'budget_pause', 'capped', 'Paused at 2x its target; partial result saved.')
        except TaskStopped:
            if store.get(ident)["status"] == "pausing":
                store.move(ident, "paused", "queued", "Paused for a release; resumes on the new build.", quiet=True)
            else:
                store.move(ident, "cancel", "cancelled", "Stopped; completed actions remain recorded.", quiet=True)
        except Exception as exc:
            from tabularium.models.provider_routing import Declined
            cause = DECLINED_NOTE if isinstance(exc, Declined) else type(exc).__name__
            store.move(ident, "stop", "interrupted", f"Worker error: {cause}. Inspect worker.log and saved actions before resuming.", quiet=True)
            import traceback
            traceback.print_exc()
    finally:
        lease.close()

