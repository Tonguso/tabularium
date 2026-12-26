import json
from pathlib import Path
import tempfile
import unittest

from agent_harness import make_agent
from tabularium.memory import fact_extractor


class FactExtractorReplyContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.coordinator_dir = Path(self.tmp.name) / "coordinator"
        self.coordinator_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_extractor_sees_the_assistant_turn_the_owner_was_answering(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        coordinator.MEMORY_FILE.write_text("# Core\n", encoding="utf-8")
        coordinator._recall.record(1, [{"role": "assistant", "content": "The daily basket BSADF signal backtest on thematic baskets: exits perform like plain momentum."}], "telegram")
        coordinator._recall.note(1, "Take-profit needs proper research; you say this signal is on par with plain momentum, you are wrong.", "telegram")
        seen = []

        def fake_examiner(prompt, schema):
            seen.append(prompt)
            return json.dumps({"items": []})

        fact_extractor.extract_for_chat(coordinator, 1, examiner=fake_examiner)
        self.assertEqual(len(seen), 1)
        self.assertIn("daily basket BSADF signal backtest", seen[0])

    def test_assistant_context_is_never_a_quote_source(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        coordinator.MEMORY_FILE.write_text("# Core\n", encoding="utf-8")
        coordinator._recall.record(1, [{"role": "assistant", "content": "Shall I run the intraday version on minute bars next week?"}], "telegram")
        mid = coordinator._recall.note(1, "Exit timing for this signal must get dedicated research before anything else.", "telegram")

        def fake_examiner(prompt, schema):
            return json.dumps({"items": [{"message_id": mid, "quote": "run the intraday version on minute bars", "kind": "user_decision", "content": "Run intraday version.", "supersedes": ""}]})

        out = fact_extractor.extract_for_chat(coordinator, 1, examiner=fake_examiner)
        self.assertEqual(out["recorded"], [])


if __name__ == "__main__":
    unittest.main()
