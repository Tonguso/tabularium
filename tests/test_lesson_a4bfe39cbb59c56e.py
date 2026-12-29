import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_harness import make_agent, put

WORK = [{"item": "Receive delegated work", "check": "Read saved report", "critical": True}]


class StagedDependentOnStoppedUpstreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        for name in ("coordinator", "librarian", "engineer"):
            (home / name).mkdir(parents=True, exist_ok=True)
        self.store = make_agent("coordinator", home / "coordinator")._background
        self.tid = self.store.start(1, "Receive Cal work", completion_items=WORK)["id"]
        put(self.store, self.tid, "running")
        self.store.add_delegation(self.tid, "cal", "up-1", "schema change", "owner_decision")
        self.store.stage_delegation(self.tid, "cal", "down-1", "onboard one paper", "owner_decision", ["up-1"],
                                    {"request_id": "down-1", "question": "Onboard the paper.", "scope": "Onboard the paper."})
        self.dispatched = []
        self.store._chain_runner = lambda argv: self.dispatched.append(argv)

    def notices(self):
        return [c for c in self.store.pending_controls(self.tid) if "down-1" in c["text"]]

    def test_partial_upstream_surfaces_the_held_dependent_once(self):
        self.store.status_checker = lambda agent, rid: "partial" if rid == "up-1" else None
        self.store.refresh_delegations(self.tid)
        self.assertEqual(self.dispatched, [])
        notes = self.notices()
        self.assertEqual(len(notes), 1)
        self.assertIn("up-1", notes[0]["text"])
        self.store.refresh_delegations(self.tid)
        self.assertEqual(len(self.notices()), 1)

    def test_capped_upstream_also_surfaces(self):
        self.store.status_checker = lambda agent, rid: "capped" if rid == "up-1" else None
        self.store.refresh_delegations(self.tid)
        self.assertEqual(len(self.notices()), 1)


if __name__ == "__main__":
    unittest.main()

