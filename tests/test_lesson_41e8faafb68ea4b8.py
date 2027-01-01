import unittest
from pathlib import Path
import tabularium.core.tool_schemas as ts


class ReviewOutputResearchChecks(unittest.TestCase):
    def _desc(self):
        src = Path(ts.__file__).read_text(encoding="utf-8")
        i = src.index('"name":"review_output"')
        j = src.index('"input_schema"', i)
        return src[i:j].lower()

    def test_requires_prior_conclusion_reconciliation(self):
        d = self._desc()
        self.assertIn("earlier delivered conclusion", d)

    def test_requires_aggregate_rebuild_from_components(self):
        d = self._desc()
        self.assertIn("rebuild the aggregate from", d)


if __name__ == "__main__":
    unittest.main()
