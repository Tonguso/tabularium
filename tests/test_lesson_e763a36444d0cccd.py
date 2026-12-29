import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tabularium.agents.librarian import LibrarianApp


class LibrarianWriteHonoursWorkRoots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.agent_dir = base / "home" / "librarian"
        self.agent_dir.mkdir(parents=True)
        self.work_root = base / "Library"
        (self.work_root / "app").mkdir(parents=True)
        app = LibrarianApp.__new__(LibrarianApp)
        app.AGENT_DIR = self.agent_dir
        app.config = SimpleNamespace(work_roots=(str(self.work_root),), role=SimpleNamespace(short="Cal", learns=False))
        self.app = app

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_inside_declared_work_root_is_not_refused_by_librarian(self):
        for tool in ("write_file", "edit_file"):
            answer = self.app.dispatch_extra(tool, {"path": str(self.work_root / "app" / "config.py")}, 0)
            self.assertIsNone(answer, tool + " inside an agent.toml work root must fall through to the shared boundary")

    def test_write_inside_own_folder_still_allowed(self):
        self.assertIsNone(self.app.dispatch_extra("write_file", {"path": str(self.agent_dir / "scratch" / "x.txt")}, 0))

    def test_write_outside_roots_still_refused(self):
        outside = Path(self.tmp.name) / "elsewhere" / "x.txt"
        self.assertIsNotNone(self.app.dispatch_extra("write_file", {"path": str(outside)}, 0))


if __name__ == "__main__":
    unittest.main()
