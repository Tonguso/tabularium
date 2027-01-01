import unittest

from tabularium.core.agent_app import OPS_BLOCK


class MetricCapabilityKeepsQuestionTest(unittest.TestCase):
    def test_prejudging_example_removed(self):
        self.assertNotIn("sits near the base rate under every definition", OPS_BLOCK)

    def test_realistic_assumptions_named(self):
        self.assertIn("real-world version of {owner}'s question", OPS_BLOCK)
        self.assertIn("realised win rather than an expected one", OPS_BLOCK)

    def test_question_stays_fixed(self):
        self.assertIn("never by one that answers a different question", OPS_BLOCK)

    def test_existing_phrases_kept(self):
        for phrase in ("Metric capability", "equals by construction", "never predict the direction of a number not yet computed", "question the measure itself", "Question continuity", "change of question"):
            self.assertIn(phrase, OPS_BLOCK)


if __name__ == "__main__":
    unittest.main()
