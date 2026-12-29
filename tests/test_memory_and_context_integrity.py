"""First-principles regression suite for long-term memory completeness, full-workday chat windows,
worker recent-chat seeding, ConversationRecall isolation from background workers, trial/zombie
task filtering in live_context/status, and quiet-window deferral for autonomous lesson releases.
"""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import agent_harness  # noqa: F401
from agent_harness import make_agent, put
from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json
from tabularium.memory import memory_context
from tabularium.ops import release, supervisor


WORK = [{"item": "Deliver output", "check": "Verified", "critical": True}]


def _seed_msg(root: Path, chat_id: int, msg_id: int, text: str, said_at: str = "2026-12-28T10:00:00+00:00") -> int:
    from tabularium.memory.conversation_recall import ConversationRecall

    ConversationRecall(root)
    src = str((root / f"conversation_{chat_id}.json").resolve())
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-u-{msg_id}", str(chat_id), "user", said_at, "exact", text, src, 1798500000.0 + msg_id),
        )
    return msg_id


class MemoryAndContextIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.coord_name = roster.role_of("coordinator").name
        self.lib_name = roster.role_of("librarian").name
        self.coord_dir = self.workspace / self.coord_name
        self.lib_dir = self.workspace / self.lib_name
        self.coord_dir.mkdir(parents=True, exist_ok=True)
        self.lib_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    def test_1_own_preferences_and_decisions_never_stripped_and_carry_verbatim_quotes(self):
        coord = make_agent(self.coord_name, self.coord_dir)
        lib = make_agent(self.lib_name, self.lib_dir)
        coord.MEMORY_FILE.write_text("# Core\n- Base identity\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")

        samples = [
            ("user_preference", "Do not address the owner bare by first name; address him as 'sir'.", "address him as 'sir'"),
            ("user_preference", "Chinese-language films keep Chinese titles and Chinese posters.", "Chinese titles and Chinese posters"),
            ("user_preference", "Deck charts use one chart per PNG and keep red/green for positive/negative bars.", "keep red/green for positive/negative"),
            ("user_decision", "Theme slides p.6-p.10 must not be modified without explicit permission.", "p.6-p.10 must not be modified"),
        ]
        seq = 100
        for i in range(44):
            kind, base_content, quote = samples[i % len(samples)]
            full_msg = f"{base_content} (rule #{i + 1}, {quote})"
            seq += 1
            _seed_msg(self.coord_dir, 1, seq, full_msg)
            res = coord.tool_remember(kind=kind, content=f"{base_content} (rule #{i + 1})", source=f"message:{seq}", quote=quote, chat_id=1)
            self.assertIn("Recorded fact ", res)

        ctx = memory_context.current_context(self.coord_dir, include_working=False)
        self.assertNotIn("task-specific preferences indexed", ctx)
        self.assertNotIn("task-specific decisions indexed", ctx)
        for i in range(44):
            self.assertIn(f"(rule #{i + 1})", ctx)
        # Verbatim quotes accompany paraphrased content so agent paraphrases cannot override owner words
        self.assertIn('"address him as \'sir\'"', ctx)
        self.assertIn('"keep red/green for positive/negative"', ctx)

        # window[0] stays 100% byte-identical across unrelated turns, and coordinator does not duplicate its own facts on window[-1]
        base = coord.load_memory_context()
        t1 = coord._attach_current_context(list(base) + [{"role": "user", "content": "Process new Chinese movies"}], 1)
        t2 = coord._attach_current_context(list(base) + [{"role": "user", "content": "Update deck chart bars"}], 1)
        self.assertEqual(t1[0]["content"], t2[0]["content"])
        self.assertNotIn("Shared preferences, decisions & work facts", json.dumps(t1[-1], ensure_ascii=False))

        # Another learning agent (librarian) still receives matching cross-agent preferences on window[-1]
        lib_turn = lib._attach_current_context(
            lib.load_memory_context() + [{"role": "user", "content": "Check Chinese titles and Chinese posters"}],
            1,
        )
        self.assertIn("Chinese titles and Chinese posters", json.dumps(lib_turn[-1], ensure_ascii=False))

    def test_2_default_window_retains_workday_exchanges_and_seeds_workers_with_recent_chat(self):
        coord = make_agent(self.coord_name, self.coord_dir)
        msgs = coord.load_memory_context()
        msgs.extend([
            {"role": "user", "content": "[2026-12-29 Tuesday 15:53] 你今天要的数据我放在 D:\\deck_downloads.xlsx 了"},
            {"role": "assistant", "content": "收到，sir。"},
        ])
        for i in range(35):
            msgs.extend([
                {"role": "user", "content": f"[2026-12-29 Tuesday 19:{i:02d}] Follow-up instruction #{i}"},
                {"role": "assistant", "content": f"Ack #{i}."},
            ])
        trimmed = coord.trim_history(msgs, 1, attach=False)
        flat = json.dumps(trimmed, ensure_ascii=False)
        self.assertIn("D:\\\\deck_downloads.xlsx", flat)

        # Record recent owner messages in the agent's owner inbox.sqlite3 and confirm owner-facing background workers receive them in episode_seed
        now = time.time()
        owner_inbox = self.coord_dir / "task_state" / "inbox.sqlite3"
        with coord._inbox.db(owner_inbox) as db:
            db.execute(
                "INSERT INTO jobs(chat, message, handler, payload, status, created) VALUES (?,?,?,?,?,?)",
                (1, 501, "handle_message", json.dumps({"text": "数据我放在 D:\\deck_downloads.xlsx 的 ai_px 表了", "date": int(now - 600)}, ensure_ascii=False), "done", now - 600),
            )
            db.execute(
                "INSERT INTO jobs(chat, message, handler, payload, status, created) VALUES (?,?,?,?,?,?)",
                (1, 502, "handle_message", json.dumps({"text": "重做第19页图表", "date": int(now - 30)}, ensure_ascii=False), "running", now - 30),
            )
        tid = coord._background.start(1, "Redo slide 19 chart", "Use local downloaded workbook.", completion_items=WORK)["id"]
        seeded = coord._background.episode_seed(tid, 1, coord.load_memory_context())
        self.assertIn("deck_downloads.xlsx", json.dumps(seeded[-1], ensure_ascii=False))

    def test_3_background_workers_never_write_or_scan_conversation_recall(self):
        coord = make_agent(self.coord_name, self.coord_dir, background=True)
        tid = coord._background.start(1, "Run isolated deck script", "", completion_items=WORK)["id"]
        worker_dir = coord._background.directory(tid)
        coord.BACKGROUND_TASK_ID = str(tid)
        coord.RUNTIME_DIR = worker_dir
        try:
            coord.conversations[1] = [
                {"role": "user", "content": "WORKER BRIEF SECRET MARKER alpha99"},
                {"role": "assistant", "content": "WORKER OUTPUT MARKER beta88"},
            ]
            coord.save_conversation(1)
        finally:
            coord.BACKGROUND_TASK_ID = ""
            coord.RUNTIME_DIR = self.coord_dir

        self.assertTrue((worker_dir / "conversation_1.json").is_file())
        coord._recall.ingest_saved(1)
        with closing(coord._recall.connect()) as db:
            bg_rows = db.execute("SELECT source, text FROM messages WHERE instr(lower(replace(source,'\\','/')), '/task_state/background/') > 0").fetchall()
            marker_rows = db.execute("SELECT source, text FROM messages WHERE text LIKE '%alpha99%' OR text LIKE '%beta88%'").fetchall()
        self.assertEqual(bg_rows, [])
        self.assertEqual(marker_rows, [])

    def test_4_evaluation_flood_and_old_stopped_tasks_do_not_blind_status_or_live_context(self):
        coord = make_agent(self.coord_name, self.coord_dir, background=True)
        store = coord._background

        # 1. Month-old stopped task with NO pending decision -> counted in set_aside, omitted from per-turn active tasks
        old_dead = store.start(1, "Month-old interrupted census", "", completion_items=WORK)["id"]
        put(store, old_dead, "needs_attention")
        with store.db() as db:
            db.execute("UPDATE tasks SET created=?, updated=? WHERE id=?", (time.time() - 20 * 86400, time.time() - 20 * 86400, old_dead))

        # 2. Month-old task WITH an open pending decision -> MUST remain visible in live_context
        old_question = store.start(1, "Old task awaiting owner choice", "", completion_items=WORK)["id"]
        put(store, old_question, "running")
        store.ask(1, old_question, "Keep format A or format B?")
        with store.db() as db:
            db.execute("UPDATE tasks SET created=?, updated=? WHERE id=?", (time.time() - 20 * 86400, time.time() - 20 * 86400, old_question))

        # 3. Real active and recent owner tasks (10 real tasks total including old_dead and old_question)
        earlier_real = []
        for j in range(7):
            rid = store.start(1, f"Recent owner job #{j}", "", completion_items=WORK)["id"]
            put(store, rid, "finished")
            earlier_real.append(rid)
        real_active = store.start(1, "Rewrite slides 25-27 in place", "", completion_items=WORK)["id"]
        put(store, real_active, "running")

        # 4. 15 queued skill-trial evaluation tasks started AFTER all real tasks
        eval_ids = []
        for i in range(15):
            eid = store.start(
                1,
                f"[Evaluation trial123/{i}] Write pulls.py",
                "",
                extra={"trial": "lesson-test", "eval": {"benchmark": True}},
                completion_items=WORK,
            )["id"]
            eval_ids.append(eid)

        status_ids = [r["id"] for r in store.status(1)]
        self.assertIn(real_active, status_ids)
        self.assertIn(old_question, status_ids)
        for rid in earlier_real:
            self.assertIn(rid, status_ids, "Queued evaluation flood evicted real owner tasks from status()!")
        self.assertLessEqual(len(set(status_ids) & set(eval_ids)), 1, f"Evaluation flood leaked into status(): {status_ids}")

        live_raw = store.live_context(1)
        self.assertIn(f'"task_id": {real_active}', live_raw)
        self.assertIn("Keep format A or format B?", live_raw)
        self.assertNotIn(f'"task_id": {old_dead}', live_raw)
        for eid in eval_ids:
            self.assertNotIn(f'"task_id": {eid}', live_raw)

    def test_5_autonomous_lesson_release_waits_for_quiet_chat_while_manual_release_drains_immediately(self):
        root = self.workspace
        (root / "dashboard").mkdir(exist_ok=True)
        for ag in roster.agents():
            (root / ag / "task_state").mkdir(parents=True, exist_ok=True)

        # Recent owner message 20 seconds ago in coordinator inbox
        now = time.time()
        coord_inbox = sqlite3.connect(root / self.coord_name / "task_state" / "inbox.sqlite3")
        with coord_inbox:
            coord_inbox.execute("CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, chat INTEGER, message INTEGER, handler TEXT, payload TEXT, status TEXT, created REAL)")
            coord_inbox.execute(
                "INSERT INTO jobs(chat, message, handler, payload, status, created) VALUES (?,?,?,?,?,?)",
                (1, 900, "handle_message", json.dumps({"text": "改完第26页发我"}), "done", now - 20),
            )
        coord_inbox.close()

        target = {"commit": "deadbeef" * 5, "digest": "cafebabe" * 8}
        children = []
        for ag in roster.agents():
            c = supervisor.Child(ag)
            c.adopted = 99999
            c.instance = f"inst-{ag}"
            children.append(c)
        fut = Future()
        fut.set_result(target)

        # Autonomous lesson_key release defers writing drain while owner is actively chatting
        atomic_json(
            root / "dashboard" / "restart_status.json",
            {
                "id": "rel-lesson-1",
                "agent": "all",
                "status": "testing",
                "lesson_key": "lesson-abc1234567890def",
                "requested": now - 120,
                "target": target,
                "components": list(roster.agents()),
            },
        )
        with (
            patch.object(supervisor, "ROOT", root),
            patch.object(release, "source", return_value=target),
            patch.object(supervisor.Child, "running", return_value=True),
            patch.object(supervisor, "live_status", return_value={"agents": {}}),
        ):
            supervisor.release_step(children, fut, lambda *a: fut)
            self.assertFalse((root / self.coord_name / "task_state" / "drain").exists(), "Lesson release drained mid-conversation!")

            # Once chat is quiet (>5 min old), the same lesson release writes drain cleanly
            with closing(sqlite3.connect(root / self.coord_name / "task_state" / "inbox.sqlite3")) as db, db:
                db.execute("UPDATE jobs SET created=?", (now - 900,))
            supervisor.release_step(children, None, lambda *a: fut)
            self.assertTrue((root / self.coord_name / "task_state" / "drain").exists())

            # Manual release (no lesson_key) drains immediately even when chat had a message 20s ago
            (root / self.coord_name / "task_state" / "drain").unlink()
            with closing(sqlite3.connect(root / self.coord_name / "task_state" / "inbox.sqlite3")) as db, db:
                db.execute("UPDATE jobs SET created=?", (now - 10,))
            fut2 = Future()
            fut2.set_result(target)
            atomic_json(
                root / "dashboard" / "restart_status.json",
                {
                    "id": "rel-manual-1",
                    "agent": "all",
                    "status": "testing",
                    "requested": now - 5,
                    "target": target,
                    "components": list(roster.agents()),
                },
            )
            supervisor.release_step(children, fut2, lambda *a: fut2)
            self.assertTrue((root / self.coord_name / "task_state" / "drain").exists(), "Manual release should drain immediately!")


if __name__ == "__main__":
    unittest.main()
