"""Every ending of a background task names who acts next (2026-11-28, Alex: [quote removed]).

21 of the coordinator's tasks ended in needs_attention, a state nobody owns and nothing wakes; 12 of them had a
hand-off to Cal or Vit. Three ways in, each tested here against today's rule:
- the delegate returned a minute before the worker paused, so the ending stopped the task where the same return a
  minute later would have woken it (the order-flow study, three hours idle);
- a review with an item not met left the request looking unread, so the task could never end, though its result
  had reached Alex (the vendor survey);
- a worker that stopped short with nothing else working on it was left for whoever noticed.

2026-12-21 (Alex: [quote removed]): for that third way the runtime asked him a question of its own, "carry on, or drop
it?", and asked it again 18 minutes after his "do not ask again". The question is gone: a worker that stops is
asked once, before it ends, what it needs or to go on, and its own message is what reaches him.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_harness import make_agent, put
from tabularium.core.reply_envelope import Reply
from tabularium.records import verification
from tabularium.records.background_runtime import WAITING
from tabularium.records import task_decisions

WORK = [{"item": "Do what the brief asks", "check": "Read the result", "critical": True}]


class WhoActsNext(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "coordinator"
        self.root.mkdir()
        self.agent = make_agent("coordinator", self.root)
        self.store = self.agent._background
        self.task = self.store.start(1, "Study with a hand-off", completion_items=WORK)["id"]
        put(self.store, self.task, "running")

    def end(self, outcome="none", text="Interim note: when Cal's packs arrive I'll check them."):
        (self.store.directory(self.task) / "result.txt").write_text(text, encoding="utf-8")
        return self.store.finish(self.task, Reply(text, task_outcome=outcome))

    def hand_off(self, items=WORK):
        from tests.test_delegation_agreement import bind_delegate
        self.store.add_delegation(self.task, "cal", "req-1", "literature", "worker_judgment")
        bind_delegate(self.store, self.task, "req-1", items, agent="cal")
        self.store.record_submission("req-1", self.task, "cal", "research", 0, items)

    def test_a_delegate_that_returns_before_the_pause_hands_the_work_back(self):
        self.hand_off()
        self.store.status_checker = lambda agent, rid: "completed"        # Cal finished while the worker was writing
        self.assertEqual(self.end(), "queued")                              # old rule: needs_attention, and nothing woke it
        steer = self.store.pending_controls(self.task)
        self.assertEqual(len(steer), 1)
        self.assertIn("req-1", steer[0]["text"])
        self.assertIn("delegate(action='result'", steer[0]["text"])
        # The same delivery is handed back once. A worker that ends again without reviewing it stops, and asks nothing.
        self.store.acknowledge([c["id"] for c in steer])
        put(self.store, self.task, "running")                              # the worker runs again and ends again
        self.assertEqual(self.end(), "needs_attention")
        self.assertEqual(self.store.decisions(1, self.task), [])

    def test_the_poll_and_the_ending_hand_back_with_one_instruction(self):
        self.hand_off()
        self.store.status_checker = lambda agent, rid: "running"
        self.assertEqual(self.end(), WAITING)
        self.store.status_checker = lambda agent, rid: "completed"
        self.store.poll_waiting()
        self.assertEqual(self.store.get(self.task)["status"], "queued")
        self.assertEqual([c["text"] for c in self.store.pending_controls(self.task)], [self.store.return_steer(self.task, "req-1")])

    def test_a_review_with_a_gap_closes_the_hand_off_and_the_task_can_finish(self):
        artifact = self.root / "pack.md"
        artifact.write_text("sources listed\n", encoding="utf-8")
        items = [dict(item="sources listed", check="text present", critical=True, early=True,
                      verification=dict(kind="contains", paths=[str(artifact)], text="sources listed")),
                 dict(item="report written", check="text present", critical=True,
                      verification=dict(kind="contains", paths=[str(artifact)], text="report written"))]
        self.hand_off(items)
        self.store.mark_delegation(self.task, "req-1", "returned")
        delivery = self.store.save_delegate_result(self.task, "req-1", "DONE: delivered result")
        self.agent.BACKGROUND_TASK_ID = str(self.task)
        for n in (1, 2):
            self.agent._execute_tool_unguarded("verify_requirement", dict(task_id=self.task, request_id="req-1", item=n), 1)
        verdicts = [dict(item=n, verdict=v, how="ran", evidence="ran the declared check") for n, v in ((1, "met"), (2, "not_met"))]
        from tabularium.delegation import delegation_contract
        with patch.object(delegation_contract, "BRIEFS", self.root / "briefs"):
            out = json.loads(self.agent.tool_delegate(action="accept", chat_id=1, agent="cal", request_id="req-1",
                                                      task_id=self.task, verdicts=verdicts, delivery_id=delivery,
                                                      brief_lesson="Say the report file is the deliverable, not the notes."))
        self.assertEqual(out["critical_unmet"], [2])
        self.assertIn("closes the request", out["next"])
        self.assertEqual(self.store.unread_delegations(self.task), [])     # old rule: still 'returned', same as unread
        self.assertEqual(self.end("completed", "Cal's report was never written; I wrote the comparison myself."), "finished")
        evidence = self.store.completion(self.task)
        self.assertEqual(evidence["gaps"], ["req-1: items [2] not met"])
        self.assertNotIn("Delegated requirements not accepted", json.dumps(evidence["reasons"]))

    def test_a_worker_that_stops_short_reaches_owner_in_its_own_words_and_asks_nothing_for_itself(self):
        said = "The site refused the login, so the data is not downloaded."
        self.assertEqual(self.end("blocked", said), "needs_attention")
        self.assertEqual(self.store.decisions(1, self.task), [])            # old rule: "carry on, or drop it?"
        self.assertEqual(self.store.completion(self.task)["decision_id"], 0)
        self.assertEqual((self.store.directory(self.task) / "result.txt").read_text(encoding="utf-8"), said)

    def test_after_his_carry_on_a_second_stop_does_not_ask_him_again(self):
        # 2026-12-21, task 1719: answered "carry on, do not ask again" at 07:47; at 08:05 the worker delivered and
        # said the rest waited for his verdict on the dashboard, and the runtime asked the same question again.
        asked = self.store.ask(1, self.task, "Merge and release now?")
        task_decisions.answer_record(self.store, 1, asked["id"], "Carry on, do not ask again.", '{"quote": "carry on"}')
        self.store.acknowledge([c["id"] for c in self.store.pending_controls(self.task)])
        put(self.store, self.task, "running")
        said = "Released. The last item waits for your verdict on the dashboard."
        self.assertEqual(self.end("blocked", said), "needs_attention")
        self.assertEqual(self.store.decisions(1, self.task), [])
        self.assertEqual((self.store.directory(self.task) / "result.txt").read_text(encoding="utf-8"), said)

    def test_a_worker_about_to_stop_without_a_question_is_asked_once_what_it_needs(self):
        self.agent.BACKGROUND_TASK_ID = str(self.task)
        stop = Reply("Fixed, not merged yet.", task_outcome="blocked")
        note = task_decisions.completion_feedback(self.agent, 1, stop)      # old rule: nothing, then the owner was asked
        self.assertIn("put that exact decision", note["content"])
        self.assertIn("do the remaining work now", note["content"])
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, stop))          # once: it may stand by its stop
        self.agent._completion_feedback.clear()
        asks = Reply("Fixed, not merged.", task_outcome="waiting", question="Merge to master now?")
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, asks))           # its own question is enough

    def test_an_instruction_that_arrived_during_the_turn_goes_to_the_worker(self):
        self.store.control(1, self.task, "steer", "Also cover ETH.")
        self.assertEqual(self.end(), "queued")                              # old rule: needs_attention

    def test_completed_work_with_a_failed_check_stays_for_the_checks_panel(self):
        artifact = self.root / "out.txt"
        artifact.write_text("wrong", encoding="utf-8")
        verification.declare(self.store, self.task, [dict(item="output says right", check="text", critical=True,
                             verification=dict(kind="contains", paths=[str(artifact)], text="right"))])
        self.assertEqual(self.end("completed", "Done."), "needs_attention")
        self.assertEqual(self.store.decisions(1, self.task), [])

    def test_a_record_of_a_review_with_a_gap_is_closed_once_at_start(self):
        import sqlite3
        from tabularium.records.background_runtime import TaskStore
        self.store.add_delegation(self.task, "cal", "old", "older review", "worker_judgment")
        db = sqlite3.connect(self.store.database)
        db.execute("UPDATE delegations SET status='returned', acceptance=? WHERE request_id='old'",
                   (json.dumps(dict(delivery={}, verdicts=[dict(item=1, verdict="not_met")])),))
        db.commit()
        db.close()
        self.assertEqual(TaskStore(self.root).delegations(self.task)[0]["status"], "read")


if __name__ == "__main__":
    unittest.main()


class WhoTheResultIsFor(unittest.TestCase):
    def test_the_store_says_which_tasks_report_to_a_caller_and_not_to_the_owner(self):
        # 2026-12-22 (Alex, at the dashboard's Checks list: [quote removed]): the list addressed to him showed a
        # method review's instruction to the agent, twice, and another agent's research request. Delivery already
        # knew these report to their caller; the dashboard had no way to ask.
        from tabularium.core import roster
        from tabularium.records.background_runtime import TaskStore
        with tempfile.TemporaryDirectory() as tmp:
            role = roster.role_of("librarian")
            store = TaskStore(Path(tmp), role)
            own = store.start(1, "Study he asked for", completion_items=WORK)["id"]
            review = store.start(1, "[Method review] Docket d1", "", extra={"notify_telegram": False})["id"]
            asked = store.start(1, "Research another agent asked for", completion_items=WORK)["id"]
            with store.db() as db:
                db.execute(f"CREATE TABLE IF NOT EXISTS {role.request_table}(request_id TEXT, digest TEXT, task INTEGER, deadline REAL, created REAL)")
                db.execute(f"INSERT INTO {role.request_table} VALUES('r1','d',?,0,0)", (asked,))
            for_caller = {row["id"]: row["for_caller"] for row in store.status(1)}
            self.assertEqual(for_caller, {own: False, review: True, asked: True})
