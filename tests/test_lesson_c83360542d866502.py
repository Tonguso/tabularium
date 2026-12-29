import json
import tempfile
import unittest
from pathlib import Path

from tabularium.records import task_cost


class DelegateBudgetPauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.task = Path(self.tmp.name) / "7"
        self.task.mkdir()

    def write_context(self, contract):
        (self.task / "context.json").write_text(json.dumps({"contract": contract}), encoding="utf-8")

    def test_delegate_pauses_at_twice_its_brief_target(self):
        self.write_context({"budget_effective_tokens": 100_000})
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 150_000}), "over_target")
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 200_000}), "paused")
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 270_000}), "paused")

    def test_raised_target_lifts_the_pause(self):
        self.write_context({"budget_effective_tokens": 100_000})
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 210_000}), "paused")
        task_cost.set_target(self.task, 300_000)
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 210_000}), "work")

    def test_task_without_brief_target_never_pauses(self):
        self.write_context({})
        (self.task / "checkpoint.json").write_text(json.dumps({"estimate_effective_tokens": 50_000}), encoding="utf-8")
        self.assertEqual(task_cost.phase(self.task, {"estimated_effective_tokens": 500_000}), "over_estimate")


if __name__ == "__main__":
    unittest.main()
