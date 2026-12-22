"""Acceptance tests for Phase 5: self-code route, sparse <home> worktree, 3-seam protected boundary, release safety (R1-R7), and local-fault watchdog."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import agent_harness  # noqa: F401
from tabularium.core import roster
from tabularium.learning import layers, learning


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _init_mini_framework_repo(home: Path) -> Path:
    """Create a realistic mini `<home>` Git repository with `src/tabularium`, `tests`, `docs`, and untracked agent runtime dirs."""
    (home / "src" / "tabularium" / "tools").mkdir(parents=True, exist_ok=True)
    (home / "src" / "tabularium" / "ops").mkdir(parents=True, exist_ok=True)
    (home / "tests").mkdir(parents=True, exist_ok=True)
    (home / "docs").mkdir(parents=True, exist_ok=True)
    (home / "dashboard").mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)

    (home / "src" / "tabularium" / "__init__.py").write_text("", encoding="utf-8")
    (home / "src" / "tabularium" / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
        'def divisor_adjust(price: float, factor: float) -> float:\n    return price * factor  # bug: should divide\n',
        encoding="utf-8",
    )
    (home / "src" / "tabularium" / "ops" / "watchdog.py").write_text("# protected watchdog\n", encoding="utf-8")
    (home / "src" / "tabularium" / "ops" / "supervisor.py").write_text("# protected supervisor\n", encoding="utf-8")
    (home / "tests" / "test_base.py").write_text(
        "import unittest\nclass BaseTest(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
        encoding="utf-8",
    )
    real_roster = Path(__file__).resolve().parent / "roster.json"
    if real_roster.is_file():
        shutil.copy2(real_roster, home / "tests" / "roster.json")
    (home / "POLICY.md").write_text("# Policy\n", encoding="utf-8")

    for role_spec in roster.current().agents:
        ad = home / role_spec.name
        (ad / "task_state" / "background").mkdir(parents=True, exist_ok=True)
        (ad / "skills" / "talk-like-a-human-being").mkdir(parents=True, exist_ok=True)
        (ad / "skills" / "talk-like-a-human-being" / "runtime-core.md").write_text("Plain.\n", encoding="utf-8")
        (ad / "SKILL.md").write_text("# Identity\n\n## Lessons\n", encoding="utf-8")
        (ad / "memory.md").write_text("# Memory\n", encoding="utf-8")

    (home / ".gitignore").write_text(
        "\n".join(["dashboard/", "logs/", ".release/", *(f"{r.name}/" for r in roster.current().agents)]) + "\n",
        encoding="utf-8",
    )

    _git(home, "init")
    _git(home, "config", "user.name", roster.owner())
    _git(home, "config", "user.email", "owner@example.com")
    _git(home, "add", "src", "tests", "docs", "POLICY.md", ".gitignore")
    _git(home, "commit", "-m", "Initial baseline commit")
    return home


_TEST_ITEMS = [{"item": "Implement fix", "check": "Tests pass", "critical": True}]


def _seed_owner_msg(root: Path, chat_id: int, msg_id: int, text: str) -> None:
    from tabularium.memory.conversation_recall import ConversationRecall

    recall = ConversationRecall(root)
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-{msg_id}", str(chat_id), "user", "2026-12-11", "exact", text, "telegram", 1796800000.0),
        )
    del recall


class _NeverDone:
    def done(self):
        return False


def _request(home: Path) -> dict:
    return json.loads((home / "dashboard" / "restart_status.json").read_text(encoding="utf-8"))


def _end_release(home: Path) -> None:
    """Stand in for the supervisor finishing the release in flight."""
    record = _request(home)
    record["status"] = "complete"
    (home / "dashboard" / "restart_status.json").write_text(json.dumps(record), encoding="utf-8")


def _supervisor_takes(test, home: Path) -> None:
    """The record as written is one the supervisor's own step advances: a record it cannot process is marked failed,
    and a failed release starts nothing (a rollback that wrote its own half-made record stopped every agent)."""
    from tabularium.ops import supervisor

    with mock.patch.object(supervisor, "ROOT", home):
        supervisor.release_step([], None, lambda *a, **kw: _NeverDone())
    test.assertEqual(_request(home)["status"], "testing", _request(home).get("message"))


class SelfCodeRouteAndWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = _init_mini_framework_repo(Path(self.tmp.name))
        self.coord_name = roster.role_of("coordinator").name
        self.eng_role = roster.role_of("engineer")
        self.coord_dir = self.home / self.coord_name
        self.eng_dir = self.home / self.eng_role.name
        _seed_owner_msg(self.coord_dir, 1, 7, "Divisor multiplied instead of divided")

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    # 5.1 & 5.2 Change spec + Red Check on LKG snapshot: passing test refused ("test is not red"), failing test reaches Harness edit
    def test_red_check_refuses_passing_test_and_accepts_failing_test(self):
        from tabularium.learning import code_changes
        from tabularium.ops import release

        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            base_id = release.identity(self.home)
            release.record_lkg(self.home, base_id)

            key_green = learning.propose(self.coord_dir, 1, "Trivial green spec", "message:7", "engineering")
            green_test = (
                "import unittest\n"
                "from tabularium.tools.sample_calc import divisor_adjust\n"
                "class T(unittest.TestCase):\n"
                "    def test_already_passes(self):\n"
                "        self.assertEqual(divisor_adjust(10.0, 2.0), 20.0)\n"
            )
            with self.assertRaisesRegex(ValueError, "test is not red"):
                code_changes.propose_code_spec(
                    self.home,
                    self.coord_dir,
                    1,
                    key_green,
                    target_path="src/tabularium/tools/sample_calc.py",
                    anchor="return price * factor",
                    spec_markdown="# Fix divisor\n\npersisted formats touched: none\n",
                    test_code=green_test,
                )

            key_red = learning.propose(self.coord_dir, 1, "Divisor adjustment multiplied instead of divided", "message:7", "engineering")
            red_test = (
                "import unittest\n"
                "from tabularium.tools.sample_calc import divisor_adjust\n"
                "class T(unittest.TestCase):\n"
                "    def test_divides_by_factor(self):\n"
                "        self.assertEqual(divisor_adjust(10.0, 2.0), 5.0)\n"
            )
            res = code_changes.propose_code_spec(
                self.home,
                self.coord_dir,
                1,
                key_red,
                target_path="src/tabularium/tools/sample_calc.py",
                anchor="return price * factor",
                spec_markdown="# Fix divisor\n\npersisted formats touched: none\n",
                test_code=red_test,
            )
            self.assertEqual(res["status"], "proposed")
            red_json = json.loads((self.coord_dir / "task_state" / "change_specs" / key_red / "red.json").read_text(encoding="utf-8"))
            self.assertTrue(red_json["is_red"])
            cards = learning.proposals(self.coord_dir, 1)
            card = next(c for c in cards if c["key"] == key_red)
            self.assertEqual(card["verdict_prefix"], "Harness edit")

    # 5.3 & R1 Sparse <home> worktree isolation: engineer edits inside sparse worktree leave live <home>/src & tests untouched; fail-closed if worktree fails
    def test_sparse_home_worktree_isolation_and_fail_closed(self):
        from tabularium.records import worktree
        from tabularium.records.background_runtime import TaskStore

        eng_store = TaskStore(self.eng_dir, self.eng_role)
        row = eng_store.start(
            1,
            "Implement lesson-div",
            "",
            extra={
                "notify_telegram": False,
                "lesson_origin": "lesson-div",
                "contract": {"allowed_paths": [str(self.home / "src" / "tabularium" / "tools" / "sample_calc.py")]},
            },
            completion_items=_TEST_ITEMS,
        )
        tid = row["id"]
        live_target = self.home / "src" / "tabularium" / "tools" / "sample_calc.py"
        before_sha = hashlib.sha256(live_target.read_bytes()).hexdigest()

        info = worktree.ensure_task_worktree(
            eng_store,
            tid,
            allowed_paths=[str(live_target)],
            allow_home_sparse=True,
            lesson_origin="lesson-div",
        )
        self.assertIsNotNone(info)
        wt_path = Path(info["worktree"])
        self.assertTrue((wt_path / "src" / "tabularium" / "tools" / "sample_calc.py").is_file())
        # Agent runtime folders are NOT checked out into the sparse worktree
        self.assertFalse((wt_path / self.coord_name / "task_state").exists())

        with worktree.activate_env(info):
            remapped = Path(worktree.remap_path(str(live_target)))
            self.assertNotEqual(remapped.resolve(), live_target.resolve())
            remapped.write_text(
                "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                encoding="utf-8",
            )

        # Live checkout is 100% untouched before owner Harness release approval!
        self.assertEqual(hashlib.sha256(live_target.read_bytes()).hexdigest(), before_sha)

        # Fail-closed check: if git repo cannot be opened for a lesson_origin task, raise ValueError instead of returning None!
        non_git_file = Path(tempfile.gettempdir()) / f"not_a_repo_{time.time_ns()}.py"
        non_git_file.write_text("x = 1\n", encoding="utf-8")
        try:
            with self.assertRaises(ValueError):
                worktree.ensure_task_worktree(
                    eng_store,
                    tid + 999,
                    allowed_paths=[str(non_git_file)],
                    allow_home_sparse=True,
                    lesson_origin="lesson-div",
                )
        finally:
            non_git_file.unlink(missing_ok=True)
            worktree.discard_task(eng_store, tid)

    # 5.4, 5.5, R5 Protected boundary enforced independently at all 3 seams: (a) layers.target, (b) worktree.merge_task, (c) release.certify
    def test_three_seam_protected_boundary_independent_enforcement(self):
        from tabularium.ops import release
        from tabularium.records import worktree
        from tabularium.records.background_runtime import TaskStore

        # Seam A: layers.target refuses protected file (and layers.py itself, 5.5) and writes protected_report.md
        for prot_rel in ("src/tabularium/ops/watchdog.py", "src/tabularium/learning/layers.py", "tests/test_replay.py"):
            (self.home / prot_rel).parent.mkdir(parents=True, exist_ok=True)
            if not (self.home / prot_rel).is_file():
                (self.home / prot_rel).write_text("# protected\n", encoding="utf-8")
            with self.assertRaises(layers.ProtectedTargetError):
                layers.target(
                    self.coord_dir,
                    prot_rel,
                    allow_code=True,
                    lesson_key="lesson-prot-a",
                    repo_root=self.home,
                )
        self.assertTrue((self.coord_dir / "task_state" / "change_specs" / "lesson-prot-a" / "protected_report.md").is_file())

        # Seam B (tested independently without calling layers.target): worktree.merge_task refuses protected diff OR out-of-allowed_paths diff
        eng_store = TaskStore(self.eng_dir, self.eng_role)
        allowed = [str(self.home / "src" / "tabularium" / "tools" / "sample_calc.py")]
        t1 = eng_store.start(1, "Lesson task", "", extra={"notify_telegram": False, "lesson_origin": "lesson-prot-b"}, completion_items=_TEST_ITEMS)["id"]
        info1 = worktree.ensure_task_worktree(eng_store, t1, allowed_paths=allowed, allow_home_sparse=True, lesson_origin="lesson-prot-b")
        (Path(info1["worktree"]) / "src" / "tabularium" / "ops" / "supervisor.py").write_text("# tampered\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "PROTECTED|allowed_paths"):
            worktree.merge_task(eng_store, t1)
        worktree.discard_task(eng_store, t1)

        # Seam C (tested independently by committing directly in git): release.certify refuses lesson-tagged commit touching PROTECTED
        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            base_id = release.identity(self.home)
            release.record_lkg(self.home, base_id)
            (self.home / "src" / "tabularium" / "ops" / "watchdog.py").write_text("# direct tamper\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/ops/watchdog.py")
            _git(self.home, "commit", "-m", "Harness lesson-tamper: touch watchdog")
            _git(self.home, "tag", "harness/lesson-tamper")
            bad_target = release.identity(self.home)
            with self.assertRaisesRegex(RuntimeError, "PROTECTED|protected"):
                release.certify(self.home, bad_target, [])
            # Reset commit so repo stays clean
            _git(self.home, "tag", "-d", "harness/lesson-tamper")
            _git(self.home, "reset", "--hard", base_id["commit"])

    # R1 & R3 & R7: LKG snapshot preserved past KEEP_SNAPSHOTS, two lesson commits refused by certify, mid-release merge refused
    def test_lkg_snapshot_preservation_one_change_rule_and_release_lock(self):
        from tabularium.ops import release
        from tabularium.records import worktree
        from tabularium.records.background_runtime import TaskStore

        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            lkg_id = release.identity(self.home)
            release.snapshot(lkg_id, self.home)
            release.record_lkg(self.home, lkg_id)
            self.assertIn("harness/lkg", _git(self.home, "tag", "--list", "harness/lkg").stdout)

            # Create 3 newer commits and call snapshot() on each -> KEEP_SNAPSHOTS=2 prunes intermediate ones, NEVER lkg!
            for idx in range(1, 4):
                (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                    f"def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor + {idx}*0\n",
                    encoding="utf-8",
                )
                _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
                _git(self.home, "commit", "-m", f"Harness lesson-c{idx}: update {idx}")
                _git(self.home, "tag", f"harness/lesson-c{idx}")
                release.snapshot(release.identity(self.home), self.home)

            lkg_snap_dir = self.home / ".release" / lkg_id["commit"] / "src"
            self.assertTrue(lkg_snap_dir.is_dir(), "LKG snapshot was pruned!")

            # R3: certify refuses range from LKG containing >1 lesson commit, naming keys
            multi_target = release.identity(self.home)
            with self.assertRaisesRegex(RuntimeError, "lesson-c1.*lesson-c2|multiple lesson"):
                release.certify(self.home, multi_target, [])

            # One lesson commit beside another author's commit since last-known-good is an ordinary release
            _git(self.home, "reset", "--hard", lkg_id["commit"])
            for name, message in (("sample_calc.py", "Harness lesson-solo: one lesson"), ("other.py", "An author's own change")):
                (self.home / "src" / "tabularium" / "tools" / name).write_text(f"# {message}\n", encoding="utf-8")
                _git(self.home, "add", f"src/tabularium/tools/{name}")
                _git(self.home, "commit", "-m", message)
            release._enforce_lesson_release_rules(self.home, release.identity(self.home))

            # 2026-12-21: that lesson is released and on probation, so last-known-good still stands behind it. A second
            # lesson approved in that time is one new change over what is running; it was refused for a day, and so
            # was every other release. Two lesson changes that are both new are still refused.
            (self.home / "dashboard").mkdir(exist_ok=True)
            (self.home / "dashboard" / "restart_status.json").write_text(
                json.dumps({"id": "rel-0", "status": "failed", "target": {}, "running": release.identity(self.home)}), encoding="utf-8")
            for key in ("next", "third"):
                (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(f"# {key}\n", encoding="utf-8")
                _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
                _git(self.home, "commit", "-m", f"Harness lesson-{key}: a lesson")
                if key == "next":
                    release._enforce_lesson_release_rules(self.home, release.identity(self.home))
            with self.assertRaisesRegex(RuntimeError, "lesson-next, lesson-third"):
                release._enforce_lesson_release_rules(self.home, release.identity(self.home))

            # R7: release lock in restart_status.json ('draining') refuses merge_task
            (self.home / "dashboard" / "restart_status.json").write_text(
                json.dumps({"id": "rel-1", "status": "draining", "target": multi_target, "tested": multi_target}),
                encoding="utf-8",
            )
            eng_store = TaskStore(self.eng_dir, self.eng_role)
            tid = eng_store.start(1, "Mid-release edit", "", extra={"notify_telegram": False, "lesson_origin": "lesson-mid"}, completion_items=_TEST_ITEMS)["id"]
            allowed = [str(self.home / "src" / "tabularium" / "tools" / "sample_calc.py")]
            wt_info = worktree.ensure_task_worktree(eng_store, tid, allowed_paths=allowed, allow_home_sparse=True, lesson_origin="lesson-mid")
            (Path(wt_info["worktree"]) / "src" / "tabularium" / "tools" / "sample_calc.py").write_text("# mid\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "release.*in flight|draining|locked"):
                worktree.merge_task(eng_store, tid, home_dir=self.home)
            worktree.discard_task(eng_store, tid)

    def test_a_lesson_whose_release_fails_is_taken_back_and_returns_to_the_owners_list(self):
        # 2026-12-21: two approved lessons were merged, their releases were refused, and the commits stayed in the
        # checkout with the lessons reading 'applied'. Nothing ran them and nothing said so.
        from concurrent.futures import Future
        from tabularium.learning import learning
        from tabularium.ops import release, supervisor

        calc = self.home / "src" / "tabularium" / "tools" / "sample_calc.py"
        before = calc.read_text(encoding="utf-8")

        def approved_and_merged(n):
            key = learning.propose(self.coord_dir, 1, f"Divisor multiplied instead of divided ({n})", "message:7", "engineering")
            calc.write_text(before + f"# lesson {n}\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
            _git(self.home, "commit", "-m", f"Harness {key}: divide")
            _git(self.home, "tag", "-f", f"harness/{key}")
            learning._update(self.coord_dir, 1, key, lambda d: d.update(
                status="applied", applied={"code_release": True},
                proposal={"code_spec": True, "release_ready": True, "method_path": str(calc), "layer": "code",
                          "current_text": "return price * factor", "new_text": "# Fix divisor", "at": 1.0}))
            release.queue(self.home, release.identity(self.home), lesson_key=key)
            return key

        def supervisor_step(error):
            job = Future(); job.set_exception(error)
            with mock.patch.object(supervisor, "ROOT", self.home):
                supervisor.release_step([], None, lambda *a, **kw: job)
            return _request(self.home)

        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home), \
             mock.patch("tabularium.channels.owner_telegram.OWNER_CHAT_ID", 1):
            key = approved_and_merged(1)
            record = supervisor_step(RuntimeError("Tests failed in tests; see logs/release-tests.log"))
            self.assertEqual(record["status"], "failed")
            self.assertIn("taken back", record["message"])
            self.assertEqual(calc.read_text(encoding="utf-8"), before)
            self.assertTrue(_git(self.home, "log", "-1", "--format=%an|%s").stdout.startswith(f"{roster.owner()}|Revert {key}"))
            lesson = learning.read(self.coord_dir, 1, key)
            self.assertEqual((lesson["status"], lesson["proposal"]["release_ready"]), ("proposed", False))
            card = next(c for c in learning.proposals(self.coord_dir, 1) if c["key"] == key)
            self.assertEqual(card["badge"], "release failed")
            self.assertIn("Tests failed in tests", card["returned"])

            # A release that ends because the checkout moved on while it was tested says nothing about the lesson:
            # its commit stays, and the next release carries it.
            key = approved_and_merged(2)
            (self.home / "src" / "tabularium" / "tools" / "other.py").write_text("# another author\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/tools/other.py")
            _git(self.home, "commit", "-m", "An author's own change")
            with mock.patch.object(supervisor, "ROOT", self.home):
                supervisor.release_step([], None, lambda *a, **kw: None)
            self.assertEqual(_request(self.home)["status"], "failed")
            self.assertIn("# lesson 2", calc.read_text(encoding="utf-8"))
            self.assertEqual(learning.read(self.coord_dir, 1, key)["status"], "applied")

    # 5.6, 5.7, 5.8, 5.9, R2, R6: Full code lifecycle: gates.json, schema walk (5.10), persisted-format check (R6), Harness release commit authorship, and rollback
    def test_code_gates_schema_walk_release_commit_and_rollback(self):
        from tabularium.learning import code_changes
        from tabularium.ops import release
        from tabularium.records import worktree
        from tabularium.records.background_runtime import TaskStore

        # 5.10 Schema walk passes on the real Tabularium package schemas and fails on a missing `required` key
        real_walk = code_changes.validate_all_schemas()
        self.assertTrue(real_walk["ok"], f"Schema walk failed: {real_walk}")
        bad_schema = {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
            "required": ["a"],
            "additionalProperties": False,
        }
        self.assertFalse(code_changes.check_strict_object_schema(bad_schema)["ok"])

        # R6 Persisted-format gate: destructive / unreversed schema rename in spec is refused; additive optional field passes
        bad_format = code_changes.check_persisted_format_safety(
            spec_markdown="# Spec\n\npersisted formats touched: rename column `status` to `state` in jobs.sqlite3\n",
            diff_text="-SELECT status FROM tasks\n+ALTER TABLE tasks RENAME COLUMN status TO state\n",
        )
        self.assertFalse(bad_format["ok"])
        good_format = code_changes.check_persisted_format_safety(
            spec_markdown="# Spec\n\npersisted formats touched: additive optional JSON key `trace_note` (lkg ignores unknown keys)\n",
            diff_text='+record["trace_note"] = note\n',
        )
        self.assertTrue(good_format["ok"])

        # Full gate -> Harness release -> commit authorship -> rollback
        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            base_id = release.identity(self.home)
            release.snapshot(base_id, self.home)
            release.record_lkg(self.home, base_id)

            key = learning.propose(self.coord_dir, 1, "Divisor multiplied instead of divided", "message:7", "engineering")
            red_test = (
                "import unittest\n"
                "from tabularium.tools.sample_calc import divisor_adjust\n"
                "class T(unittest.TestCase):\n"
                "    def test_divides(self):\n"
                "        self.assertEqual(divisor_adjust(10.0, 2.0), 5.0)\n"
            )
            code_changes.propose_code_spec(
                self.home,
                self.coord_dir,
                1,
                key,
                target_path="src/tabularium/tools/sample_calc.py",
                anchor="return price * factor",
                spec_markdown="# Fix divisor\n\npersisted formats touched: none\n",
                test_code=red_test,
            )

            # Engineer worktree builds the fix + regression test
            eng_store = TaskStore(self.eng_dir, self.eng_role)
            allowed = [
                str(self.home / "src" / "tabularium" / "tools" / "sample_calc.py"),
                str(self.home / "tests" / f"test_{key.replace('-', '_')}.py"),
            ]
            tid = eng_store.start(1, f"Implement {key}", "", extra={"notify_telegram": False, "lesson_origin": key}, completion_items=_TEST_ITEMS)["id"]
            wt_info = worktree.ensure_task_worktree(eng_store, tid, allowed_paths=allowed, allow_home_sparse=True, lesson_origin=key)
            wt_root = Path(wt_info["worktree"])

            # R2 Gate 4 failure test: deliberate SyntaxError / ImportError fails startup smoke
            (wt_root / "src" / "tabularium" / "tools" / "sample_calc.py").write_text("def broken(:\n", encoding="utf-8")
            bad_gates = code_changes.run_code_gates(
                self.home,
                self.coord_dir,
                1,
                key,
                worktree_dir=wt_root,
                smoke_runner=lambda wt: code_changes.default_import_smoke(wt, ("tabularium.tools.sample_calc",)),
            )
            self.assertFalse(bad_gates["all_passed"])
            with self.assertRaisesRegex(ValueError, "has not approved its change spec"):
                code_changes.prepare_release_card(self.coord_dir, 1, key, task_id=tid, engineer_dir=self.eng_dir)
            spec_yes = f"Harness edit {key}: apply it."
            _seed_owner_msg(self.coord_dir, 1, 11, spec_yes)
            learning.settle_go(self.coord_dir, 1, key, "apply it", 11, spec_yes, store=None)
            with self.assertRaisesRegex(ValueError, "gates"):
                code_changes.prepare_release_card(self.coord_dir, 1, key, task_id=tid, engineer_dir=self.eng_dir)

            # Fix properly in worktree and run all 4 gates
            (wt_root / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                encoding="utf-8",
            )
            (wt_root / "tests" / f"test_{key.replace('-', '_')}.py").write_text(red_test, encoding="utf-8")
            unreplayed = code_changes.run_code_gates(
                self.home,
                self.coord_dir,
                1,
                key,
                worktree_dir=wt_root,
                smoke_runner=lambda wt: code_changes.default_import_smoke(wt, ("tabularium.tools.sample_calc",)),
            )
            self.assertFalse(unreplayed["replay"]["ok"], "a replay that was not run counted as clean")
            self.assertFalse(unreplayed["all_passed"])
            gates = code_changes.run_code_gates(
                self.home,
                self.coord_dir,
                1,
                key,
                worktree_dir=wt_root,
                replay_runner=lambda wt: {"ok": True, "note": "scripted"},
                smoke_runner=lambda wt: code_changes.default_import_smoke(wt, ("tabularium.tools.sample_calc",)),
            )
            self.assertTrue(gates["all_passed"], f"Gates failed: {gates}")
            code_changes.prepare_release_card(self.coord_dir, 1, key, task_id=tid, engineer_dir=self.eng_dir)

            cards = learning.proposals(self.coord_dir, 1)
            rel_card = next(c for c in cards if c["key"] == key)
            self.assertEqual(rel_card["verdict_prefix"], "Harness release")

            # 5.7 & 5.8 Owner approves Harness release -> merges, commits with owner as sole author & no co-author trailer, tags harness/<key>
            verdict_txt = f"Harness release {key}: apply it."
            _seed_owner_msg(self.coord_dir, 1, 12, verdict_txt)
            # Another author's staged work is in the index when the lesson is released: it is not in the lesson's commit
            (self.home / "src" / "tabularium" / "tools" / "someone_elses.py").write_text("# staged by another author\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/tools/someone_elses.py")
            # The release is asked for from a process that runs a snapshot (an agent, the dashboard): it has no checkout
            with mock.patch.object(release, "REPO", None), mock.patch.object(release, "certify", side_effect=AssertionError("tested outside the supervisor")):
                rel_out = code_changes.apply_code_release(self.home, self.coord_dir, 1, key, 12, verdict_txt)
            self.assertIn(key, rel_out["commit_message"])
            committed = _git(self.home, "show", "--name-only", "--format=", "HEAD").stdout.split()
            self.assertNotIn("src/tabularium/tools/someone_elses.py", committed)
            self.assertIn("A  src/tabularium/tools/someone_elses.py", _git(self.home, "status", "--porcelain").stdout)
            queued = _request(self.home)
            self.assertEqual((queued["status"], queued["lesson_key"]), ("queued", key))
            self.assertEqual(queued["target"]["commit"], _git(self.home, "rev-parse", "HEAD").stdout.strip())
            self.assertFalse((self.home / "dashboard" / "probation.json").exists(), "probation opened before the release was live")
            _supervisor_takes(self, self.home)
            with self.assertRaisesRegex(RuntimeError, "in flight"):
                release.rollback(self.home, key, chat=1)
            _end_release(self.home)
            _git(self.home, "reset", "-q", "--", "src/tabularium/tools/someone_elses.py")
            (self.home / "src" / "tabularium" / "tools" / "someone_elses.py").unlink()
            log_meta = _git(self.home, "log", "-1", "--format=%an|%B").stdout
            self.assertTrue(log_meta.startswith(f"{roster.owner()}|"))
            self.assertNotIn("co-authored-by", log_meta.lower())
            self.assertIn(f"harness/{key}", _git(self.home, "tag", "--list", f"harness/{key}").stdout)
            self.assertIn("price / factor", (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").read_text(encoding="utf-8"))

            # 5.9 Rollback proposal fires on hurt > helped without rolling back unasked; explicit rollback reverts cleanly
            learning._update(self.coord_dir, 1, key, lambda d: d.update(helped=1, hurt=3))
            props = code_changes.rollback_proposals(self.coord_dir, 1)
            self.assertEqual([p["key"] for p in props], [key])
            # File still has the released code until rollback command runs
            self.assertIn("price / factor", (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").read_text(encoding="utf-8"))

            rb = release.rollback(self.home, key, chat=1)
            self.assertTrue(rb["rolled_back"])
            self.assertEqual((_request(self.home)["status"], _request(self.home)["rollback_of"]), ("queued", key))
            _supervisor_takes(self, self.home)
            self.assertEqual(learning.read(self.coord_dir, 1, key)["status"], "rolled_back")
            self.assertIn("price * factor", (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").read_text(encoding="utf-8"))
            rb_log = _git(self.home, "log", "-1", "--format=%an|%B").stdout
            self.assertTrue(rb_log.startswith(f"{roster.owner()}|"))
            self.assertNotIn("co-authored-by", rb_log.lower())

    # 5.11 & R4 (Owner Improvement #3): Post-release local-fault watchdog auto-rollbacks on crash loops, stale health, or traceback spike, and advances LKG after 24h healthy probation
    def test_post_release_watchdog_local_fault_rollback_and_probation_completion(self):
        from tabularium.ops import release, watchdog

        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            lkg_id = release.identity(self.home)
            release.snapshot(lkg_id, self.home)
            release.record_lkg(self.home, lkg_id)

            (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                encoding="utf-8",
            )
            _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
            _git(self.home, "commit", "-m", "Harness lesson-w1: divide")
            _git(self.home, "tag", "harness/lesson-w1")
            cand_id = release.identity(self.home)
            release.snapshot(cand_id, self.home)

            t0 = 1796800000.0
            notifications: list[str] = []

            # Case (a): Crash loop (>=3 unplanned exits within CRASH_WINDOW) triggers automatic rollback to LKG
            watchdog.start_probation(self.home, lesson_key="lesson-w1", release_target=cand_id, lkg_target=lkg_id, now=t0)
            healthy_view = {
                name: {"running": True, "health_fresh": True, "crashes": []}
                for name in (*roster.agents(), "dashboard")
            }
            crash_view = {
                **healthy_view,
                self.coord_name: {"running": False, "health_fresh": False, "crashes": [t0 + 10, t0 + 20, t0 + 30]},
            }
            # Not a fault: a component seen down or silent on one look, with no crash loop (a restart, a reboot, a
            # long tool call), however long after the release
            down_view = {**healthy_view, self.coord_name: {"running": False, "health_fresh": False, "crashes": [t0 + 5000]}}
            self.assertEqual(watchdog.step(self.home, live_view=down_view, now=t0 + 5001, notify_fn=notifications.append)["action"], "monitoring")
            # Not judged at all while a release is in flight: the release decides what runs
            (self.home / "dashboard" / "restart_status.json").write_text(json.dumps({"status": "testing", "target": cand_id}), encoding="utf-8")
            self.assertEqual(watchdog.step(self.home, live_view=crash_view, now=t0 + 35, notify_fn=notifications.append)["action"], "waiting_for_release")
            (self.home / "dashboard" / "restart_status.json").unlink()
            # A rollback that cannot be made (another author has work staged) is reported once and changes nothing
            (self.home / "src" / "tabularium" / "tools" / "staged.py").write_text("# staged\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/tools/staged.py")
            head_before = _git(self.home, "rev-parse", "HEAD").stdout
            stuck = watchdog.step(self.home, live_view=crash_view, now=t0 + 35, notify_fn=notifications.append)
            self.assertEqual(stuck["action"], "rollback_failed")
            self.assertEqual(_git(self.home, "rev-parse", "HEAD").stdout, head_before)
            self.assertFalse((self.home / "dashboard" / "restart_status.json").exists())
            self.assertEqual(watchdog.step(self.home, live_view=crash_view, now=t0 + 40, notify_fn=notifications.append)["action"], "idle")
            self.assertEqual(len(notifications), 1)
            self.assertIn("tabularium release rollback lesson-w1", notifications[0])
            _git(self.home, "reset", "-q", "--", "src/tabularium/tools/staged.py")
            (self.home / "src" / "tabularium" / "tools" / "staged.py").unlink()

            watchdog.start_probation(self.home, lesson_key="lesson-w1", release_target=cand_id, lkg_target=lkg_id, now=t0)
            res_a = watchdog.step(self.home, live_view=crash_view, now=t0 + 35, notify_fn=notifications.append)
            self.assertEqual(res_a["action"], "rolled_back")
            self.assertEqual(res_a["reason_kind"], "crash_loop")
            rb_record = json.loads((self.home / "logs" / "watchdog_rollback.json").read_text(encoding="utf-8"))
            self.assertEqual(rb_record["lkg"]["commit"], lkg_id["commit"])
            # The rollback is the lesson's commit reverted and an ordinary release asked for: nothing is drained here
            self.assertIn("price * factor", (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").read_text(encoding="utf-8"))
            restart_req = _request(self.home)
            self.assertEqual((restart_req["status"], restart_req["rollback_of"]), ("queued", "lesson-w1"))
            self.assertEqual(restart_req["target"]["commit"], _git(self.home, "rev-parse", "HEAD").stdout.strip())
            self.assertEqual(list(self.home.glob("*/task_state/drain")), [])
            _supervisor_takes(self, self.home)
            _end_release(self.home)
            self.assertTrue(any("lesson-w1" in n for n in notifications[1:]))

            # Re-apply candidate commit to test Case (b): Traceback / local error spike triggers rollback
            (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                encoding="utf-8",
            )
            _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
            _git(self.home, "commit", "-m", "Harness lesson-w2: divide v2")
            _git(self.home, "tag", "harness/lesson-w2")
            cand2 = release.identity(self.home)
            watchdog.start_probation(self.home, lesson_key="lesson-w2", release_target=cand2, lkg_target=lkg_id, now=t0 + 100)
            launch_log = self.home / "logs" / f"{self.coord_name}-launch.log"
            launch_log.write_text("Traceback (most recent call last):\nRuntimeError: boom\n" * 5, encoding="utf-8")
            res_b = watchdog.step(self.home, live_view=healthy_view, now=t0 + 200, notify_fn=notifications.append)
            self.assertEqual(res_b["action"], "rolled_back")
            self.assertEqual(res_b["reason_kind"], "tracebacks")
            launch_log.unlink(missing_ok=True)
            _end_release(self.home)

            # Case (c): Healthy release for full 24h probation advances harness/lkg & lkg.json!
            (self.home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                encoding="utf-8",
            )
            _git(self.home, "add", "src/tabularium/tools/sample_calc.py")
            _git(self.home, "commit", "-m", "Harness lesson-w3: healthy divide")
            _git(self.home, "tag", "harness/lesson-w3")
            cand3 = release.identity(self.home)
            # The probation follows the release that completed on cand3. A commit made after it and never released is
            # not what is running, and is not what gets promoted (2026-12-21: last-known-good became an untested commit).
            (self.home / "dashboard" / "restart_status.json").write_text(
                json.dumps({"id": "rel-w3", "status": "complete", "target": cand3, "tested": cand3}), encoding="utf-8")
            (self.home / "src" / "tabularium" / "tools" / "later.py").write_text("# committed after the release, never released\n", encoding="utf-8")
            _git(self.home, "add", "src/tabularium/tools/later.py")
            _git(self.home, "commit", "-m", "An author's later change")
            watchdog.start_probation(self.home, lesson_key="lesson-w3", release_target=cand3, lkg_target=lkg_id, now=t0 + 300)
            mid = watchdog.step(self.home, live_view=healthy_view, now=t0 + 300 + 3600, notify_fn=notifications.append)
            self.assertEqual(mid["action"], "monitoring")
            done = watchdog.step(
                self.home,
                live_view=healthy_view,
                now=t0 + 300 + watchdog.PROBATION_SECONDS + 10,
                notify_fn=notifications.append,
            )
            self.assertEqual(done["action"], "promoted_lkg")
            new_lkg = json.loads((self.home / "dashboard" / "lkg.json").read_text(encoding="utf-8"))
            self.assertEqual(new_lkg["commit"], cand3["commit"])

    def test_end_to_end_agent_tool_propose_worktree_build_and_poll_promotion(self):
        from agent_harness import make_agent
        from tabularium.core.outcome import Refused
        from tabularium.core.reply_envelope import Reply
        from tabularium.learning import code_changes
        from tabularium.ops import release
        from tabularium.records import lifecycle, worktree
        from tabularium.records.background_runtime import TaskStore

        priv_name = roster.role_of("private").name
        coord = make_agent(self.coord_name, self.coord_dir)
        eng = make_agent(self.eng_role.name, self.eng_dir)
        priv = make_agent(priv_name, self.home / priv_name)

        target_file = self.home / "src" / "tabularium" / "tools" / "sample_calc.py"
        prot_file = self.home / "src" / "tabularium" / "ops" / "watchdog.py"

        # 1. Boundary: learning role can READ src/tabularium/, NEVER write directly, and private role cannot even read it
        read_out = coord.execute_tool("read_file", {"path": str(target_file)}, 1)
        self.assertIn("return price * factor", read_out)
        self.assertIsInstance(coord.execute_tool("write_file", {"path": str(target_file), "content": "x"}, 1), Refused)
        self.assertIsInstance(coord.execute_tool("read_file", {"path": str(self.home / "POLICY.md")}, 1), Refused)
        self.assertIsInstance(priv.execute_tool("read_file", {"path": str(target_file)}, 1), Refused)

        with mock.patch.object(release, "REPO", self.home), mock.patch.object(release, "ROOT", self.home):
            base_id = release.identity(self.home)
            release.snapshot(base_id, self.home)
            release.record_lkg(self.home, base_id)

            # 2. Protected path via `remember` tool writes protected_report.md without creating a self-edit proposal
            prot_msg = coord.execute_tool(
                "remember",
                {
                    "kind": "lesson",
                    "content": "Watchdog threshold tuning",
                    "source": "message:7",
                    "cause": "Threshold constant in watchdog",
                    "method_path": "src/tabularium/ops/watchdog.py",
                },
                1,
            )
            self.assertIn("layers.PROTECTED", str(prot_msg))
            self.assertEqual(learning.proposals(self.coord_dir, 1), [])

            # 2b. SKILL.md band-aids for runtime/channel mechanics or incident dates are refused in code
            misrouted = coord.execute_tool(
                "remember",
                {
                    "kind": "lesson",
                    "content": "Long Telegram message wall",
                    "source": "message:7",
                    "cause": "Telegram formatting had no progressive chunking rule",
                    "method_path": "SKILL.md",
                    "silent_at": "SKILL.md ## Lessons",
                    "old": "",
                    "new": "In Telegram, when an answer exceeds 1500 characters, split into short chunks.",
                },
                1,
            )
            self.assertIn("`SKILL.md` ledger band-aid rejected", str(misrouted))
            self.assertIn("src/tabularium/agents/", str(misrouted))

            date_leaked = coord.execute_tool(
                "remember",
                {
                    "kind": "lesson",
                    "content": "Tone slip",
                    "source": "message:7",
                    "cause": "Verbose greeting",
                    "method_path": "SKILL.md",
                    "silent_at": "SKILL.md ## Lessons",
                    "old": "",
                    "new": "Keep greetings brief as chosen on 2026-12-16.",
                },
                1,
            )
            self.assertIn("incident date (2026-12-16)", str(date_leaked))

            # 3. Coordinator proposes runtime code lesson via `remember(kind='lesson', ...)` tool
            red_test = (
                "import unittest\n"
                "from tabularium.tools.sample_calc import divisor_adjust\n"
                "class T(unittest.TestCase):\n"
                "    def test_divides_e2e(self):\n"
                "        self.assertEqual(divisor_adjust(10.0, 2.0), 5.0)\n"
            )
            prop_msg = coord.execute_tool(
                "remember",
                {
                    "kind": "lesson",
                    "content": "Divisor multiplied instead of divided",
                    "source": "message:7",
                    "cause": "sample_calc multiplied price by factor instead of dividing",
                    "method_path": "src/tabularium/tools/sample_calc.py",
                    "anchor": "return price * factor",
                    "spec_markdown": "# Fix divisor_adjust\n\npersisted formats touched: none\n",
                    "test_code": red_test,
                },
                1,
            )
            self.assertIn("Harness code lesson registered", str(prop_msg))
            cards = learning.proposals(self.coord_dir, 1)
            self.assertEqual(len(cards), 1)
            key = cards[0]["key"]
            self.assertEqual(cards[0]["verdict_prefix"], "Harness edit")
            self.assertTrue(cards[0]["code_spec"])
            self.assertEqual(cards[0]["badge"], "red check passed")

            # 4. Owner approves `Harness edit` with live TaskStore -> automatically starts engineer worktree build & hides in-flight card
            spec_yes = f"Harness edit {key}: apply it."
            _seed_owner_msg(self.coord_dir, 1, 21, spec_yes)
            verdict_out = learning.settle_go(self.coord_dir, 1, key, "apply it", 21, spec_yes, store=coord._background)
            self.assertIn("worktree task #", verdict_out)
            self.assertEqual(learning.proposals(self.coord_dir, 1), [])  # hidden while building in worktree

            rec = learning.read(self.coord_dir, 1, key)
            eng_tid = rec["proposal"]["engineer_task_id"]
            eng_store = TaskStore(self.eng_dir, self.eng_role)
            wt_info = worktree.load_info(eng_store, eng_tid)
            self.assertIsNotNone(wt_info)

            # 5. Engineer edits via `execute_tool('write_file', ...)` inside `activate_env(wt_info)`: allowed_paths succeed, protected refused!
            eng.BACKGROUND_TASK_ID = str(eng_tid)
            try:
                with worktree.activate_env(wt_info):
                    # Protected path refused at boundary even inside worktree
                    self.assertIsInstance(
                        eng.execute_tool("write_file", {"path": str(prot_file), "content": "# bad\n"}, 1),
                        Refused,
                    )
                    w1 = eng.execute_tool(
                        "write_file",
                        {
                            "path": str(target_file),
                            "content": "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                        },
                        1,
                    )
                    self.assertNotIsInstance(w1, Refused, w1)
                    test_dest = self.home / "tests" / f"test_{key.replace('-', '_')}.py"
                    w2 = eng.execute_tool("write_file", {"path": str(test_dest), "content": red_test}, 1)
                    self.assertNotIsInstance(w2, Refused, w2)
            finally:
                eng.BACKGROUND_TASK_ID = ""

            # Live file untouched before Harness release!
            self.assertIn("price * factor", target_file.read_text(encoding="utf-8"))

            # 6. Mark engineer task finished -> `poll_builds` runs 4 gates and promotes card to `Harness release`!
            with eng_store.db() as db:
                lifecycle.move(db, eng_tid, "claim", "starting")
                lifecycle.move(db, eng_tid, "run", "running")
            eng_store.finish(eng_tid, Reply("Implemented fix and regression test.", task_outcome="completed"))

            with mock.patch.object(
                code_changes,
                "default_replay_gate",
                return_value={"ok": True, "episodes_checked": 2, "note": "verified"},
            ), mock.patch.object(
                code_changes,
                "default_import_smoke",
                side_effect=lambda wt, mods=("tabularium.tools.sample_calc",): {"ok": True, "output": "SMOKE_OK"},
            ):
                settled = code_changes.poll_builds(self.home, self.coord_dir)
            self.assertEqual(len(settled), 1)
            self.assertEqual(settled[0]["status"], "ready", settled)

            # Stale skill-trial payload from an earlier trial worker must never render on a code_spec card
            learning._update(
                self.coord_dir,
                1,
                key,
                lambda d: d.update(
                    trial={
                        "version": 2,
                        "folder": str(self.coord_dir / "task_state" / "trials" / key / "run1"),
                        "notified": True,
                        "repetitions": 1,
                        "cases": [{"id": "c1", "request": "q", "requirements": [{"id": "R1", "description": "short"}]}],
                        "outcomes": [
                            {"case": "c1", "attempt": 1, "arm": "baseline", "grade": {"items": [{"id": "R1", "status": "failed"}]}},
                            {"case": "c1", "attempt": 1, "arm": "variant", "grade": {"items": [{"id": "R1", "status": "passed"}]}},
                        ],
                    }
                ),
            )
            cards_after = learning.proposals(self.coord_dir, 1)
            self.assertEqual(len(cards_after), 1)
            self.assertEqual(cards_after[0]["verdict_prefix"], "Harness release")
            self.assertTrue(cards_after[0]["release_ready"])
            self.assertEqual(cards_after[0]["badge"], "4/4 gates passed")
            self.assertIsNone(cards_after[0]["trial"], "stale skill trial must not appear on a code_spec card")

            # Untracked suite cache created in both home and worktree (e.g. roomkit assets) must not block dashboard Apply
            wt_dir = Path(wt_info["worktree"])
            for base in (self.home, wt_dir):
                cache_f = base / "tools" / "roomkit" / "assets" / "cached_model.json"
                cache_f.parent.mkdir(parents=True, exist_ok=True)
                cache_f.write_text('{"cached": true}\n', encoding="utf-8")

            # Also prove run_code_gates cleans up untracked scratch created during gate test execution
            scratch_test = self.home / "tests" / "test_gate_scratch.py"
            scratch_wt = wt_dir / "tests" / "test_gate_scratch.py"
            scratch_code = (
                "import unittest\nfrom pathlib import Path\n"
                "class T(unittest.TestCase):\n"
                "    def test_writes_untracked_cache(self):\n"
                "        p = Path(__file__).resolve().parents[1] / 'tools' / 'gate_cache' / 'tmp.bin'\n"
                "        p.parent.mkdir(parents=True, exist_ok=True)\n"
                "        p.write_bytes(b'cache')\n"
            )
            scratch_wt.write_text(scratch_code, encoding="utf-8")
            try:
                code_changes.run_code_gates(
                    self.home,
                    self.coord_dir,
                    1,
                    key,
                    worktree_dir=wt_dir,
                    replay_runner=lambda wt: {"ok": True, "note": "ok"},
                    smoke_runner=lambda wt: {"ok": True, "output": "SMOKE_OK"},
                )
            finally:
                scratch_wt.unlink(missing_ok=True)
                scratch_test.unlink(missing_ok=True)
            self.assertFalse((wt_dir / "tools" / "gate_cache" / "tmp.bin").exists(), "gate run left untracked cache behind")

            # Dashboard /api/skill_edit with empty prefix='' (cached client) settles Harness release cleanly
            from tabularium.dashboard import server as dash_server

            with mock.patch.object(dash_server, "OWNER_CHAT_ID", 1), mock.patch.object(release, "REPO", None):
                msg = dash_server.settle_skill_edit(self.coord_dir, coord._background, key, "apply it", note="", prefix="")
            self.assertIn(f"Harness release {key} merged", msg)
            self.assertEqual(learning.read(self.coord_dir, 1, key)["status"], "applied")
            committed_files = _git(self.home, "show", "--name-only", "--format=", "HEAD").stdout.split()
            self.assertNotIn("tools/roomkit/assets/cached_model.json", committed_files)


if __name__ == "__main__":
    unittest.main()
