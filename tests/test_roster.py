"""Who the agents are is the installation's data; what a role may do is the framework's (2026-11-30).

Why: the package held a table of four named agents, and the dashboard, the prompts and the tests each typed the names
again. Someone who set up one agent saw four on the dashboard, three of them "not set up", and every prompt named the
author's agents and the author. Now `<home>/roster.json` is the only place an identity is written, the loader refuses
a missing or wrong file with the command to run, and no list of agents lives in code.

(2026-10-15, still held: roles are passed explicitly, never inferred from a folder name, and no other file keeps its
own agent list.)"""
import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tabularium.core import roster
from tabularium.records import background_runtime as rt

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILES = sorted(p for p in (ROOT / "src" / "tabularium").rglob("*.py") if p.parts[-2] != "templates")
ONE = {"version": 1, "owner": {"name": "Sam"},
       "agents": [{"key": "portia", "role": "coordinator", "display_name": "Portia", "short_name": "Portia",
                   "title": "Chief of staff", "avatar": ""}]}


def written(folder, data):
    file = Path(folder) / roster.FILE
    file.write_text(json.dumps(data), encoding="utf-8")
    return file


class Loader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def changed(self, **fields):
        data = json.loads(json.dumps(ONE))
        data["agents"][0].update(fields)
        return data

    def test_one_agent_is_one_agent(self):
        cast = roster.load(written(self.home, ONE))
        self.assertEqual((cast.owner, cast.keys()), ("Sam", ("portia",)))
        agent = cast.role("portia")
        self.assertEqual((agent.entry, agent.display, agent.short, agent.title, agent.handle),
                         ("coordinator", "Portia", "Portia", "Chief of staff", "portia"))
        self.assertEqual((agent.delegates, agent.owner_budget, agent.workers, agent.env_var), (True, True, 1, "PORTIA_BACKGROUND_TASK"))
        self.assertIs(cast.by_role("coordinator"), agent)
        self.assertIsNone(cast.by_role("librarian"))            # a role nobody fills does not exist here

    def test_the_behaviour_of_a_role_is_the_frameworks_not_the_files(self):
        data = dict(ONE, agents=ONE["agents"] + [
            {"key": "lex", "role": "librarian", "display_name": "Lexicon", "short_name": "Lex", "title": "Librarian", "handle": "lx"}])
        librarian = roster.load(written(self.home, data)).role("lex")
        self.assertEqual((librarian.delegates, librarian.owner_budget, librarian.request_table, librarian.workers, librarian.handle),
                         (False, False, "research_requests", 2, "lx"))
        with self.assertRaisesRegex(roster.RosterError, "unknown field"):
            roster.load(written(self.home, self.changed(workers=9)))

    def test_a_missing_roster_is_an_error_that_says_what_to_run(self):
        with self.assertRaises(roster.RosterError) as caught:
            roster.load(self.home / roster.FILE)
        self.assertIn(str(self.home / roster.FILE), str(caught.exception))
        self.assertIn("tabularium --home", str(caught.exception))
        self.assertIn("init <role>", str(caught.exception))

    def test_a_wrong_roster_is_refused_with_the_field_named(self):
        two = dict(ONE, agents=ONE["agents"] * 2)
        second_coordinator = dict(ONE, agents=ONE["agents"] + [dict(ONE["agents"][0], key="other")])
        for data, said in ((dict(ONE, version=2), "version must be 1"),
                           ({"version": 1, "agents": []}, "owner.name"),
                           (dict(ONE, owner={"name": " "}), "owner.name"),
                           (dict(ONE, agents={}), "agents must be a list"),
                           (self.changed(role="butler"), r"agents\[0\]\.role must be one of coordinator"),
                           (self.changed(key="Portia"), r"agents\[0\]\.key"),
                           (self.changed(title=""), r"agents\[0\]\.title must be text"),
                           (self.changed(handle="the librarian"), r"agents\[0\]\.handle"),
                           (two, "key portia appears more than once"),
                           (second_coordinator, "role coordinator appears more than once")):
            with self.subTest(said=said), self.assertRaisesRegex(roster.RosterError, said):
                roster.load(written(self.home, data))
        (self.home / roster.FILE).write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(roster.RosterError, "not valid JSON"):
            roster.load(self.home / roster.FILE)

    def test_the_process_reads_its_homes_roster_and_rereads_it_when_it_changes(self):
        written(self.home, ONE)
        env = {k: v for k, v in os.environ.items() if k != "TABULARIUM_ROSTER"}
        with patch.dict(os.environ, dict(env, TABULARIUM_HOME=str(self.home)), clear=True):
            self.assertEqual(roster.agents(), ("portia",))
            self.assertEqual(roster.owner(), "Sam")
            with self.assertRaisesRegex(roster.RosterError, "Unknown agent 'coordinator'"):
                roster.role("coordinator")
            with self.assertRaisesRegex(roster.RosterError, "no librarian"):
                roster.role_of("librarian")
            roster.add(self.home, {"key": "vera", "role": "engineer", "display_name": "Vera", "short_name": "Vera",
                                   "title": "Engineer", "avatar": ""})
            self.assertEqual(roster.agents(), ("portia", "vera"))
            (self.home / roster.FILE).unlink()
            with self.assertRaisesRegex(roster.RosterError, "has no roster"):
                roster.agents()

    def test_adding_an_agent_is_checked_like_reading_one(self):
        with self.assertRaisesRegex(roster.RosterError, "--owner"):
            roster.add(self.home, ONE["agents"][0])                        # a new roster needs the owner's name
        self.assertFalse((self.home / roster.FILE).exists())
        roster.add(self.home, ONE["agents"][0], "Sam")
        with self.assertRaisesRegex(roster.RosterError, "more than once"):
            roster.add(self.home, dict(ONE["agents"][0], key="second"))    # a second coordinator
        self.assertEqual(roster.load(self.home / roster.FILE).keys(), ("portia",))   # the refused entry was not written


class Roles(unittest.TestCase):
    def test_roles_are_explicit_not_inferred_from_the_folder(self):
        librarian, coordinator = roster.role_of("librarian"), roster.role_of("coordinator")
        store = rt.TaskStore(ROOT / librarian.name)                     # no role passed: the coordinator's, whatever the folder says
        self.assertEqual(store.role, coordinator)
        with tempfile.TemporaryDirectory() as tmp:                      # never a folder inside the repository
            store = rt.TaskStore(Path(tmp) / "anything", librarian)
        self.assertEqual((store.role.delegates, store.role.owner_budget, store.role.request_table, store.worker_limit()),
                         (False, False, "research_requests", 2))
        self.assertEqual(store.display, librarian.display)
        self.assertEqual(librarian.env_var, librarian.name.upper() + "_BACKGROUND_TASK")

    def test_no_file_keeps_an_agent_list_of_its_own(self):
        """A tuple, list or set of the suite's agent keys, or a dict keyed by them, typed into the package."""
        keys = {agent.name for agent in roster.current().agents if agent.name != agent.entry}   # a role's own word is the framework's
        offenders = []
        for path in RUNTIME_FILES:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                    names = {n.value for n in node.elts if isinstance(n, ast.Constant) and isinstance(n.value, str)}
                elif isinstance(node, ast.Dict):
                    names = {n.value for n in node.keys if isinstance(n, ast.Constant) and isinstance(n.value, str)}
                else:
                    continue
                if len(names & keys) >= 2:
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
