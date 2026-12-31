import unittest

from tabularium.core.agent_app import OPS_BLOCK


class QuestionContinuityTest(unittest.TestCase):
    def test_replacement_method_must_restate_question(self):
        self.assertIn("Question continuity", OPS_BLOCK)
        self.assertIn("measures the same question", OPS_BLOCK)
        self.assertIn("change of question", OPS_BLOCK)

    def test_plan_consistency_kept(self):
        self.assertIn("Plan consistency", OPS_BLOCK)


if __name__ == "__main__":
    unittest.main()
