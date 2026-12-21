import unittest

from tabularium.core import agent_app


class PriorArtRuleTest(unittest.TestCase):
    def test_ops_block_requires_prior_art_research_before_proposals(self):
        text = agent_app.OPS_BLOCK
        self.assertIn("Prior art before proposals", text)
        self.assertIn("research it from its own sources", text)
        self.assertIn("never call a recollection 'the standard'", text)


if __name__ == "__main__":
    unittest.main()
