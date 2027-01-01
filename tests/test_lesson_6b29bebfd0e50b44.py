import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tabularium.records.background_runtime import TaskStore

ITEMS = [{"item": "deliver", "check": "delivered", "critical": True}]


class SteerShowsOpenTasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = TaskStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _park(self, ident, status, next_action):
        db = sqlite3.connect(self.store.database)
        db.execute("UPDATE tasks SET status=? WHERE id=?", (status, int(ident)))
        db.commit()
        db.close()
        cp = {"completed": "charts made", "next_action": next_action, "evidence": []}
        (self.store.directory(ident) / "checkpoint.json").write_text(json.dumps(cp), encoding="utf-8")

    def test_steer_returns_unfinished_next_action_of_parked_sibling(self):
        parked = self.store.start(1, "Redraw both charts on slide 19 of the open deck", completion_items=ITEMS)
        self._park(parked["id"], "needs_answer", "Insert left.png and right.png into slide 19, then update bullets")
        other = self.store.start(1, "Find a basket with two bubble waves", completion_items=ITEMS)
        result = self.store.control(1, other["id"], "steer", "Replace the left chart on slide 19; right chart untouched")
        open_tasks = result.get("open_elsewhere")
        self.assertIsInstance(open_tasks, list)
        ids = [t["id"] for t in open_tasks]
        self.assertIn(parked["id"], ids)
        entry = next(t for t in open_tasks if t["id"] == parked["id"])
        self.assertEqual(entry["status"], "needs_answer")
        self.assertIn("right.png", entry["next_action"])
        self.assertIn(str(parked["id"]), result.get("summary", ""))

    def test_finished_and_other_chat_tasks_are_not_listed(self):
        done = self.store.start(1, "Old finished job", completion_items=ITEMS)
        self._park(done["id"], "finished", "nothing")
        foreign = self.store.start(2, "Another chat job", completion_items=ITEMS)
        self._park(foreign["id"], "needs_answer", "foreign step")
        other = self.store.start(1, "Current job", completion_items=ITEMS)
        result = self.store.control(1, other["id"], "steer", "Change scope")
        ids = [t["id"] for t in result.get("open_elsewhere", [])]
        self.assertNotIn(done["id"], ids)
        self.assertNotIn(foreign["id"], ids)
        self.assertNotIn(other["id"], ids)


if __name__ == "__main__":
    unittest.main()
