"""An installation's own cast, in a process of its own (2026-11-30).

Why: names were typed into prompts, tool descriptions and runtime messages, so an agent of another installation was
told about, and offered tools for, agents and an owner it did not have. Each case here starts a fresh interpreter on
a home with its own roster, builds the real agents, and reads what they present: the installation's names are there,
the suite's are not, and a role nobody fills is neither named as available nor reachable through a tool.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_no_names_in_the_package import forbidden, pattern

PROBE = r'''
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import agent_harness
from tabularium.core import roster, reply_envelope
from tabularium.core.outcome import Refused
out = {}
for key in roster.agents():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        agent = agent_harness.load_agent(key, Path(tmp))["runtime"]
        tools = agent.available_tools("anthropic")
        out[key] = {"prompt": agent.SYSTEM_PROMPT, "tools": json.dumps(tools + agent.get_tools("openai"), ensure_ascii=False),
                    "tool_names": [tool["name"] for tool in tools], "help": agent.config.help_text,
                    "display": agent.config.display, "task_display": agent._background.display}
        if agent.config.role.entry == "coordinator":
            answer = agent.tool_delegate({"action": "submit", "agent": "anyone", "brief": "x"}, 1)
            out[key]["delegate"] = [type(answer).__name__, str(answer)]
            schema = next((tool for tool in tools if tool["name"] == "delegate"), None)
            out[key]["delegate_enum"] = schema["input_schema"]["properties"]["agent"]["enum"] if schema else None
out["envelope"] = json.dumps(reply_envelope.SCHEMA, ensure_ascii=False)
print("RESULT " + json.dumps(out, ensure_ascii=False))
'''


def presented(cast):
    """What every agent of `cast` presents, read in a fresh process whose home holds only that roster."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        home = Path(home)
        (home / "roster.json").write_text(json.dumps(cast), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "TABULARIUM_ROSTER"}
        env.update(TABULARIUM_HOME=str(home), TABULARIUM_ROSTER=str(home / "roster.json"), PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")]), PYTHONIOENCODING="utf-8")
        done = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", PROBE, str(ROOT / "tests")], cwd=str(home), env=env,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=300)
        line = next((l for l in done.stdout.splitlines() if l.startswith("RESULT ")), None)
        if line is None:
            raise AssertionError(done.stdout[-1500:] + done.stderr[-3000:])
        return json.loads(line[7:])


def agent(key, role, name, short=None, handle=None):
    return {"key": key, "role": role, "display_name": name, "short_name": short or name, "title": role.capitalize(),
            "avatar": "", **({"handle": handle} if handle else {})}


class AnyCast(unittest.TestCase):
    def test_another_cast_reads_in_its_own_names_everywhere(self):
        cast = {"version": 1, "owner": {"name": "Sam"}, "agents": [
            agent("portia", "coordinator", "Portia"), agent("quill", "private", "Quill"),
            agent("lexicon", "librarian", "Lexicon", "Lex", "lex"), agent("vera", "engineer", "Verity", "Vera")]}
        seen = presented(cast)
        suite = pattern([word for word in forbidden() if word != "four agents"])
        for key in ("portia", "quill", "lexicon", "vera"):
            for part in ("prompt", "tools", "help"):
                found = sorted({m.group(0) for m in suite.finditer(seen[key][part])})
                self.assertEqual(found, [], f"{key} {part} names the suite's cast: {found}")
        self.assertEqual(suite.findall(seen["envelope"]), [])
        self.assertIn("Sam", seen["envelope"])
        self.assertIn("Sam", seen["portia"]["prompt"])
        self.assertEqual((seen["lexicon"]["display"], seen["lexicon"]["task_display"]), ("Lexicon", "Lexicon"))
        self.assertIn("You are Lexicon, normally Lex", seen["lexicon"]["prompt"])
        self.assertIn("Portia", seen["vera"]["prompt"])                      # the engineer knows who coordinates
        self.assertEqual(seen["portia"]["delegate_enum"], ["lex", "vera"])   # the handles the roster gives
        self.assertIn("Lex", seen["portia"]["tools"])

    def test_a_coordinator_alone_is_offered_no_delegate(self):
        seen = presented({"version": 1, "owner": {"name": "Sam"}, "agents": [agent("portia", "coordinator", "Portia")]})
        only = seen["portia"]
        self.assertNotIn("delegate", only["tool_names"])
        self.assertIsNone(only["delegate_enum"])
        self.assertEqual(only["delegate"][0], "Refused")
        self.assertIn("No delegate is configured", only["delegate"][1])
        self.assertNotIn("Use the delegate tool", only["prompt"])            # the worker note drops its delegation sentence
        suite = pattern([word for word in forbidden() if word != "four agents"])
        self.assertEqual(sorted({m.group(0) for m in suite.finditer(only["prompt"] + only["tools"])}), [])

    def test_a_cast_without_a_coordinator_still_builds(self):
        seen = presented({"version": 1, "owner": {"name": "Sam"}, "agents": [agent("vera", "engineer", "Vera")]})
        self.assertEqual(seen["vera"]["display"], "Vera")
        self.assertNotIn("the coordinator owns", seen["vera"]["prompt"])


if __name__ == "__main__":
    unittest.main()
