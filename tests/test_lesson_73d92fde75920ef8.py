import unittest

from tabularium.core.agent_app import OPS_BLOCK


class MetricCapabilityTest(unittest.TestCase):
    def test_metric_capability_rule_present(self):
        self.assertIn("Metric capability", OPS_BLOCK)
        self.assertIn("equals by construction", OPS_BLOCK)
        self.assertIn("never predict the direction of a number not yet computed", OPS_BLOCK)
        self.assertIn("question the measure itself", OPS_BLOCK)

    def test_question_continuity_kept(self):
        self.assertIn("Question continuity", OPS_BLOCK)
        self.assertIn("change of question", OPS_BLOCK)


if __name__ == "__main__":
    unittest.main()
