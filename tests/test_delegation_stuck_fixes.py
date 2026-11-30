"""Regression tests for delegation deadlocks, orphaned questions, stall handling, and opaque 400 fallback."""
from contextlib import closing
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from agent_harness import make_agent, put
from tabularium.core.reply_envelope import Reply
from tabularium.models import provider_routing
from tabularium.records import lifecycle
from tabularium.records.background_runtime import DELEGATE_MAX_WAIT_SECONDS, WAITING
from tabularium.records.task_decisions import STOPPED_SHORT


WORK = [{"item": "Deliver reversal literature pack", "check": "Read saved report", "critical": True}]


class DelegationStuckFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        for name in ("coordinator", "librarian", "engineer"):
            (self.home / name).mkdir(parents=True, exist_ok=True)
        self.coordinator = make_agent("coordinator", self.home / "coordinator")
        self.cal = make_agent("librarian", self.home / "librarian")

    def test_delegated_specialist_partial_delivery_returns_without_stopped_short(self):
        store = self.cal._background
        tid = store.start(
            1,
            "Intraday trend models B: reversal",
            context="Research brief",
            extra={"notify_telegram": False},
            completion_items=WORK,
        )["id"]
        with closing(sqlite3.connect(store.database)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS research_requests(request_id TEXT PRIMARY KEY, task INTEGER)")
            db.execute("INSERT INTO research_requests(request_id, task) VALUES (?, ?)", ("coordinator-cal-1", tid))
            db.commit()
        put(store, tid, "running")
        report_text = "DONE: 1\nOPEN: 2 — specs incomplete\nEVIDENCE: report.md\nCOST: 450k"
        (store.directory(tid) / "result.txt").write_text(report_text, encoding="utf-8")

        state = store.finish(tid, Reply(report_text, task_outcome="none"))
        self.assertEqual(state, "needs_attention")
        self.assertEqual(store.decisions(1, tid), [])
        saved = (store.directory(tid) / "result.txt").read_text(encoding="utf-8")
        self.assertNotIn(STOPPED_SHORT, saved)

        # Explicit QUESTION from the specialist still parks in needs_answer for Cato
        tid2 = store.start(1, "Clarify scope", extra={"notify_telegram": False}, completion_items=WORK)["id"]
        put(store, tid2, "running")
        store.ask(1, tid2, "Use 5-minute or 15-minute horizon?")
        self.assertEqual(store.finish(tid2, Reply("Waiting on horizon.", task_outcome="blocked")), "needs_answer")

    def test_repeated_question_text_with_new_decision_id_relays_and_wakes_owner(self):
        store = self.coordinator._background
        tid = store.start(1, "Receive Cal work", completion_items=WORK)["id"]
        put(store, tid, "running")
        store.add_delegation(tid, "cal", "req-cal-1", "reversal pack", "owner_decision")
        (store.directory(tid) / "result.txt").write_text("Waiting.", encoding="utf-8")
        self.assertEqual(store.finish(tid, Reply("Waiting.", task_outcome="none")), WAITING)

        current = {"status": "question", "decision_id": 8, "question": "Approve revised scope?"}
        store.status_checker = lambda ag, rid: current
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], "queued")
        first_controls = store.pending_controls(tid)
        self.assertEqual(len(first_controls), 1)
        store.acknowledge([c["id"] for c in first_controls])

        # Owner answers and parks back in WAITING; delegate later asks another question with identical wording (new id=9)
        put(store, tid, "running")
        self.assertEqual(store.finish(tid, Reply("Answered and waiting.", task_outcome="none")), WAITING)
        current = {"status": "question", "decision_id": 9, "question": "Approve revised scope?"}
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], "queued")
        self.assertEqual(len(store.pending_controls(tid)), 1)

    def test_orphaned_open_delegation_wakes_stopped_or_finished_owner_and_stall_wakes_coordinator(self):
        store = self.coordinator._background
        tid = store.start(1, "Receive Vit work", completion_items=WORK)["id"]
        put(store, tid, "needs_attention")
        store.add_delegation(tid, "vit", "req-vit-238", "combined model", "owner_decision")

        # Even though owner task is in needs_attention, a delegate question wakes it
        state_box = {"val": {"status": "question", "decision_id": 32, "question": "Approve pre-registration?"}}
        store.status_checker = lambda ag, rid: state_box["val"]
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], "queued")
        self.assertTrue(any("Approve pre-registration?" in c["text"] for c in store.pending_controls(tid)))
        store.acknowledge([c["id"] for c in store.pending_controls(tid)])

        # Even if owner task finished an earlier phase, an open delegation returning wakes it
        put(store, tid, "finished")
        state_box["val"] = "partial"
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], "queued")
        self.assertTrue(any("req-vit-238 returned" in c["text"] for c in store.pending_controls(tid)))
        store.acknowledge([c["id"] for c in store.pending_controls(tid)])

        # Stall timer uses delegation's own progress (not an old park timestamp) and wakes Cato instead of stopping
        tid2 = store.start(1, "Coordinate multi-phase Vit work", completion_items=WORK)["id"]
        old_park = time.time() - (DELEGATE_MAX_WAIT_SECONDS + 600)
        with store.db() as db:
            db.execute("UPDATE tasks SET status=?, updated=? WHERE id=?", (WAITING, old_park, tid2))
            lifecycle.record(db, tid2, "park", WAITING, at=old_park)
        # Newly submitted delegation (5 min old) must NOT trigger stall wake despite old_park > 45 min
        store.add_delegation(tid2, "vit", "req-vit-fresh", "phase 3b", "owner_decision")
        store.status_checker = lambda ag, rid: "running"
        store.poll_waiting()
        self.assertEqual(store.get(tid2)["status"], WAITING)

        # Backdate delegation's created/updated past DELEGATE_MAX_WAIT_SECONDS -> wakes Cato (queued), NEVER needs_attention
        stale_t = time.time() - (DELEGATE_MAX_WAIT_SECONDS + 120)
        with store.db() as db:
            db.execute("UPDATE delegations SET created=?, updated=? WHERE request_id='req-vit-fresh'", (stale_t, stale_t))
        store.poll_waiting()
        self.assertEqual(store.get(tid2)["status"], "queued")
        steers = [c["text"] for c in store.pending_controls(tid2)]
        self.assertTrue(any("no checkpoint or status progress" in s for s in steers))
        res_file = store.directory(tid2) / "result.txt"
        self.assertFalse(res_file.exists() and "所以暂停了" in res_file.read_text(encoding="utf-8"))

    def test_chatgpt_plan_opaque_400_falls_over_while_param_400_and_401_raise(self):
        class FailStream:
            def __init__(self, err):
                self.err = err
            def __enter__(self):
                raise self.err
            def __exit__(self, *a):
                return False

        opaque = Exception("Error code: 400 - {'error': {'message': 'Bad Request', 'type': None, 'code': None, 'param': None}}")
        opaque.status_code = 400
        opaque.body = {"error": {"message": "Bad Request", "type": None, "code": None, "param": None}, "status": 400}
        client = NS(responses=NS(create=lambda **kw: FailStream(opaque)))
        with self.assertRaises(provider_routing.Unavailable):
            self.cal._responses_call(client, model="m", instructions="", input_items=[], tools=[], plan_mode=True)

        real_400 = Exception("Invalid parameter")
        real_400.status_code = 400
        real_400.body = {"error": {"message": "Invalid tool schema", "type": "invalid_request_error", "code": None, "param": "tools"}}
        client2 = NS(responses=NS(create=lambda **kw: FailStream(real_400)))
        with self.assertRaises(Exception) as ctx:
            self.cal._responses_call(client2, model="m", instructions="", input_items=[], tools=[], plan_mode=True)
        self.assertNotIsInstance(ctx.exception, provider_routing.Unavailable)

    def test_worker_wait_for_pids_parks_and_wakes_on_exit_and_run_checks_blocks_sleep_loops(self):
        import subprocess
        import sys
        from tabularium.core.outcome import Refused
        vit = make_agent("engineer", self.home / "engineer")
        store = vit._background
        tid = store.start(1, "Run long fit", extra={"notify_telegram": False}, completion_items=WORK)["id"]
        put(store, tid, "running")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=flags)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))

        store.checkpoint(1, tid, "Started detached fit", "Inspect output", ["fit.log"], wait_for_pids=[proc.pid])
        (store.directory(tid) / "result.txt").write_text("Waiting for fit.", encoding="utf-8")
        self.assertEqual(store.finish(tid, Reply("Waiting for fit.", task_outcome="waiting")), WAITING)

        # While PID is alive, poll_waiting keeps worker parked at zero tokens
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], WAITING)

        # Once PID exits, poll_waiting wakes worker with a steer and clears wait_for_pids
        proc.kill()
        proc.wait()
        store.poll_waiting()
        self.assertEqual(store.get(tid)["status"], "queued")
        self.assertTrue(any("Watched local process" in c["text"] for c in store.pending_controls(tid)))
        cp = json.loads((store.directory(tid) / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(cp.get("wait_for_pids"), [])

        # Fake sleep-polling pytest file is refused with guidance to use wait_for_pids
        fake_gate = self.home / "engineer" / "test_fake_gate.py"
        fake_gate.write_text("import time\ndef test_wait():\n    while True:\n        time.sleep(10)\n", encoding="utf-8")
        out = vit.tool_run_checks("pytest", str(self.home / "engineer"), "test_fake_gate.py")
        self.assertIsInstance(out, Refused)
        self.assertIn("wait_for_pids", str(out))

    def test_project_monitor_ignores_stale_health_from_previous_worker_pid(self):
        store = self.coordinator._background
        tid = store.start(1, "Receive Vit work", completion_items=WORK)["id"]
        with store.db() as db:
            db.execute("UPDATE tasks SET status='running', pid=31700 WHERE id=?", (tid,))
        hpath = store.directory(tid) / "task_state" / "health.json"
        hpath.parent.mkdir(parents=True, exist_ok=True)
        # Old worker PID 20001 from an hour ago must NOT trigger false 10-minute alert on new PID 31700
        hpath.write_text(json.dumps({"pid": 20001, "phase": "model", "last_progress": time.time() - 3600}), encoding="utf-8")
        alerts = []
        store.projects.monitor(lambda chat, msg: alerts.append(msg), store)
        self.assertEqual(alerts, [])

        # Matching live PID genuinely stalled > 10 minutes DOES alert
        hpath.write_text(json.dumps({"pid": 31700, "phase": "model", "last_progress": time.time() - 3600}), encoding="utf-8")
        store.projects.monitor(lambda chat, msg: alerts.append(msg), store)
        self.assertEqual(len(alerts), 1)

    def test_foreground_live_context_surfaces_recently_completed_delegations(self):
        store = self.coordinator._background
        tid = store.start(1, "Receive Cal reversal work", completion_items=WORK)["id"]
        store.add_delegation(tid, "cal", "coordinator-cal-fg-138", "Intraday reversal literature", "owner_decision")
        with store.db() as db:
            db.execute("UPDATE delegations SET status='read', updated=? WHERE request_id='coordinator-cal-fg-138'", (time.time(),))
        put(store, tid, "finished")

        ctx = store.live_context(1)
        self.assertIn("coordinator-cal-fg-138", ctx)
        payload = json.loads(ctx.split("\n", 1)[1])
        rec = next(d for d in payload["recent_delegations"] if d["request_id"] == "coordinator-cal-fg-138")
        self.assertEqual(rec["status"], "read")
        self.assertEqual(rec["owner_status"], "finished")


if __name__ == "__main__":
    unittest.main()
