import unittest

from tabularium.core import agent_app


class PlanConsistencyRuleTest(unittest.TestCase):
    def test_ops_block_checks_follow_up_against_standing_plan(self):
        text = agent_app.OPS_BLOCK
        self.assertIn("Plan consistency", text)
        self.assertIn("check it against the plan or recommendation already given in this conversation", text)
        self.assertIn("made redundant by it, say so in the first line", text)

    def test_existing_judgment_rules_kept(self):
        text = agent_app.OPS_BLOCK
        self.assertIn("Do not let a prior assistant answer or confident assertion count as independent evidence.", text)
        self.assertIn("Prior art before proposals", text)


if __name__ == "__main__":
    unittest.main()
