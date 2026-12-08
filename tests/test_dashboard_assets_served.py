"""Every picture the dashboard page asks for is one the server serves, from a file that exists.

The server serves a fixed list of files. When that list named a file that was not in the package, and no longer
named the one the page asks for, the page showed a broken logo for a week and nothing failed.
"""
import re
import unittest
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "src" / "tabularium" / "dashboard"
SERVED = dict(re.findall(r"static\['(/assets/[^']+)'\]=\('([^']+)'", (DASHBOARD / "server.py").read_text(encoding="utf-8")))


class DashboardAssets(unittest.TestCase):
    def test_every_served_asset_is_a_file(self):
        self.assertTrue(SERVED)
        missing = sorted(name for name in SERVED.values() if not (DASHBOARD / "static" / name).is_file())
        self.assertEqual(missing, [], "the server lists these files but the package does not hold them")

    def test_every_asset_the_page_names_is_served(self):
        asked = set()
        for name in ("index.html", "manifest.webmanifest", "app.js", "messaging.js", "style.css"):
            asked |= set(re.findall(r"/assets/[\w.-]+\.\w+", (DASHBOARD / "static" / name).read_text(encoding="utf-8")))
        self.assertTrue(asked)
        self.assertEqual(sorted(asked - set(SERVED)), [], "the page asks for these but the server refuses them")


if __name__ == "__main__":
    unittest.main()
