"""Exercise cleanup through the same tool, approval and exam used by the agent."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_harness import make_agent, AGENTS
from tabularium.memory import memory_consolidation as mc, memory_context, memory_exam as exam
from tabularium.records import task_decisions


class Consolidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.questions, self.answers, self.keys, self.sent = [], [], [], []
        self.sources = [{"id": 1, "text": "I pay rent on the first of each month.", "said_at": "2026-10-19"}]
        self.start("coordinator")
        for name, fn in (("pick_sources", lambda *a, **kw: self.sources),
                         ("examiner_call", self.examine), ("ask_agent", self.answer)):
            swap = patch.object(exam, name, fn)
            swap.start()
            self.addCleanup(swap.stop)

    def start(self, name):
        self.root = Path(self.tmp.name) / name
        self.root.mkdir(exist_ok=True)
        self.agent = make_agent(name, self.root)
        self.agent.send_message = lambda chat, reply: self.sent.append(str(reply))
        self.agent._retire_buttons = lambda *args: None
        self.live = self.root / "memory.md"
        self.original = b"\xef\xbb\xbf# Core\r\n- Tea.\r\n- Tea again.\r\n- Rent due on the first.\r\n"
        self.live.write_bytes(self.original)

    def examine(self, runtime, prompt, schema):
        if schema == exam.QUESTION_SCHEMA:
            number = len(self.questions) + 1
            self.questions.append(prompt)
            return json.dumps(dict(question=f"Rent question {number}?", expected=f"Key {number}", skip=False))
        self.keys.append(prompt.split("Expected answer (ground truth): ", 1)[1].splitlines()[0])
        return json.dumps(dict(score="correct", note="as expected"))

    def answer(self, runtime, chat, question, mode):
        self.answers.append((question, runtime._load_core_memory(), runtime.tool_read_memory(section="all")))
        return "first", ["read_memory"]

    def tool(self, **kw):
        return self.agent.execute_tool("remember", dict(kind="consolidate", **kw), 1)

    def trial(self):
        return mc.trial(self.agent, 1)

    def park(self):
        self.tool(state="apply")
        pending = task_decisions.pending(self.agent._background, 1, kind="action")
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.live.read_bytes(), self.original)
        return pending[0]

    def settle(self, decision, approved=True):
        return self.agent._run_parked(1, decision, approved, "press")

    def test_each_role_stages_replacement_and_removal_without_touching_live(self):
        for key in AGENTS:
            if key != "coordinator":
                self.start(key)
            self.tool(old="Tea.", new="Coffee.")
            self.tool(old="- Tea again.\n", new="")
            self.assertEqual(self.live.read_bytes(), self.original, key)
            self.assertEqual(len(mc.status(self.root)["edits"]), 2)
            self.assertIn("+- Coffee.", mc.diff(self.root))
            self.assertIn("-- Tea again.", mc.diff(self.root))
            self.assertIn("occurs 0", self.tool(old="Tea.", new="Tea twice."))
            self.assertFalse((self.root / "memory_backups").exists())
            self.tool(state="discard")
            self.assertEqual(self.live.read_bytes(), self.original)

    def test_mixed_actions_fail_closed_and_direct_corrections_still_work(self):
        for op in [dict(kind="consolidate", state="apply"), dict(kind="thread"), dict(kind="note"), dict(state="trial")]:
            result = self.agent.execute_tool("remember", dict(old="Tea.", new="Juice.", **op), 1)
            self.assertTrue(self.agent.unproductive(result), result)
            self.assertEqual(self.live.read_bytes(), self.original)
        self.agent.execute_tool("remember", dict(old="Tea.", new="Coffee."), 1)
        self.assertIn("Coffee.", self.live.read_text())

    def test_trial_freezes_questions_and_answer_keys_and_requires_exact_yes(self):
        mc.propose(self.root, "Tea again.", "Coffee.")
        self.assertIn("trial", self.tool(state="apply"))
        report = self.trial()
        n = len(self.questions)
        self.assertGreater(n, 0)
        self.assertEqual(len(self.answers), n * 2)
        self.assertEqual([q for q, *_ in self.answers[:n]], [q for q, *_ in self.answers[n:]])
        self.assertEqual(self.keys, [f"Key {i+1}" for i in range(n)] * 2)
        self.assertEqual(len(report["items"]), n)
        for j, (_, core, view) in enumerate(self.answers):
            self.assertEqual("Coffee." in core, j >= n)
            self.assertEqual("Coffee." in view, j >= n)
        self.assertEqual(memory_context.memory_path(self.root), self.live)
        self.assertIn("live", mc.summary(self.root))
        self.assertIn("trial", self.tool(old="Tea.", new="Water."))
        rejected = self.park()
        self.assertIn("Coffee.", self.sent[-1])
        self.settle(rejected, False)
        self.assertEqual(self.live.read_bytes(), self.original)
        decision = self.park()
        self.assertIn("Applied", self.settle(decision))
        self.assertIsNone(self.settle(decision))
        self.assertEqual(self.live.read_bytes(), self.original.replace(b"Tea again.", b"Coffee."))
        self.assertFalse(mc.status(self.root))
        self.assertEqual([p.read_bytes() for p in (self.root / "memory_backups").glob("*.md")], [self.original])

    def test_old_yes_cannot_apply_a_different_tested_edit(self):
        mc.propose(self.root, "Tea again.", "Coffee.")
        self.trial()
        decision = self.park()
        self.tool(state="discard")
        mc.propose(self.root, "Tea again.", "Water.")
        self.trial()
        self.assertIn("Not completed", self.settle(decision))
        self.assertEqual(self.live.read_bytes(), self.original)
        self.assertEqual(len(self.sent), 1)

    def test_unrelated_threads_never_see_candidate(self):
        mc.propose(self.root, "Tea again.", "Coffee.")
        paths = []
        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        def answer(*args, **kwargs):
            paths.append(pool.submit(memory_context.memory_path, self.root).result())
            return "first", []
        exam.ask_agent = answer
        self.trial()
        self.assertTrue(paths)
        self.assertEqual(set(paths), {self.live})

    def test_empty_or_broken_evaluation_cannot_be_approved(self):
        mc.propose(self.root, "Tea again.", "Coffee.")
        exam.examiner_call = lambda *args: '{"skip":true}'
        self.trial()
        self.assertTrue(self.agent.unproductive(self.tool(state="apply")))
        exam.examiner_call = lambda *args: 'invalid'
        self.trial()
        self.assertTrue(self.agent.unproductive(self.tool(state="apply")))
        self.assertFalse(self.sent)
        self.assertEqual(self.live.read_bytes(), self.original)

    def test_changed_memory_during_trial_cannot_be_certified(self):
        mc.propose(self.root, "Tea again.", "Coffee.")
        def answer(*args, **kwargs):
            self.live.write_bytes(self.original + b"New correction.\n")
            return "first", []
        exam.ask_agent = answer
        self.assertRaisesRegex(ValueError, "changed", self.trial)
        self.assertFalse(mc.status(self.root).get("trial"))
        self.assertIn("New correction.", self.live.read_text())

    def test_approval_after_correction_requires_rebase_new_exam_and_new_yes(self):
        self.tool(old="Tea again.", new="Coffee.")
        self.trial()
        old = self.park()
        self.original += b"New correction.\n"
        self.live.write_bytes(self.original)
        self.assertIn("changed after this candidate", self.settle(old))
        self.assertIn("rebase", self.tool(state="status"))
        self.tool(state="rebase")
        self.assertIn("trial", self.tool(state="apply"))
        self.trial()
        self.assertIn("Applied", self.settle(self.park()))
        self.assertEqual(self.live.read_bytes(), self.original.replace(b"Tea again.", b"Coffee."))

    def test_lost_or_duplicate_results_do_not_pair_by_position(self):
        self.sources.append(dict(id=2, said_at="2026-10-20", text="A second statement."))
        self.tool(old="Tea again.", new="Coffee.")
        real = exam.run_exam
        def duplicate(*args, **kwargs):
            result = real(*args, **kwargs)
            result["items"][1] = result["items"][0]
            return result
        swap = patch.object(exam, "run_exam", duplicate)
        swap.start()
        self.addCleanup(swap.stop)
        self.assertIn("mismatched", self.trial()["error"])
        self.assertTrue(self.agent.unproductive(self.tool(state="apply")))
        self.assertFalse(self.sent)
        self.assertEqual(self.live.read_bytes(), self.original)

    def test_parallel_tool_reads_and_wire_context_use_only_the_exam_copy(self):
        from tabularium.core import turn_loop
        self.tool(old="Tea again.", new="Coffee.")
        results = []
        self.agent._turn_notes[1] = ("", "private unrelated turn")
        calls = [("all", "read_memory", {"section": "all"}), ("core", "read_memory", {"section": "Core"})]
        class Provider:
            first = True
            def exchange(self, api_messages):
                if self.first:
                    self.first = False
                    blocks = [dict(type="tool_use", id=k, name=n, input=v) for k, n, v in calls]
                    return turn_loop.Exchange(blocks=blocks, calls=calls, history=api_messages)
                return turn_loop.Exchange(text='{"reply":"first"}', blocks=[], calls=[], history=api_messages)

        def answer(runtime, chat, question, mode):
            msgs = runtime.load_memory_context() + [dict(role="user", content=question)]
            runtime._attach_current_context(msgs, chat, attach=False)
            core, notes = runtime._current["core"], runtime._current["notes"]
            runtime.rehearsal(exam.CONSOLIDATION_TOOLS)(turn_loop.run)(runtime, msgs, chat, Provider())
            tools = [b["content"] for m in msgs if isinstance(m["content"], list)
                     for b in m["content"] if b.get("type") == "tool_result"]
            results.append((core, tools, self.agent.tool_read_memory(section="all"), notes))
            return "first", ["read_memory"]

        exam.ask_agent = answer
        actions = self.agent._inbox.directory / "actions"
        existing = set(actions.glob("*.json"))
        report = self.trial()
        self.assertEqual(set(actions.glob("*.json")), existing)
        self.assertFalse(report["error"], report["error"])
        self.assertEqual(len(results), 2)
        for side, (core, tools, live, notes) in enumerate(results):
            self.assertEqual(len(tools), 2)
            for view in [core] + tools:
                self.assertIn("Coffee." if side else "Tea again.", view)
                self.assertNotIn("Tea again." if side else "Coffee.", view)
            self.assertNotIn("Coffee.", live)
        self.assertTrue(all(not notes for _, _, _, notes in results))
