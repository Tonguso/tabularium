import unittest
from tabularium.agents import coordinator, engineer, librarian


class TestTelegramProgressiveChunking(unittest.TestCase):
    def test_telegram_prompts_enforce_progressive_chunking_past_1500_chars(self):
        for mod, cfg_name in ((coordinator, "DEFAULT"), (librarian, "DEFAULT"), (engineer, "DEFAULT")):
            cfg = getattr(mod, cfg_name)
            prompt = cfg["telegram_prompt"] if isinstance(cfg, dict) else getattr(cfg, "telegram_prompt", "")
            self.assertIn("1,500", prompt)
            low = prompt.lower()
            self.assertTrue("chunk" in low or "piece" in low or "part" in low)
            self.assertIn("document", low)


if __name__ == "__main__":
    unittest.main()
