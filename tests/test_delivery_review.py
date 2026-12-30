"""A background result is read by someone who did not do the work before the owner sees it (2026-12-30, Alex: [quote removed]).

On 2026-12-29 and 12-30 the coordinator's own workers reported charts "drawn by his function" that were not, a figure
"written into the deck" that sat on another slide, and a study that overturned an earlier conclusion on the wrong
members. Each worker had written its own checks and marked them done, and its account reached Alex unchanged; only
work handed to another agent was read cold by anyone. These tests fail on that code: there was no reviewer, a
finished result went out as written, and nothing said a point was in doubt.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_harness import make_agent, put
from tabularium.core import roster
from tabularium.core.reply_envelope import Reply
from tabularium.records import delivery_review, task_decisions

WORK = [{"item": "Left chart drawn by the owner's plot function", "check": "Read the calling script", "critical": True}]
FAKE = "The chart was drawn with ax.bar in a new script; plot() is never called."


class DeliveryReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "coordinator"
        self.root.mkdir()
        self.agent = make_agent("coordinator", self.root)
        self.store = self.agent._background
        self.task = self.store.start(1, "Redraw the left chart of page 19 with his plot function", completion_items=WORK)["id"]
        put(self.store, self.task, "running")
        put(self.store, 1, "cancelled")                                   # the harness's own task row says nothing here
        self.agent.BACKGROUND_TASK_ID = str(self.task)
        self.requests = []

    def reviewer(self, *verdicts):
        """A reviewer that answers each review in turn with these verdicts on point 1 (the last one repeats)."""
        answers = list(verdicts)

        def review(request):
            self.requests.append(request)
            verdict = answers.pop(0) if len(answers) > 1 else answers[0]
            points = [dict(point=n, verdict="confirmed", finding="") for n in range(1, request["points"] + 1)]
            if verdict == "disproved":
                points[0] = dict(point=1, verdict="disproved", finding=FAKE)
            Path(request["out"]).write_text(json.dumps(dict(
                status="finished", result=request["result"], round=request["round"], model="other-model",
                cross_provider=True, points=points)), encoding="utf-8")
        self.agent.review_delivery = review

    def done(self, text):
        return Reply(text, task_outcome="completed")

    def end(self, text):
        (self.store.directory(self.task) / "result.txt").write_text(text, encoding="utf-8")
        return self.store.finish(self.task, self.done(text))

    def test_a_disproved_point_goes_back_to_the_worker_before_anything_is_sent(self):
        self.reviewer("disproved", "confirmed")
        note = task_decisions.completion_feedback(self.agent, 1, self.done("Page 19 redrawn with plot()."))
        self.assertIn(FAKE, note["content"])                              # old code: None, and the claim went out
        self.assertIn("Independent review did not confirm", note["content"])
        fixed = "Page 19 redrawn; the script now calls plot() and nothing else."
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, self.done(fixed)))
        self.assertEqual(len(self.requests), 2)                           # the repaired result was read again
        self.assertEqual(self.end(fixed), "finished")
        review = self.store.completion(self.task)["review"]
        self.assertEqual((review["confirmed"], review["disproved"], review["cross_provider"]), (3, 0, True))

    def test_the_same_words_after_a_finding_are_read_again_not_excused(self):
        self.reviewer("disproved")
        same = self.done("Page 19 redrawn with plot().")
        self.assertIsNotNone(task_decisions.completion_feedback(self.agent, 1, same))
        task_decisions.completion_feedback(self.agent, 1, same)
        self.assertEqual([r["round"] for r in self.requests], [0, 1])

    def test_a_point_still_disproved_after_the_repair_turns_is_told_to_the_owner_in_one_line(self):
        self.reviewer("disproved")
        for attempt in ("first", "second", "third"):
            text = f"Page 19 redrawn with plot(), {attempt} account."
            note = task_decisions.completion_feedback(self.agent, 1, self.done(text))
        self.assertIsNone(note)                                           # two repair turns, as for any failed check
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.end(text), "needs_attention")               # the Checks segment lists it
        evidence = self.store.completion(self.task)
        self.assertFalse(evidence["passed"])
        self.assertIn(FAKE, " ".join(evidence["reasons"]))
        sent = []
        self.store.tick(lambda chat, message, *quoted: sent.append(str(message)))
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith(text))                         # the worker's words, unchanged
        self.assertIn("I had this result checked independently, and the check did not confirm: " + FAKE, sent[0])

    def test_a_confirmed_result_reaches_the_owner_as_written(self):
        self.reviewer("confirmed")
        text = "Page 19 redrawn with plot()."
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, self.done(text)))
        self.assertEqual(self.end(text), "finished")
        sent = []
        self.store.tick(lambda chat, message, *quoted: sent.append(str(message)))
        self.assertEqual(sent, [text])

    def test_the_reviewer_is_given_the_brief_his_words_and_the_result_and_none_of_the_workers_own_account(self):
        self.reviewer("confirmed")
        self.store.control(1, self.task, "steer", "Keep red and green in this chart.", origin="owner")
        self.store.acknowledge([c["id"] for c in self.store.pending_controls(self.task)])
        self.agent.conversations[1] = [{"role": "assistant", "content": "WORKER NOTE: I will say plot() was used."}]
        task_decisions.completion_feedback(self.agent, 1, self.done("Page 19 redrawn with plot()."))
        packet = self.requests[0]["packet"]
        for expected in ("Redraw the left chart of page 19", "Keep red and green in this chart.",
                         "Page 19 redrawn with plot().", "1. Left chart drawn by the owner's plot function",
                         "2. Every statement in the result", f"3. The work does what {roster.owner()} asked"):
            self.assertIn(expected, packet)
        self.assertNotIn("WORKER NOTE", packet)
        self.assertEqual(self.requests[0]["points"], 3)

    def test_a_result_that_claims_nothing_finished_is_not_reviewed(self):
        self.reviewer("disproved")
        task_decisions.completion_feedback(self.agent, 1, Reply("The login failed.", task_outcome="blocked"))
        self.assertEqual(self.requests, [])

    def test_the_runtimes_own_records_and_work_for_a_caller_are_not_reviewed(self):
        self.reviewer("disproved")
        context = self.store.directory(self.task) / "context.json"
        saved = json.loads(context.read_text(encoding="utf-8")) if context.exists() else {}
        context.write_text(json.dumps(dict(saved, notify_telegram=False)), encoding="utf-8")
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, self.done("Done for the caller.")))
        self.assertEqual(self.requests, [])

    def test_a_reviewer_that_cannot_run_does_not_hold_the_result_and_says_so_on_the_receipt(self):
        def broken(request):
            raise TimeoutError("the reviewer did not finish in 15 minutes")
        self.agent.review_delivery = broken
        text = "Page 19 redrawn with plot()."
        self.assertIsNone(task_decisions.completion_feedback(self.agent, 1, self.done(text)))
        self.assertEqual(self.end(text), "finished")
        receipt = json.loads(delivery_review.receipt(self.store, self.task).read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "unavailable")
        self.assertIn("did not finish", receipt["error"])
        self.assertIsNone(self.store.completion(self.task)["review"])


class TheReviewerItself(unittest.TestCase):
    """The reviewer's own turn: another provider first, inspection tools only, the verdict as structure."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "coordinator"
        self.root.mkdir()
        self.agent = make_agent("coordinator", self.root)

    def test_another_provider_reads_first(self):
        routes = [dict(kind="anthropic_subscription", model="a"), dict(kind="openai_subscription", model="b"),
                  dict(kind="anthropic_api", model="c")]
        self.assertEqual([r["model"] for r in delivery_review.order(routes, ["anthropic"])], ["b", "a", "c"])
        self.assertEqual([r["model"] for r in delivery_review.order(routes, [])], ["a", "b", "c"])

    def test_one_review_inspects_with_read_tools_and_writes_a_verdict_per_point(self):
        out = self.root / "review.json"
        request = dict(chat=1, packet="BRIEF ... POINTS TO CHECK:\n1. a\n2. b\n3. c", points=3, round=0, result="abc",
                       worker_providers=["anthropic"], out=str(out))
        routes = [dict(kind="anthropic_subscription", model="a"), dict(kind="openai_subscription", model="b")]
        seen = {}

        def turn(messages, chat, route=None):
            seen.update(route=route, scope=set(self.agent._tool_scope), system=self.agent.SYSTEM_PROMPT,
                        asked=messages[-1]["content"], rehearsing=self.agent._rehearsing)
            return Reply("Point 1: the script never calls plot(). Points 2 and 3 hold.")

        def structure(runtime, call_type, system, prompt, schema=None, timeout=60, avoid=()):
            seen.update(schema=schema, avoid=avoid, findings=json.loads(prompt)["findings"])
            return json.dumps(dict(points=[dict(point=1, verdict="disproved", finding=FAKE),
                                           dict(point=2, verdict="confirmed", finding="")])), routes[1]
        with patch("tabularium.models.provider_routing.effective_routes", return_value=routes), \
                patch.object(self.agent, "run_turn", turn), patch("tabularium.core.side_call.side_call", structure):
            delivery_review.review(self.agent, request)
        self.assertEqual(seen["route"]["model"], "b")                     # not the worker's provider
        self.assertEqual(seen["scope"], set(delivery_review.TOOLS))
        self.assertFalse({"write_file", "edit_file", "send_email", "send_document", "background_task"} & seen["scope"])
        self.assertTrue(seen["rehearsing"])
        self.assertIn("You did not do this work", seen["system"])
        self.assertEqual(seen["asked"], request["packet"])
        self.assertEqual(seen["schema"], delivery_review.VERDICT)
        self.assertEqual(seen["avoid"], ("anthropic",))
        record = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual([p["verdict"] for p in record["points"]], ["disproved", "confirmed", "cannot_tell"])
        self.assertEqual((record["status"], record["model"], record["cross_provider"]), ("finished", "b", True))
        self.assertEqual(delivery_review.reason(record), "Independent review did not confirm: " + FAKE)

    def test_the_reviewer_cannot_park_an_action_for_the_owner(self):
        request = dict(chat=1, packet="p", points=1, round=0, result="abc", worker_providers=[], out=str(self.root / "r.json"))
        with patch("tabularium.models.provider_routing.effective_routes", return_value=[dict(kind="openai_api", model="b")]), \
                patch.object(self.agent, "run_turn", lambda messages, chat, route=None: Reply("ok")), \
                patch("tabularium.core.side_call.side_call", lambda *a, **k: (json.dumps(dict(points=[])), {})):
            delivery_review.review(self.agent, request)
        from tabularium.core.outcome import Refused
        self.assertIsInstance(self.agent._park(1, "execute_command", {}, "delete it?"), Refused)
        self.assertEqual(self.agent._background.decisions(1), [])


if __name__ == "__main__":
    unittest.main()
