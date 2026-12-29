import unittest
from pathlib import Path
from unittest import mock

import agent_harness  # noqa: F401
from tabularium.memory import work_facts


HIT = {
    "id": "f1",
    "agent": "coordinator",
    "kind": "user_preference",
    "subject": "deck charts",
    "content": "Deck charts use the owner's palette; no red for series.",
    "source": "message:101",
    "quote": "why not use my palette and template?",
    "repeat_count": 1,
    "condition": "",
}


class QuoteFirstPreferenceBlock(unittest.TestCase):
    def _block(self):
        with mock.patch.object(work_facts, "search", return_value=[dict(HIT)]):
            return work_facts.format_block(Path("."), "deck chart colours")

    def test_header_does_not_call_paraphrase_verified(self):
        block = self._block()
        header = block.splitlines()[0].lower()
        self.assertNotIn("verified", header.replace("not verified", ""))
        self.assertIn("paraphrase", header)

    def test_quote_precedes_paraphrase_and_is_marked_binding(self):
        block = self._block()
        line = next(l for l in block.splitlines() if "f1" in l)
        self.assertLess(line.index(HIT["quote"]), line.index(HIT["content"]))
        self.assertIn("paraphrase", line.lower())


if __name__ == "__main__":
    unittest.main()
