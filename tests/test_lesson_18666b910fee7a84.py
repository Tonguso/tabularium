import unittest

from tabularium.core import agent_app


class PracticeQuestionIsInformationTest(unittest.TestCase):
    def test_ops_block_keeps_practice_answers_inside_plan_scope(self):
        text = " ".join(agent_app.OPS_BLOCK.split())
        self.assertIn("A question about what practice exists is answered as information", text)
        self.assertIn("Map what you found onto the scope and the parts", text)
        self.assertIn("never written into the plan unasked", text)

    def test_existing_prior_art_rule_kept(self):
        text = " ".join(agent_app.OPS_BLOCK.split())
        self.assertIn("Prior art before proposals", text)
        self.assertIn("never call a recollection 'the standard'", text)


if __name__ == "__main__":
    unittest.main()
