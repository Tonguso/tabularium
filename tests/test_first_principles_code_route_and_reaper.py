"""First-principles regression suite for:
1. Three-provider schema validation (Anthropic, OpenAI, and Gemini function declarations).
2. Single-approval verified code-lesson pipeline (build & pass all 4 gates before reaching the owner; real lifecycle.AT_REST tracking).
3. Unified caller vs. owner task ownership across completions and crashes, atomic WORKING+attempt reaper CAS, and shared live-PID wait state.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import agent_harness  # noqa: F401
from agent_harness import make_agent, put
from tabularium.core import roster
from tabularium.core.reply_envelope import Reply
from tabularium.learning import code_changes, learning
from tabularium.models import gemini_api
from tabularium.ops import release
from tabularium.records import lifecycle, worktree
from tabularium.records.background_runtime import DELEGATE_MAX_WAIT_SECONDS, TaskStore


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


def _init_repo(home: Path) -> Path:
    (home / "src" / "tabularium" / "tools").mkdir(parents=True, exist_ok=True)
    (home / "src" / "tabularium" / "ops").mkdir(parents=True, exist_ok=True)
    (home / "tests").mkdir(parents=True, exist_ok=True)
    (home / "docs").mkdir(parents=True, exist_ok=True)
    (home / "dashboard").mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)

    (home / "src" / "tabularium" / "__init__.py").write_text("", encoding="utf-8")
    (home / "src" / "tabularium" / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
        "def divisor_adjust(price: float, factor: float) -> float:\n    return price * factor\n",
        encoding="utf-8",
    )
    (home / "src" / "tabularium" / "ops" / "watchdog.py").write_text("# protected\n", encoding="utf-8")
    (home / "src" / "tabularium" / "ops" / "supervisor.py").write_text("# protected\n", encoding="utf-8")
    (home / "tests" / "test_base.py").write_text(
        "import unittest\nclass BaseTest(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(2, 2)\n",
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
    _git(home, "commit", "-m", "Baseline")
    return home


def _seed_msg(root: Path, chat_id: int, msg_id: int, text: str) -> None:
    from tabularium.memory.conversation_recall import ConversationRecall

    recall = ConversationRecall(root)
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-{msg_id}", str(chat_id), "user", "2026-12-25", "exact", text, "telegram", 1798200000.0),
        )
    del recall


WORK = [{"item": "Deliver requested work", "check": "Artifact verified", "critical": True}]


class FirstPrinciplesCodeRouteAndReaperTests(unittest.TestCase):
    def test_1_three_provider_schema_walk_rejects_empty_gemini_enums_and_passes_live_tools(self):
        walk = code_changes.validate_all_schemas()
        self.assertTrue(walk["ok"], f"Three-provider schema validation failed: {walk['errors']}")

        bad_decls = gemini_api.declarations(
            [
                {
                    "name": "bad_search",
                    "description": "Invalid empty enum value",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "speaker": {"type": "string", "enum": ["", "user", "assistant"]},
                            "tags": {"type": "array"},
                        },
                    },
                }
            ]
        )
        errs = gemini_api.validate_declarations(bad_decls, "synthetic")
        self.assertTrue(any("enum" in e and "speaker" in e for e in errs), errs)
        self.assertTrue(any("items" in e and "tags" in e for e in errs), errs)

        # Effort-suffixed Gemini model IDs (`gemini-4-carbon-medium`) resolve to the real v1beta model + thinkingLevel
        self.assertEqual(gemini_api.resolve_model("gemini-4-carbon-medium"), ("gemini-4-carbon", "MEDIUM"))
        self.assertEqual(gemini_api.resolve_model("gemini-4-carbon"), ("gemini-4-carbon", None))
        captured: list[tuple[str, dict]] = []

        def fake_post(url, json=None, timeout=None, headers=None):
            captured.append((url, json))
            return mock.Mock(status_code=200, json=lambda: {"candidates": []})

        fake_agent = mock.Mock(GEMINI_API_KEY="test-key")
        gemini_api.generate(fake_agent, "gemini-4-carbon-medium", {"contents": []}, 10, post=fake_post)
        self.assertIn("/models/gemini-4-carbon:generateContent", captured[0][0])
        self.assertEqual(captured[0][1]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "MEDIUM"})

    def test_2_code_lesson_verifies_before_showing_owner_and_catches_stopped_builds(self):
        with tempfile.TemporaryDirectory() as td:
            home = _init_repo(Path(td))
            coord_role = roster.role_of("coordinator")
            eng_role = roster.role_of("engineer")
            coord_dir = home / coord_role.name
            eng_dir = home / eng_role.name
            _seed_msg(coord_dir, 1, 7, "Divisor multiplied instead of divided")

            with mock.patch.object(release, "REPO", home), mock.patch.object(release, "ROOT", home):
                base_id = release.identity(home)
                release.snapshot(base_id, home)
                release.record_lkg(home, base_id)

                red_test = (
                    "import unittest\n"
                    "from tabularium.tools.sample_calc import divisor_adjust\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_divides(self):\n"
                    "        self.assertEqual(divisor_adjust(10.0, 2.0), 5.0)\n"
                )

                # A: Proposing a code lesson immediately starts isolated worktree build & hides unbuilt draft from owner
                key1 = learning.propose(coord_dir, 1, "Divisor bug", "message:7", "engineering")
                res = code_changes.propose_code_spec(
                    home,
                    coord_dir,
                    1,
                    key1,
                    target_path="src/tabularium/tools/sample_calc.py",
                    anchor="return price * factor",
                    spec_markdown="# Fix divisor\n\npersisted formats touched: none\n",
                    test_code=red_test,
                )
                self.assertIn("engineer_task_id", res)
                self.assertEqual(learning.proposals(coord_dir, 1), [], "Unbuilt draft must never sit on owner's queue")

                eng_store = TaskStore(eng_dir, eng_role)
                tid1 = int(res["engineer_task_id"])
                wt_info1 = worktree.load_info(eng_store, tid1)
                wt_dir1 = Path(wt_info1["worktree"])
                (wt_dir1 / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                    "def divisor_adjust(price: float, factor: float) -> float:\n    return price / factor\n",
                    encoding="utf-8",
                )
                (wt_dir1 / "tests" / f"test_{key1.replace('-', '_')}.py").write_text(red_test, encoding="utf-8")
                with eng_store.db() as db:
                    lifecycle.move(db, tid1, "claim", "starting")
                    lifecycle.move(db, tid1, "run", "running")
                eng_store.finish(tid1, Reply("Implemented and tested.", task_outcome="completed"))

                with mock.patch.object(
                    code_changes, "default_replay_gate", return_value={"ok": True, "episodes_checked": 1, "note": "ok"}
                ), mock.patch.object(
                    code_changes, "default_import_smoke", return_value={"ok": True, "output": "SMOKE_OK"}
                ):
                    settled = code_changes.poll_builds(home, coord_dir)
                self.assertEqual(settled[0]["status"], "ready", settled)

                # Now—and ONLY now—the owner sees ONE verified Harness release card (with diff) and applies in 1 click
                cards = learning.proposals(coord_dir, 1)
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]["verdict_prefix"], "Harness release")
                self.assertTrue(cards[0]["release_ready"])
                self.assertIn("price / factor", cards[0]["shown"])

                yes_txt = f"Harness release {key1}: apply it."
                _seed_msg(coord_dir, 1, 15, yes_txt)
                with mock.patch.object(release, "REPO", None):
                    out = learning.settle_go(coord_dir, 1, key1, "apply it", 15, yes_txt, store=None)
                self.assertIn("merged", out)
                self.assertEqual(learning.read(coord_dir, 1, key1)["status"], "applied")

                # B: Stopped engineer builds ('interrupted' or 'needs_answer') never freeze in 'building' limbo
                # and never dump unverified broken cards onto the owner's list
                for idx, stop_state in enumerate(("interrupted", "needs_answer"), start=2):
                    # Reset sample_calc back to buggy LKG state for red check
                    (home / "src" / "tabularium" / "tools" / "sample_calc.py").write_text(
                        "def divisor_adjust(price: float, factor: float) -> float:\n    return price * factor\n",
                        encoding="utf-8",
                    )
                    _git(home, "add", "src/tabularium/tools/sample_calc.py")
                    _git(home, "commit", "-m", f"Reset {idx}")
                    snap_id = release.identity(home)
                    release.snapshot(snap_id, home)
                    release.record_lkg(home, snap_id)

                    k = learning.propose(coord_dir, 1, f"Stopped build {idx}", "message:7", "engineering")
                    r = code_changes.propose_code_spec(
                        home,
                        coord_dir,
                        1,
                        k,
                        target_path="src/tabularium/tools/sample_calc.py",
                        anchor="return price * factor",
                        spec_markdown="# Fix divisor\n\npersisted formats touched: none\n",
                        test_code=red_test,
                    )
                    btid = int(r["engineer_task_id"])
                    if stop_state == "interrupted":
                        put(eng_store, btid, "interrupted", "Worker error: SyntheticProviderFailure")
                    else:
                        put(eng_store, btid, "running")
                        eng_store.ask(1, btid, "Need extra_allowed_paths for helper module")
                    out_poll = code_changes.poll_builds(home, coord_dir)
                    self.assertTrue(any(x["key"] == k and x["status"] == "build_failed" for x in out_poll), out_poll)
                    rec_after = learning.read(coord_dir, 1, k)
                    self.assertEqual(rec_after["proposal"]["build_status"], "build_failed")
                    self.assertIn(stop_state, rec_after["code_build_failed"]["reason"])
                    # Dirty worktree discarded automatically and owner's dashboard stays clean
                    discarded_info = worktree.load_info(eng_store, btid)
                    self.assertEqual(discarded_info["status"], "discarded")
                    self.assertFalse(Path(discarded_info["worktree"]).exists())
                    self.assertEqual([c for c in learning.proposals(coord_dir, 1) if c["key"] == k], [])

    def test_3_for_caller_unifies_crash_and_completion_delivery_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng_role = roster.role_of("engineer")
            store = TaskStore(Path(tmp), eng_role)

            owner_tid = store.start(1, "Direct owner task", completion_items=WORK)["id"]
            harness_tid = store.start(
                1,
                "[Harness code build lesson-abc] Internal worktree build",
                "",
                extra={"notify_telegram": False, "meta": True},
                completion_items=WORK,
            )["id"]
            delegated_tid = store.start(1, "Delegated specialist work", completion_items=WORK)["id"]
            with store.db() as db:
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {eng_role.request_table}"
                    "(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)"
                )
                db.execute(f"INSERT INTO {eng_role.request_table} VALUES('req-1','d',?,0,0)", (delegated_tid,))

            for tid in (owner_tid, harness_tid, delegated_tid):
                put(store, tid, "interrupted", "Worker error: Boom")
                ctx_p = store.directory(tid) / "context.json"
                ctx = json.loads(ctx_p.read_text(encoding="utf-8"))
                ctx["retries"] = 2
                ctx_p.write_text(json.dumps(ctx), encoding="utf-8")
                with store.db() as db:
                    db.execute("UPDATE tasks SET updated=0 WHERE id=?", (tid,))

            store.retry_interrupted()
            sent: list[tuple[int, str]] = []
            store.report_worker_failures(lambda chat, msg: sent.append((chat, str(msg))) or True)

            # Only the owner-started task texts Telegram; internal & delegated failures stay on caller/dashboard ledger
            self.assertEqual(len(sent), 1, sent)
            self.assertIn(f"background task {owner_tid}", sent[0][1])
            with store.db() as db:
                rows = {
                    r[0]: r[1]
                    for r in db.execute("SELECT task, notified FROM worker_failures").fetchall()
                }
            self.assertEqual(rows, {owner_tid: 1, harness_tid: 1, delegated_tid: 1})

    def test_4_reaper_never_clobbers_parked_or_asking_tasks_and_stall_respects_live_pid_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            coord_role = roster.role_of("coordinator")
            eng_role = roster.role_of("engineer")
            coord_dir = Path(tmp) / coord_role.name
            eng_dir = Path(tmp) / eng_role.name
            coord_dir.mkdir(parents=True)
            eng_dir.mkdir(parents=True)

            coord_store = TaskStore(coord_dir, coord_role)
            eng_store = TaskStore(eng_dir, eng_role)

            # Part A: Reaper atomic CAS — a task that transitioned running -> waiting_on_delegate or needs_answer
            # after a monitor snapshot is NEVER overwritten with 'interrupted'
            parked_tid = coord_store.start(1, "Receive delegate work", completion_items=WORK)["id"]
            with coord_store.db() as db:
                lifecycle.move(db, parked_tid, "claim", "starting", attempt="att-1")
                lifecycle.move(db, parked_tid, "run", "running")
                # Worker cleanly parks and exits right before reaper acts on its stale 'running' snapshot
                lifecycle.move(db, parked_tid, "park", lifecycle.WAITING, "Waiting on delegate")

            # Direct monitor-style stop pinned to WORKING states must refuse to overwrite WAITING
            moved = coord_store.move(
                parked_tid,
                "stop",
                "interrupted",
                "Worker exited; inspect saved evidence before resume.",
                quiet=True,
                status_in=lifecycle.WORKING,
                attempt_is="att-1",
            )
            self.assertFalse(moved)
            self.assertEqual(coord_store.get(parked_tid)["status"], lifecycle.WAITING)
            coord_store.reap_orphans()
            self.assertEqual(coord_store.get(parked_tid)["status"], lifecycle.WAITING)
            with coord_store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM worker_failures").fetchone()[0], 0)

            # Conversely, a genuinely orphaned 'running' task with matching attempt IS reaped to 'interrupted'
            dead_tid = coord_store.start(1, "Crashed worker", completion_items=WORK)["id"]
            with coord_store.db() as db:
                lifecycle.move(db, dead_tid, "claim", "starting", attempt="att-dead")
                lifecycle.move(db, dead_tid, "run", "running")
                db.execute("UPDATE tasks SET updated=0 WHERE id=?", (dead_tid,))
            coord_store.reap_orphans()
            self.assertEqual(coord_store.get(dead_tid)["status"], "interrupted")

            # Part B: Shared live-PID wait truth — delegate parked on a live local PID (e.g. open app) does NOT
            # trigger false 45-minute stall wakeups on the coordinator receiver task
            eng_tid = eng_store.start(1, "Replace open launcher exe", completion_items=WORK)["id"]
            with eng_store.db() as db:
                lifecycle.move(db, eng_tid, "claim", "starting")
                lifecycle.move(db, eng_tid, "run", "running")
                lifecycle.move(db, eng_tid, "park", lifecycle.WAITING, "Waiting on local process")
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {eng_role.request_table}"
                    "(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)"
                )
                old_ts = time.time() - (DELEGATE_MAX_WAIT_SECONDS + 600)
                db.execute(f"INSERT INTO {eng_role.request_table} VALUES('req-tiro','d',?,0,?)", (eng_tid, old_ts))
                db.execute("UPDATE tasks SET updated=? WHERE id=?", (old_ts, eng_tid))

            cp_file = eng_store.directory(eng_tid) / "checkpoint.json"
            cp_file.write_text(json.dumps({"wait_for_pids": [os.getpid()], "blocker": "App open"}), encoding="utf-8")
            os.utime(cp_file, (old_ts, old_ts))

            self.assertEqual(eng_store.waiting_on_live_pids(eng_tid), [os.getpid()])

            coord_store.add_delegation(parked_tid, eng_role.handle, "req-tiro", "Launcher swap", "owner_decision")
            with coord_store.db() as db:
                db.execute("UPDATE delegations SET created=?, updated=? WHERE task=?", (old_ts, old_ts, parked_tid))
            coord_store.status_checker = lambda agent, req_id: "running"

            coord_store.poll_waiting()
            self.assertEqual(
                coord_store.get(parked_tid)["status"],
                lifecycle.WAITING,
                "Coordinator falsely woke on stall while delegate was waiting on a live local PID",
            )


if __name__ == "__main__":
    unittest.main()
