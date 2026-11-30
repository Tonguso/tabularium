"""The package names nobody (2026-11-30).

Why: the agents' names, their titles, their number and the owner's name were typed into the framework (the roster
table, the dashboard page, prompts, tool descriptions, runtime messages, comments), so an installation with one agent
showed four and every prompt addressed the author. Identity now comes from the home's roster.json. This test keeps it
so: no file under src/tabularium may contain, in any case and as a whole word, the name of anyone in the suite's
roster (tests/roster.json: the owner, each agent's display and short name, and its key where the key is not simply
its role's word) or the phrase "four agents". File names count, and so do comments: they are published too.

The forbidden words are read from the roster, never written here, so this file stays free of them as well.
"""
import json
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "tabularium"
BINARY = {".pyc", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".apk", ".woff", ".woff2", ".ttf", ".sqlite3", ".db"}
PHRASES = ("four agents",)


def forbidden(roster_file=ROOT / "tests" / "roster.json"):
    """The words of a roster that must not appear in the package."""
    cast = json.loads(Path(roster_file).read_text(encoding="utf-8"))
    words = {cast["owner"]["name"], *cast["owner"].get("never_written", [])}
    for agent in cast["agents"]:
        words |= {agent["display_name"], agent["short_name"]}
        if agent["key"] != agent["role"]:
            words.add(agent["key"])
    return sorted({word.strip() for word in words if word.strip()} | set(PHRASES), key=str.casefold)


def pattern(words):
    """One expression for all the words: any case, not inside a longer run of letters or digits (an underscore is a
    boundary, so an identifier built on a name is found)."""
    return re.compile(r"(?<![^\W_])(?:" + "|".join(re.escape(word).replace(r"\ ", r"\s+") for word in words) + r")(?![^\W_])",
                      re.IGNORECASE)


def hits(folder, words):
    """["relative/path:line: text"] for every forbidden word in a file's text or in a file's name under `folder`."""
    found, expression = [], pattern(words)
    for path in sorted(Path(folder).rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        relative = path.relative_to(folder).as_posix()
        if expression.search(path.stem):
            found.append(f"{relative}: file name")
        if path.suffix.lower() in BINARY:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if expression.search(line):
                found.append(f"{relative}:{number}: {line.strip()[:120]}")
    return found


class NoNames(unittest.TestCase):
    def test_the_package_names_nobody(self):
        found = hits(PACKAGE, forbidden())
        self.assertEqual(found, [], f"{len(found)} place(s) in src/tabularium name someone from the roster:\n" + "\n".join(found[:60]))

    def test_the_scan_finds_a_name_wherever_it_hides(self):
        """The scan must fail on what it is for, or a clean result means nothing."""
        words = forbidden()
        cast = json.loads((ROOT / "tests" / "roster.json").read_text(encoding="utf-8"))
        owner, first = cast["owner"]["name"], cast["agents"][0]
        short = next(agent["short_name"] for agent in cast["agents"] if agent["short_name"] != agent["display_name"])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            planted = {
                "prompt.py": f'TEXT = "Ask {owner} first."\n',
                "comment.py": f"x = 1  # {first['display_name'].upper()} said so\n",
                "identifier.py": f"def unquoted_{owner.lower()}_lines():\n    pass\n",
                "page.html": f"<option>{first['display_name']}</option>\n",
                "page.js": f"const who={{a:'{short.lower()}'}};\n",
                "style.css": "/* four  AGENTS on one board */\n",
                "notes.md": f"{short}'s brief\n",
                f"assets/{first['display_name'].lower()}.svg": "<svg/>\n",
            }
            clean = {"clean.py": f'CALL = "calculate the vital totals for {owner}son"\n', "plain.md": "four agentsmith\n"}
            for name, text in {**planted, **clean}.items():
                (tmp / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp / name).write_text(text, encoding="utf-8")
            found = hits(tmp, words)
            for name in planted:
                self.assertTrue(any(line.startswith(name + ":") for line in found), f"not found in {name}: {found}")
            self.assertFalse([line for line in found if line.startswith(tuple(clean))], found)   # longer words are not names

    def test_a_key_that_is_its_roles_word_is_not_forbidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "roster.json"
            file.write_text(json.dumps({"version": 1, "owner": {"name": "Sam"}, "agents": [
                {"key": "coordinator", "role": "coordinator", "display_name": "Portia", "short_name": "Po", "title": "t"}]}), encoding="utf-8")
            self.assertEqual(forbidden(file), ["four agents", "Po", "Portia", "Sam"])


if __name__ == "__main__":
    unittest.main()
