"""What the agent checks about itself on a schedule: the daily self-test, the weekly memory checks, the benchmark
rerun after a route change, the lesson digest, and the nightly save.
"""
from tabularium.core import roster
from tabularium.paths import child_env
import json
import sqlite3
import subprocess
import sys
import time


class SelfChecks:
    """Part of AgentRuntime (tabularium.core.engine): methods and constants moved here unchanged on 2026-11-23."""

    SELFTEST_SECONDS = 24 * 3600

    SELFTEST_FIRST_DELAY = 300

    # The conversation the self-test turn follows. A real turn is never the first message of a conversation: it
    # carries earlier exchanges and a tool call with its result. A change that broke every turn with a history
    # passed a self-test that sent one message alone (2026-11-24: an hour of failed turns on the subscription route).
    SELFTEST_HISTORY = (
        {"role": "user", "content": "[Runtime self-test, earlier exchange; not from {owner}] What does the file notes.txt say?"},
        {"role": "assistant", "content": [{"type": "text", "text": "I will read it."},
                                          {"type": "tool_use", "id": "selftest_history_1", "name": "read_file", "input": {"path": "notes.txt"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "selftest_history_1", "content": "Self-test note: nothing to do."}]},
        {"role": "assistant", "content": [{"type": "text", "text": "It holds one line: nothing to do."}]},
        {"role": "user", "content": "[Runtime self-test, earlier exchange; not from {owner}] Thank you."},
        {"role": "assistant", "content": [{"type": "text", "text": "You are welcome."}]},
    )

    WEEKLY_SECONDS = 7 * 24 * 3600

    WEEKLY_CHECKS = (("memory_review", "run_memory_review"), ("memory_exam", "run_memory_exam"),
                     ("lesson_digest", "run_lesson_digest"), ("review_exam", "run_review_exam"))   # json name, method

    def _selftest_worker(self):
        """Daily self-test, plus the weekly memory review and memory exam (2026-10-11). A weekly check runs when its
        task_state/<name>.json is older than a week or missing, or when task_state/<name>_requested exists
        (tabularium review|exam)."""
        time.sleep(self.SELFTEST_FIRST_DELAY)
        last_selftest = 0
        while True:
            if time.time() - last_selftest >= self.SELFTEST_SECONDS:
                last_selftest = time.time()
                try:
                    self.run_selftest()
                except Exception as exc:
                    print(f"[selftest] worker error: {type(exc).__name__}: {exc}")
            for name, method in self.WEEKLY_CHECKS:
                flag = self.AGENT_DIR / "task_state" / f"{name}_requested"
                record = self.AGENT_DIR / "task_state" / f"{name}.json"
                due = flag.exists() or not record.exists() or time.time() - record.stat().st_mtime >= self.WEEKLY_SECONDS
                if not due:
                    continue
                flag.unlink(missing_ok=True)
                try:
                    getattr(self, method)()
                except Exception as exc:
                    print(f"[{name}] worker error: {type(exc).__name__}: {exc}")
            try:
                self.run_correction_eval()                                       # daily, when the owner has been quiet
            except Exception as exc:
                print(f"[correction_eval] worker error: {type(exc).__name__}: {exc}")
            try:
                self.run_benchmark_rerun()                                       # a model or route change is rescored (2026-11-02)
            except Exception as exc:
                print(f"[benchmark_rerun] worker error: {type(exc).__name__}: {exc}")
            try:
                if self._cli_changed():                                          # a Claude update: prove the turn still works
                    last_selftest = time.time()
                    self.run_selftest()
            except Exception as exc:
                print(f"[selftest] update check error: {type(exc).__name__}: {exc}")
            try:
                from tabularium.learning import corrections   # a quiet thread of corrections: one diagnosis
                corrections.flush(self)
            except Exception as exc:
                print(f"[correction] flush error: {type(exc).__name__}: {exc}")
            try:
                from tabularium.learning import dockets       # membership proposals and due method reviews (2026-11-10)
                dockets.flush(self)
            except Exception as exc:
                print(f"[dockets] flush error: {type(exc).__name__}: {exc}")
            try:
                from tabularium.memory import fact_extractor  # quiet-period sourced-fact capture (2026-11-28)
                fact_extractor.flush(self)
            except Exception as exc:
                print(f"[fact_extractor] flush error: {type(exc).__name__}: {exc}")
            try:
                from tabularium.learning import learning as _learning
                _learning.auto_check_settled(self.AGENT_DIR)  # automatic post-task lesson verification receipts
            except Exception as exc:
                print(f"[lesson_autocheck] flush error: {type(exc).__name__}: {exc}")
            try:
                from tabularium.learning import code_changes as _code_changes
                _code_changes.poll_builds(self.AGENT_DIR.parent, self.AGENT_DIR)  # gate finished engineer worktree builds
            except Exception as exc:
                print(f"[code_changes] poll error: {type(exc).__name__}: {exc}")
            flag = self.AGENT_DIR / "task_state" / "memory_trial_requested"     # consolidation trial (2026-10-20)
            if flag.exists():
                flag.unlink(missing_ok=True)
                try:
                    self.run_memory_trial()
                except Exception as exc:
                    print(f"[memory_trial] worker error: {type(exc).__name__}: {exc}")
            time.sleep(60)

    def run_benchmark_rerun(self):
        """A model or route change reruns the benchmark, once per route (2026-11-02, the review article: rescore
        whenever the model changes; until now a digest line only said a rerun was due). The run is the Sunday
        profile in its own process, logging to logs/eval-<agent>.log; the dashboard's Regression eval row then shows
        the new score against the previous route's."""
        from tabularium.learning import regression
        from tabularium.ops.operations import read_json
        from tabularium.core.agent_runtime import atomic_json
        current = regression.primary_route(self.AGENT_DIR)
        if not current or not regression.route_gap(self.AGENT_DIR):
            return False
        record = self.AGENT_DIR / "task_state" / "benchmark_rerun.json"
        if read_json(record).get("route") == current:
            return False                                                         # launched for this route already
        root = self.AGENT_DIR.parent
        with open(root / "logs" / f"eval-{self.AGENT_DIR.name}.log", "ab") as log:   # the child keeps its own handle
            subprocess.Popen([sys.executable, "-m", "tabularium", "eval", self.AGENT_DIR.name, "--k", "3", "--sample", "8"],
                             cwd=str(root), env=child_env(), stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        atomic_json(record, {"route": current, "time": time.time()})
        print(f"[benchmark_rerun] primary route is now {current}: benchmark rerun launched")
        return True

    def run_review_exam(self):
        """Weekly, for an agent that reviews delegated work: the reviewer's exam (learning/review_exam) in its own
        process, logging to logs/eval-<agent>.log. It plants known defects in staged deliveries and counts how many
        the review catches; the weekly scorecard and the dashboard show the last result (2026-11-26)."""
        from tabularium.core.agent_runtime import atomic_json
        if not self.config.role.delegates:
            return False
        root = self.AGENT_DIR.parent
        with open(root / "logs" / f"eval-{self.AGENT_DIR.name}.log", "ab") as log:   # the child keeps its own handle
            subprocess.Popen([sys.executable, "-m", "tabularium", "eval", self.AGENT_DIR.name, "--review"],
                             cwd=str(root), env=child_env(), stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        atomic_json(self.AGENT_DIR / "task_state" / "review_exam.json", {"time": time.time()})
        return True

    def run_lesson_digest(self):
        """Record the weekly digest locally. Pending edits appear only on the dashboard."""
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        from tabularium.core.agent_runtime import atomic_json
        from tabularium.learning import learning
        text = learning.awaiting_go(self.AGENT_DIR, OWNER_CHAT_ID) if self.config.role.learns else ""
        atomic_json(self.AGENT_DIR / "task_state" / "lesson_digest.json", {"time": time.time(), "sent": False, "chars": len(text)})
        return text

    def _cli_changed(self):
        """True once per change of the Claude Code subscription CLI path.
        2026-10-20: an update moved the CLI and the agents ran on the fallback for two days; the daily
        self-test passed because the fallback answered. Now the path is checked every minute and a change
        runs the self-test at once, with the route it used in the record."""
        from tabularium.models.subscription_runtime import find_cli
        from tabularium.core.agent_runtime import atomic_json
        path = self.AGENT_DIR / "task_state" / "claude_cli.json"
        current = find_cli() or ""
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            previous = saved.get("path")
        except (OSError, ValueError):
            previous = None
        if previous == current:
            return False
        atomic_json(path, {"path": current, "changed": time.time()})
        if previous is None:
            return False                                 # first record on this installation: nothing changed
        print(f"[selftest] Claude CLI changed: {previous or '(none)'} -> {current or '(none)'}; running the self-test now")
        return True

    def run_selftest(self, follow_up=False):
        """One real turn on every route of the agent's sequence, each composed the way the message handler composes
        it (compose_turn on a synthetic Telegram message) after SELFTEST_HISTORY, and run through run_turn on that
        route alone: the model must call read_file on the identity file and answer OK. The release probe (tabularium
        probe) runs this on the source under test, and with follow_up a second message in the same conversation:
        the request of a second turn repeats what the first one sent and adds to it (models/conversation_blocks),
        and only a second turn sends that form.
        Until 2026-12-26 only the route the next turn would try first was asked, so a route behind it was first
        tried on the day the one in front ran out: a model name its provider does not serve sat in one agent's
        sequence unseen, and every task that agent started failed for two hours (2026-12-25). A route whose usage
        limit is reached, or that is signed out, waits for a person and not for a change of code: it is recorded
        as not tested (the dashboard names a signed-out one) and fails nothing. Any other route that does not
        answer fails the self-test, and it passes only when at least one answered.
        Result in task_state/selftest.json; the supervisor tells the owner on failure, the dashboard shows it.
        Runs under the chat lock so it never interleaves with a real conversation turn (2026-10-11). Nothing is sent
        to Telegram. Before 2026-10-11 18:00 this bypassed the handler and passed while every real message failed."""
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        from tabularium.core.agent_runtime import atomic_json
        path = self.RUNTIME_DIR / "task_state" / "selftest.json"
        selftest_chat = -999
        started = time.time(); error = ""; rows = []
        try:
            routes = self._routing.effective_routes(self.AGENT_DIR)
            self.ensure_initialised(OWNER_CHAT_ID)
            if OWNER_CHAT_ID in self.model_providers:
                self.model_providers[selftest_chat] = self.model_providers[OWNER_CHAT_ID]
            if OWNER_CHAT_ID in self.anthropic_models:
                self.anthropic_models[selftest_chat] = self.anthropic_models[OWNER_CHAT_ID]
            if OWNER_CHAT_ID in self.openai_models:
                self.openai_models[selftest_chat] = self.openai_models[OWNER_CHAT_ID]
            rows = [self._selftest_route(route, selftest_chat, follow_up) for route in routes]
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
        answered = [row for row in rows if row["ok"]]
        failed = [row for row in rows if row["ok"] is False]
        ok = bool(answered) and not failed and not error
        if failed:
            error = failed[0]["error"] if len(rows) == 1 else "; ".join(f"{row['label']}: {row['error']}" for row in failed)
        elif rows and not answered:
            error = "no route could be tested: " + "; ".join(f"{row['label']}: {row['error']}" for row in rows)
        record = {"time": time.time(), "ok": ok, "seconds": round(time.time() - started, 1),
                  "reply": (answered or failed or [{"reply": ""}])[0]["reply"], "error": error, "routes": rows}
        if follow_up:
            # What each turn read from the provider's cache and wrote to it; the second should write little.
            try:
                from tabularium.models.usage import decode
                with self._inbox.db() as db:
                    usage = db.execute("SELECT metrics, role FROM usage_events WHERE kind='response' AND created>=? ORDER BY id", (started,)).fetchall()
                record["cache"] = [{k: decode(r[0], r[1] or "").get(k) for k in ("cache_read", "cache_write")} for r in usage]
            except (sqlite3.Error, ValueError) as exc:
                record["cache"] = f"unread: {type(exc).__name__}"
        atomic_json(path, record)
        print(f"[selftest] {'passed' if ok else 'FAILED'} in {record['seconds']}s" + (f": {error}" if error else ""))
        return record

    def _selftest_route(self, route, selftest_chat, follow_up):
        """The self-test conversation on one route. ok is True when it answered, False when it did not, and None when
        it waits for a person (its usage limit is reached, or its subscription is signed out: the routing record's
        `notified`): no release causes that and none repairs it."""
        import copy
        from types import SimpleNamespace
        row = {"kind": route["kind"], "model": route["model"], "label": self._routing.label(route),
               "ok": None, "seconds": 0, "reply": "", "error": ""}
        cooldown_path = self.AGENT_DIR / "task_state" / f"route_{route['kind']}.json"

        started = time.time()

        def waiting(asked):
            """The routing record when this route waits for a person. Before asking, only a reached limit counts:
            a signed-out route is asked again, since someone may have signed it in."""
            cooldown = self._routing.read(cooldown_path)
            if self._routing.cooling(cooldown, route) and (cooldown.get("quota") or (asked and cooldown.get("notified"))):
                return cooldown
            if asked and cooldown.get("model") == route["model"] and cooldown.get("quota") and cooldown.get("updated", 0) >= started:
                return cooldown
            return None

        def not_tested(cooldown):
            limit = bool(cooldown.get("quota"))
            row.update(ok=None, limit=limit, error="not tested: " + str(cooldown.get("reason") or ("usage limit reported" if limit else "it needs attention")))
            return row
        paused = waiting(False)
        if paused:
            return not_tested(paused)
        target = self.AGENT_DIR / "SKILL.md"
        text = (f"[Runtime self-test, not a message from {roster.owner()}; send nothing to Telegram and change nothing.] "
                f"Call read_file on {target} (a few lines are enough), then reply with exactly the word OK.")
        incoming = SimpleNamespace(chat=SimpleNamespace(id=selftest_chat), text=text, date=int(time.time()), reply_to_message=None)
        messages = roster.fill(copy.deepcopy(list(self.SELFTEST_HISTORY)))
        before = len(messages)
        reply = ""; error = ""; ok = False
        with self.get_chat_lock(selftest_chat):
            try:
                messages.append({"role": "user", "content": self.compose_turn(incoming, nudge=False)})
                reply = self.run_turn(messages, selftest_chat, route) or ""
                used_tool = any(isinstance(m.get("content"), list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in m["content"])
                               for m in messages[before:])
                ok = "OK" in reply.upper() and used_tool
                if not ok:
                    error = "no tool call" if not used_tool else "reply was not OK"
                elif follow_up:
                    incoming.text = (f"[Runtime self-test, not a message from {roster.owner()}; send nothing to Telegram and change "
                                     "nothing.] Reply with exactly the word OK once more; call no tool.")
                    messages.append({"role": "user", "content": self.compose_turn(incoming, nudge=False)})
                    ok = "OK" in (self.run_turn(messages, selftest_chat, route) or "").upper()
                    error = "" if ok else "the second turn's reply was not OK"
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc)[:300]}"
        row.update(ok=ok, seconds=round(time.time() - started, 1), reply=reply[:200], error=error)
        paused = waiting(True) if not ok else None
        if paused:
            return not_tested(paused)
        return row

    def _nightly_save_worker(self) -> None:
        """Background thread: watches for save_requested.flag and runs the memory save.

        Uses a blocking lock.acquire() so it waits for any in-progress turn to
        finish before starting — no race conditions, no timing games.
        """
        print("Nightly save worker started.")
        while True:
            try:
                time.sleep(10)
                if not self.SAVE_REQUEST_FILE.exists():
                    continue

                print("Nightly save requested — waiting for chat lock...")

                try:
                    chat_id = int(self.CHAT_ID_FILE.read_text(encoding="utf-8").strip())
                except Exception:
                    # No active chat — confirm immediately so the restart can proceed
                    self.SAVE_REQUEST_FILE.unlink(missing_ok=True)
                    self.SAVE_CONFIRM_FILE.write_text("done", encoding="utf-8")
                    print("Nightly save: no active chat — confirmed without saving.")
                    continue

                print(f"Nightly save: acquiring lock for chat {chat_id}...")
                self.ensure_initialised(chat_id)
                lock = self.get_chat_lock(chat_id)
                lock.acquire()  # blocking — waits for any in-progress turn to finish
                print("Nightly save: lock acquired, running save turn...")
                try:
                    self.SAVE_REQUEST_FILE.unlink(missing_ok=True)
                    messages = self.conversations[chat_id]
                    messages.append({"role": "user", "content": f"{self._ts()} {self.NIGHTLY_SAVE_PROMPT}"})
                    self.bot.send_chat_action(chat_id, "typing")
                    reply = self._run_turn_with_guard(messages, chat_id)
                    if reply:
                        self.save_conversation(chat_id)
                        self.send_message(chat_id, reply)
                        if getattr(reply, "complete", False):      # the turn ran to its own end, not to a limit
                            self.SAVE_CONFIRM_FILE.write_text("done", encoding="utf-8")
                            self._conversation_path(chat_id).unlink(missing_ok=True)
                            self.send_message(chat_id, "Memory saved. Restarting shortly.")
                            print("Nightly save: complete.")
                        else:
                            print(f"Nightly save: the save turn did not complete: {reply[:100]}")
                    else:
                        print("Nightly save: _run_turn_with_guard returned None.")
                finally:
                    lock.release()

            except Exception as e:
                print(f"Nightly save worker error: {e}")
