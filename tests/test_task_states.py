"""A task that is paused is not a task that has ended (2026-12-06).

A release paused the background task that was mending a skill edit's trial case. Two things then went wrong at once.
The reader that decides "has the mending ended?" kept its own list of the states that mean "still going", and
"pausing" (added to the lifecycle on 2026-11-14) was not in it: the edit went back to the owner's list nine minutes
after he had approved it. And on a subscription route the pause did not stop the turn: it only made every tool call
fail, the model wrote "my tools stopped responding", and that sentence was saved as the task's result and shown to
him as what the agent had concluded.

What a status means is said once, in lifecycle; what ends a turn from inside a tool call is one set, handed to the
session by both live-session routes; a turn that returns while its task is being paused leaves no result.
"""
import ast
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import tabularium
from tests.agent_harness import make_agent, put
from tabularium.records import background_runtime, lifecycle

WORK = [{"item": "Do what the brief asks", "check": "Read the result", "critical": True}]


class StatesAreSaidOnce(unittest.TestCase):
    def test_every_status_of_the_lifecycle_has_exactly_one_meaning(self):
        named = set().union(*(start | end for start, end in lifecycle.OPS.values()))
        self.assertEqual(set(lifecycle.WORKING), set(lifecycle.PROCEEDING) | {"cancelling"})
        classes = dict(working=set(lifecycle.WORKING), waiting={lifecycle.WAITING}, asking={"needs_answer"}, rest=set(lifecycle.AT_REST))
        for status in sorted(named):
            self.assertEqual([name for name, members in classes.items() if status in members].__len__(), 1, status)
        self.assertEqual(set(lifecycle.IN_FLIGHT), classes["working"] | classes["waiting"])
        self.assertEqual(set(lifecycle.OPEN), set(lifecycle.IN_FLIGHT) | classes["asking"])
        self.assertIn("pausing", lifecycle.IN_FLIGHT)

    def test_no_other_module_keeps_its_own_list_of_live_statuses(self):
        package = Path(tabularium.__file__).parent
        statuses = set(lifecycle.OPEN) | set(lifecycle.AT_REST)         # a list of other words (a schema's enum) is not one
        copies = []
        for path in sorted(package.rglob("*.py")):
            if path.name == "lifecycle.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                    words = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
                    if {"queued", "running"} <= words <= statuses:
                        copies.append(f"{path.relative_to(package).as_posix()}:{node.lineno}")
        self.assertEqual(copies, [])


class APausedTurnLeavesNoResult(unittest.TestCase):
    def test_a_subscription_session_ends_when_its_task_is_paused(self):
        """The vendor's client turns an exception in a tool handler into that tool's error and lets the model go on.
        The fake does the same; before the fix the model's next words came back as the turn's reply."""
        import claude_agent_sdk as sdk
        from tabularium.models import subscription_runtime as bridge
        with tempfile.TemporaryDirectory() as tmp:
            agent = make_agent("coordinator", Path(tmp), background=True)
            agent._load_core_memory = lambda: ""
            store = agent._background
            agent.BACKGROUND_TASK_ID = "1"
            put(store, 1, "running")
            messages = [{"role": "user", "content": "Mend the case"}]
            agent.conversations[1] = messages
            ran = []
            agent.execute_tool = lambda tool, inputs, chat: ran.append(tool) or "ran"
            state = {}

            def server(name, version, tools):
                state["tools"] = {t.name: t for t in tools}
                return {}

            async def query(prompt, options):
                [p async for p in prompt]
                store.pause_running()                               # the release drains while the model is working
                try:
                    await state["tools"]["read_file"].handler({"path": "x"})
                except Exception:
                    pass                                            # the client reports a tool error to the model
                await asyncio.sleep(0)
                yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                        session_id="s", structured_output={"reply": "I didn't finish: my tools stopped responding."})

            with patch.object(bridge, "find_cli", return_value="fake.exe"), patch.object(bridge, "subscription_ready", return_value=(True, "")), \
                    patch.object(sdk, "create_sdk_mcp_server", side_effect=server), patch.object(sdk, "query", side_effect=query):
                with self.assertRaises(background_runtime.TaskStopped):
                    bridge.run_claude(agent, messages, 1, "test")
            self.assertEqual(ran, [])
            self.assertEqual(store.get(1)["status"], "pausing")

    def test_a_worker_whose_turn_returns_while_it_is_paused_writes_no_result_and_is_queued(self):
        from test_worker import STUB
        stub = STUB[:STUB.index("def run_turn(")] + '''
def run_turn(messages, chat):
    store.pause_running()
    return "I didn't finish: my tools stopped responding."
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"; root.mkdir()
            (root / "agent.py").write_text(stub, encoding="utf-8")
            store = background_runtime.TaskStore(root)
            task = store.start(1, "Mend the case", completion_items=WORK)["id"]
            self.assertEqual(store.launch_next(), task)
            store.processes[task].wait(timeout=15)
            log = (store.directory(task) / "worker.log").read_text(encoding="utf-8", errors="replace")
            self.assertEqual(store.get(task)["status"], "queued", log)
            self.assertFalse((store.directory(task) / "result.txt").exists())
            self.assertNotIn("Traceback", log)


if __name__ == "__main__":
    unittest.main()
