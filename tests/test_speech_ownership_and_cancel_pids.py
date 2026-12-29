"""First-principles speech ownership, bilingual runtime fallbacks, dashboard trial routing, and watched-PID cancellation.

Verifies the four invariants:
1. One speaker per action: `cancelled` and `superseded` tasks never trigger background monitor chat announcements.
2. All remaining runtime fallback notices route through `RUNTIME_WORDS` in first-person English or Chinese matching the
   owner's message/request, with no hardcoded third-person or English-only strings left in `background_runtime` or
   `agent_runtime`.
3. Background skill-trial completion reports route to the dashboard (`channel='dashboard'`), never spamming Telegram.
4. Cancelling a task terminates any live detached child processes recorded in `checkpoint.json` (`wait_for_pids`) and
   clears `wait_for_pids`.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import tests.agent_harness as agent_harness  # noqa: F401
from tabularium.core import roster
from tabularium.core.agent_runtime import DurableInbox, runtime_words
from tabularium.records.background_runtime import DECLINED_NOTE, TaskStore

WORK = [{"item": "Deliver output", "check": "result exists", "critical": True}]


class SpeechOwnershipAndCancelPidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.role = roster.by_role("coordinator")
        self.store = TaskStore(self.root, self.role)

    def _quiet_tick(self, send, trial_send=None):
        self.store.launch_next = lambda: None
        self.store.poll_waiting = lambda: None
        self.store.last_monitor = self.store.last_delegate_poll = time.time()
        self.store.tick(send, trial_send=trial_send)

    def test_1_cancelled_and_superseded_tasks_never_emit_monitor_chat_messages(self):
        t_cancel = self.store.start(1, "分开跑两个数据集的测试", completion_items=WORK)["id"]
        self.store.control(1, t_cancel, "cancel")
        self.assertEqual(self.store.get(t_cancel)["status"], "cancelled")

        t_sup = self.store.start(1, "Old superseded run", completion_items=WORK)["id"]
        with self.store.db() as db:
            db.execute("UPDATE tasks SET status='superseded', notified=0 WHERE id=?", (t_sup,))

        sent = []
        self._quiet_tick(lambda chat, text, *a: sent.append((chat, str(text))) or True)
        self.assertEqual(sent, [], "cancelled and superseded tasks must never emit monitor chat messages")
        self.assertEqual(self.store.get(t_cancel)["notified"], 1)
        self.assertEqual(self.store.get(t_sup)["notified"], 1)

    def test_2_worker_failures_and_queue_notices_use_bilingual_first_person_runtime_words(self):
        import inspect
        import tabularium.records.background_runtime as bg_mod

        # Permanent worker crash: Chinese request -> first-person Chinese; English request -> first-person English
        zh_task = self.store.start(1, "整理样本数据并输出汇总表", completion_items=WORK)["id"]
        en_task = self.store.start(1, "Compute summary table", completion_items=WORK)["id"]
        with self.store.db() as db:
            db.execute("INSERT INTO worker_failures(task, note, notified, created) VALUES (?, ?, 0, ?)", (zh_task, "boom", time.time()))
            db.execute("INSERT INTO worker_failures(task, note, notified, created) VALUES (?, ?, 0, ?)", (en_task, DECLINED_NOTE, time.time()))

        notices = []
        self.store.report_worker_failures(lambda chat, text: notices.append(str(text)) or True)
        self.assertEqual(len(notices), 2)
        zh_msg, en_msg = notices[0], notices[1]
        self.assertIn("我", zh_msg)
        self.assertIn("停止重试", zh_msg)
        self.assertNotIn(self.role.display, zh_msg)
        self.assertTrue(en_msg.startswith("I could not finish 'Compute summary table'"), en_msg)
        self.assertIn("safety filter", en_msg)

        # 3-deep queue notice: Chinese message -> Chinese notice; English message -> English notice
        zh_q = runtime_words("queued", "帮我再查一下前十项记录")
        en_q = runtime_words("queued", "Check top 10 records too")
        self.assertIn("/stop", zh_q)
        self.assertIn("排队", zh_q)
        self.assertIn("I'm still on your earlier messages", en_q)

        # Static guard: no leftover hardcoded English chat strings in background_runtime.py
        bg_src = inspect.getsource(bg_mod)
        self.assertNotIn("I've stopped the background work", bg_src)
        self.assertNotIn("could not finish '", bg_src)

    def test_3_background_trial_completion_routes_to_dashboard_not_telegram(self):
        from contextlib import closing

        agent = agent_harness.make_agent(self.role.name, self.root)
        tg_sent = []
        agent.bot.send_message = lambda chat, text, **kw: tg_sent.append(text)
        trial_send = agent._trial_notice_sender()
        self.assertTrue(trial_send(1, "Skill edit lesson-abc123: trial passed."))
        self.assertEqual(tg_sent, [], "trial report must not go to Telegram")
        with closing(agent.outbox()._db()) as db:
            saved = [dict(r) for r in db.execute("SELECT channel, status, original FROM outbox")]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["channel"], "dashboard")
        self.assertEqual(saved[0]["status"], "sent")
        self.assertIn("lesson-abc123", saved[0]["original"])

    def _sleeper(self, code="import time; time.sleep(60)", **kwargs):
        proc = subprocess.Popen([sys.executable, "-c", code],
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        self.addCleanup(cleanup)
        return proc

    def test_failed_termination_retains_checkpoint_and_task_for_retry(self):
        from unittest.mock import patch
        from tabularium.core import execution_host
        tid = self.store.start(1, "Solver still running", completion_items=WORK)["id"]
        proc = self._sleeper()
        self.store.checkpoint(1, tid, "Started", "Read output", [], wait_for_pids=[proc.pid])
        before = self.store.get(tid)["status"]
        blocked = patch.object(execution_host, "kill_tree", return_value=False)
        blocked.start()
        self.addCleanup(blocked.stop)
        self.assertRaisesRegex(RuntimeError, str(proc.pid), self.store.control, 1, tid, "cancel")
        self.assertEqual(self.store.get(tid)["status"], before)
        self.assertEqual(self.store.waiting_on_live_pids(tid), [proc.pid])
        self.assertIsNone(proc.poll())
        blocked.stop()
        self.store.control(1, tid, "cancel")
        proc.wait(timeout=3)
        self.assertEqual(self.store.waiting_on_live_pids(tid), [])

    @unittest.skipUnless(sys.platform == "win32", "Windows process creation times")
    def test_pid_created_after_checkpoint_cannot_be_cancelled(self):
        tid = self.store.start(1, "Old solver", completion_items=WORK)["id"]
        proc = self._sleeper()
        self.store.checkpoint(1, tid, "Started", "Read output", [], wait_for_pids=[proc.pid])
        path = self.store.directory(tid) / "checkpoint.json"
        cp = json.loads(path.read_text(encoding="utf-8"))
        cp["updated"] = time.time() - 300
        path.write_text(json.dumps(cp), encoding="utf-8")
        from tabularium.core import execution_host
        self.assertTrue(execution_host.kill_tree(proc.pid, started_before=cp["updated"]))
        self.assertIsNone(proc.poll())
        self.assertEqual(self.store.waiting_on_live_pids(tid), [])
        self.store.control(1, tid, "cancel")
        self.assertIsNone(proc.poll())

    @unittest.skipUnless(sys.platform == "win32", "Windows detached process tree")
    def test_cancel_stops_descendants_and_leaves_sibling_running(self):
        import win32api
        import win32event
        tid = self.store.start(1, "Detached solver tree", completion_items=WORK)["id"]
        sibling = self._sleeper()
        root = self._sleeper(
            "import subprocess, sys; p=subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(30)'], creationflags=subprocess.CREATE_NO_WINDOW); "
            "print(p.pid, flush=True); p.wait()", stdout=subprocess.PIPE, text=True)
        self.addCleanup(root.stdout.close)
        handle = win32api.OpenProcess(0x100001, False, int(root.stdout.readline()))
        try:
            self.store.checkpoint(1, tid, "Started", "Read output", [], wait_for_pids=[root.pid])
            self.store.control(1, tid, "cancel")
            self.assertEqual(win32event.WaitForSingleObject(handle, 1000), win32event.WAIT_OBJECT_0)
            root.wait(timeout=2)
            self.assertIsNone(sibling.poll())
        finally:
            if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT:
                win32api.TerminateProcess(handle, 1)
            handle.Close()

    def test_4_cancelling_task_terminates_watched_detached_pids_and_clears_checkpoint(self):
        tid = self.store.start(1, "Run detached solver", completion_items=WORK)["id"]
        proc = self._sleeper()
        self.assertTrue(self.store.local_pid_alive(proc.pid))

        self.store.checkpoint(1, tid, "Started solver", "Read fit output", [], wait_for_pids=[proc.pid])
        cp_before = json.loads((self.store.directory(tid) / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(cp_before.get("wait_for_pids"), [proc.pid])

        self.store.control(1, tid, "cancel")
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.poll(), "watched child PID must be terminated when its task is cancelled")
        cp_after = json.loads((self.store.directory(tid) / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(cp_after.get("wait_for_pids", []), [])


if __name__ == "__main__":
    unittest.main()
