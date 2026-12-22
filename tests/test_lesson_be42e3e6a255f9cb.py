"""A hand-off's receiving task carries the follow-on steps the foreground promised (merge, release, push), so it
does not stop at acceptance and leave the owner's approved work 'not started'."""
import contextlib, io, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace as NS

from agent_harness import make_agent, put
from tabularium.records.background_runtime import WAITING

CHAT = 1


class HandoffFollowThrough(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "coordinator"; root.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            self.agent = make_agent("coordinator", root)
        self.agent.BACKGROUND_TASK_ID = ""
        self.store = self.agent._background
        for t in self.store.status(CHAT):
            put(self.store, t["id"], "finished")
        self.runner = lambda argv: NS(returncode=0, stdout=json.dumps({"status": "queued", "request_id": "r"}), stderr="")

    def test_follow_on_steps_reach_the_receiving_task(self):
        items = [{"item": "fix lands on a branch with a red test", "check": "test fails on master, passes on branch", "critical": True, "early": True}]
        steps = ["run the full suite and merge the branch", "release the new version and push it to GitHub"]
        self.agent.tool_delegate(action="submit", chat_id=CHAT, agent="vit", brief="Fix defect 2.", purpose="defect 2 fix",
                                 completion_items=items, completion_condition="Defect fixed", budget_tokens=50000,
                                 allowed_paths=[str(Path(self.tmp.name) / "repo")], then=steps, _runner=self.runner)
        owner = [t for t in self.store.status(CHAT) if t["status"] == WAITING][0]
        for step in steps:
            self.assertIn(step, owner["request"])
        from tabularium.records import verification
        saved = [it["item"] for it in verification.saved_items(self.store, owner["id"])]
        for step in steps:
            self.assertTrue(any(step in s for s in saved), saved)


if __name__ == "__main__":
    unittest.main()
