import re
import unittest
from pathlib import Path

import tabularium.core.tool_schemas as ts


class BackgroundTaskDeliveryContract(unittest.TestCase):
    def test_description_states_verbatim_delivery_and_no_review_hop(self):
        text = Path(ts.__file__).read_text(encoding="utf-8")
        m = re.search(r'"name":\s*"background_task",\s*"description":\s*f?"([^"]*)"', text)
        self.assertIsNotNone(m, "background_task description not found")
        desc = m.group(1).lower()
        self.assertIn("verbatim", desc)
        self.assertIn("never promise a review", desc)
        self.assertIn("report to you", desc)


if __name__ == "__main__":
    unittest.main()
