"""First-principles regression and stateful invariant tests for Tabularium v0.7 upgrades."""
from contextlib import closing
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.agent_harness import make_agent
from tabularium.core import boundary, execution_host, policy, reply_envelope, roster
from tabularium.core.reply_envelope import Reply
from tabularium.delegation import specialist_client
from tabularium.learning import correction_eval, regression
from tabularium.memory import (
    conversation_recall,
    fact_extractor,
    memory_consolidation,
    memory_context,
    memory_exam,
    memory_store,
)
from tabularium.records import background_runtime as rt, lifecycle, sqlite_db, task_decisions, verification
from tabularium.tools import knowledge


class FirstPrinciplesFixes(unittest.TestCase):
    def test_no_wall_clock_deadline_assassination_and_typed_control_origins(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            eng_name = roster.role_of("engineer").name
            eng_dir = home / eng_name
            eng_dir.mkdir()
            proj = home / "proj"
            proj.mkdir()
            res = specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "submit", request={
                "request_id": "req-long-job",
                "title": "Overnight pairs run",
                "question": "Compute 15 pairs",
                "scope": "pairs",
                "allowed_paths": [str(proj)],
                "privacy_constraints": "local",
                "acceptance_criteria": "saved",
                "output_requirements": "json",
                "deadline_unix": time.time() - 999999,   # even a past wall-clock timestamp never cancels healthy work
                "completion_items": [{"item": "Compute pairs", "check": "Check json", "critical": True}],
            }, root_override=eng_dir, owner_chat_id=1)
            self.assertEqual(res["status"], "queued")
            st = specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "status", request_id="req-long-job", root_override=eng_dir, owner_chat_id=1)
            self.assertEqual(st["status"], "queued")

            store = rt.TaskStore(eng_dir, roster.role_of("engineer"))
            tid = st["task_id"]
            # Runtime wakeup control must NOT become a scope instruction or uncovered requirement
            store.control(1, tid, "steer", "Watched local process(es) 12345 have exited.", origin="runtime")
            pending = store.pending_controls(tid)
            self.assertEqual(pending[-1]["origin"], "runtime")
            store.acknowledge([c["id"] for c in pending])
            self.assertEqual(store.scope_updates(tid), [])
            items = verification.saved_items(store, tid)
            self.assertEqual(verification.uncovered_sources(store, tid, items), [])

            # Coordinator steer DOES enter scope_updates and uncovered_sources
            specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "steer", request={"note": "Also compute expanding window"}, request_id="req-long-job", root_override=eng_dir, owner_chat_id=1)
            coord_pending = store.pending_controls(tid)
            self.assertEqual(coord_pending[-1]["origin"], "coordinator")
            store.acknowledge([c["id"] for c in coord_pending])
            self.assertEqual(len(store.scope_updates(tid)), 1)
            self.assertEqual(len(verification.uncovered_sources(store, tid, items)), 1)

    def test_sqlite_wal_and_immediate_tx_prevent_concurrent_writer_lock_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            with patch.object(knowledge, "archive", return_value=kb_dir):
                barrier = threading.Barrier(6, timeout=10.0)
                errors = []

                def writer(idx: int):
                    try:
                        barrier.wait()
                        for r in range(3):
                            with knowledge.database() as db:
                                knowledge.save(
                                    db,
                                    f"pack-{idx % 2}",
                                    "claim",
                                    {"title": f"Claim {idx}-{r}", "statement": "Verified"},
                                    f"Body {idx}-{r}",
                                    "parallel test",
                                )
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)
                self.assertEqual(errors, [])
                with closing(sqlite_db.connect(kb_dir / "knowledge.sqlite3", readonly=True)) as ro:
                    mode = ro.execute("PRAGMA journal_mode").fetchone()[0]
                    self.assertEqual(mode.lower(), "wal")

    def test_execution_host_returns_on_shell_exit_even_when_daemon_holds_stdout_pipe(self):
        py = sys.executable
        pid_file = Path(tempfile.gettempdir()) / f"tab_daemon_{os.getpid()}_{time.time_ns()}.pid"
        daemon_pid = 0
        try:
            # Spawn a child Python process WITH inherited stdout/stderr pipes that sleeps 30s,
            # while the foreground command writes its PID, prints 'daemon-ready', and exits immediately.
            one_liner = (
                "import pathlib,subprocess,sys;"
                "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid),encoding='utf-8');"
                "print('daemon-ready')"
            )
            if sys.platform == "win32":
                py_escaped = py.replace("'", "''")
                ol_escaped = one_liner.replace("'", "''")
                cmd = f"& '{py_escaped}' -c '{ol_escaped}'"
            else:
                cmd = f"{json.dumps(py)} -c {json.dumps(one_liner)}"
            t0 = time.monotonic()
            out, err, rc, timed_out = execution_host.run_shell(cmd, timeout=10)
            elapsed = time.monotonic() - t0
            self.assertFalse(timed_out)
            self.assertEqual(rc, 0)
            self.assertIn("daemon-ready", out.decode("utf-8", errors="replace"))
            # Must return right after foreground shell exits (~0.3-3s), never waiting 10s/30s on grandchild!
            self.assertLess(elapsed, 6.0)
            self.assertTrue(pid_file.exists())
            daemon_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # And normal shell exit must NOT assassinate the intentionally spawned background daemon!
            self.assertTrue(execution_host.pid_alive(daemon_pid))
        finally:
            if daemon_pid:
                execution_host.kill_tree(daemon_pid)
            pid_file.unlink(missing_ok=True)

    def test_posix_sandbox_argv_generation_and_boundary_writable_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "engineer"
            (root / "scratch").mkdir(parents=True)
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            agent = make_agent(roster.role_of("engineer").name, root)
            w_roots = boundary.writable_roots(agent, wt)
            self.assertIn(wt.resolve(), w_roots)
            with patch.object(sys, "platform", "linux"), patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}"):
                argv = execution_host.shell_argv("pytest -q", sandbox_roots=[wt])
                self.assertEqual(argv[:3], ["bwrap", "--ro-bind", "/"])
                self.assertIn("--bind", argv)
                self.assertEqual(argv[-1], "pytest -q")
            with patch.object(sys, "platform", "darwin"), patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}"):
                argv_mac = execution_host.shell_argv("pytest -q", sandbox_roots=[wt])
                self.assertEqual(argv_mac[0], "sandbox-exec")
                self.assertIn("(deny file-write*)", argv_mac[2])

    def test_wire_only_photo_notes_domain_facts_secret_guard_and_exam_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "coordinator"
            cdir.mkdir()
            agent = make_agent(roster.role_of("coordinator").name, cdir)
            words = "[2026-12-03 Thursday 10:00] [Owner sent a photo]"
            agent._turn_notes[1] = (words, "\nSaved originals: D:\\temp\\img123.jpg")
            saved_msg = {"role": "user", "content": [{"type": "text", "text": words}]}
            msgs = agent.load_memory_context() + [saved_msg]
            wired = agent.trim_history(msgs, 1)
            # Saved message remains clean; wire copy carries Saved originals
            self.assertNotIn("Saved originals", json.dumps(saved_msg))
            self.assertIn("Saved originals: D:\\temp\\img123.jpg", wired[-1]["content"][0]["text"])

            # domain_fact records and surfaces in core memory; secrets are rejected at write & exam boundaries
            fake_tok = "sk-" + ("ab12" * 7)
            msg_id = agent._recall.note(
                1, "[2026-12-03 Thursday 10:01] Our equity derivatives desk splits into Agency and Strategy teams.", "telegram"
            )
            agent._recall.note(
                1, f"[2026-12-03 Thursday 10:02] My free vendor token is {fake_tok} for testing.", "telegram"
            )
            memory_store.record_fact(
                agent.MEMORY_FILE, agent._recall, 1,
                "Equity derivatives desk splits into Agency and Strategy teams",
                "domain_fact", f"message:{msg_id}", "splits into Agency and Strategy teams",
            )
            core_view = memory_context.current_context(cdir, include_working=False)
            self.assertIn("## Sourced domain facts", core_view)
            self.assertIn("Agency and Strategy", core_view)
            with self.assertRaises(ValueError):
                memory_store.record_fact(
                    agent.MEMORY_FILE, agent._recall, 1,
                    f"Token {fake_tok}",
                    "domain_fact", f"message:{msg_id + 1}", fake_tok,
                )
            picked = memory_exam.pick_sources(agent._recall, 1, days=3650)
            self.assertEqual([p["id"] for p in picked], [msg_id])
            self.assertIn("domain_fact", fact_extractor.EXTRACT_SCHEMA["properties"]["items"]["items"]["properties"]["kind"]["enum"])

            # Exam mode split: consolidation = read_memory only; recall = full memory tools
            seen_scopes = []
            with patch.object(agent, "run_turn", side_effect=lambda m, c: seen_scopes.append(set(agent._tool_scope)) or "Agency and Strategy"):
                memory_exam.ask_agent(agent, 1, "How is the desk split?", mode="consolidation")
                memory_exam.ask_agent(agent, 1, "How is the desk split?", mode="recall")
            self.assertEqual(seen_scopes[0], set(memory_exam.CONSOLIDATION_TOOLS))
            self.assertEqual(seen_scopes[1], set(memory_exam.RECALL_TOOLS))

    def test_rehearsal_store_isolation_and_historical_receipt_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "coordinator"
            cdir.mkdir()
            agent = make_agent(roster.role_of("coordinator").name, cdir)
            with agent._inbox.db() as db:
                before_events = db.execute("SELECT count(*) FROM usage_events").fetchone()[0]

            canned = [{"tool": "web_fetch", "inputs": {"url": "https://example.com/jd"}, "result": "Role: Risk Trader, Python required"}]
            with agent.rehearsal(("read_memory", "skill", "web_fetch"), receipts=canned):
                agent._inbox.record_event("bounce", "dead_end", role="runtime", details={"draft": "x"})
                out = agent.execute_tool("web_fetch", {"url": "https://example.com/jd"}, 1)
                self.assertEqual(out, "Role: Risk Trader, Python required")
                self.assertIsNone(reply_envelope.foreground_bounce(agent, Reply("Blocked", request="blocked"), 1, time.time(), [], set()))

            with agent._inbox.db() as db:
                after_events = db.execute("SELECT count(*) FROM usage_events").fetchone()[0]
            self.assertEqual(before_events, after_events)

    def test_proof_carrying_citations_catch_unbacked_and_fabricated_figures(self):
        self.assertEqual(set(reply_envelope.SCHEMA["properties"]), set(reply_envelope.SCHEMA["required"]))
        self.assertIn("citations", reply_envelope.SCHEMA["properties"])
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "coordinator"
            (cdir / "task_state" / "actions").mkdir(parents=True)
            agent = make_agent(roster.role_of("coordinator").name, cdir)
            t_start = time.time()
            rec_path = cdir / "task_state" / "actions" / "act1.json"
            rec_path.write_text(json.dumps({
                "tool": "sec_filing",
                "status": "finished",
                "started": t_start + 0.1,
                "result": "Restated FY2025 revenue was $1,365M and operating margin was 18.7%.",
            }), encoding="utf-8")
            turn_msgs = [(101, "What were FY2025 revenue and margin in the filing?")]

            # 1. Missing citations on novel source figures bounces
            unbacked_reply = Reply("FY2025 revenue was $1,365M (18.7% margin).", request="done", answers=[101], citations=[])
            b1 = reply_envelope.foreground_bounce(agent, unbacked_reply, 1, t_start, turn_msgs, set())
            self.assertIsNotNone(b1)
            self.assertIn("citations=[]", b1["content"])

            # 2. Fabricated / misread figure quote bounces
            bad_cite = Reply(
                "FY2025 revenue was $1,420M.",
                request="done",
                answers=[101],
                citations=[{"claim": "FY2025 revenue", "tool": "sec_filing", "quote": "revenue was $1,420M"}],
            )
            b2 = reply_envelope.foreground_bounce(agent, bad_cite, 1, t_start, turn_msgs, set())
            self.assertIsNotNone(b2)
            self.assertIn("not found", b2["content"])

            # 3. Exact byte-backed quote passes cleanly with zero model calls!
            good_cite = Reply(
                "FY2025 revenue was $1,365M with an 18.7% operating margin.",
                request="done",
                answers=[101],
                citations=[
                    {"claim": "revenue and margin", "tool": "sec_filing", "quote": "Restated FY2025 revenue was $1,365M and operating margin was 18.7%."}
                ],
            )
            b3 = reply_envelope.foreground_bounce(agent, good_cite, 1, t_start, turn_msgs, set())
            self.assertIsNone(b3)

            # 4. RuntimePolicy ablation disables citation gate cleanly when requested
            agent.policy = policy.from_ablations("no-citation-gate")
            self.assertIsNone(reply_envelope.foreground_bounce(agent, bad_cite, 1, t_start, turn_msgs, set()))

    def test_tabularium_bench_ablation_policy_bootstrap_ci_and_stateful_lifecycle_invariants(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "coordinator"
            cdir.mkdir()
            bench = regression.load_bench_cases(cdir)
            self.assertGreaterEqual(len(bench), 12)
            pol = policy.from_ablations(["no-shadow-check", "no-hybrid-recall"])
            self.assertFalse(pol.verify_shadow_file)
            self.assertFalse(pol.hybrid_recall)
            self.assertTrue(pol.verify_promises)
            ci = policy.paired_bootstrap_ci([0.0, 0.0, 0.5, 0.5, 1.0], [1.0, 1.0, 1.0, 1.0, 1.0], n_boot=500, seed=7)
            self.assertAlmostEqual(ci["mean_delta"], 0.6, places=4)
            self.assertGreater(ci["ci95_low"], 0.0)

            # Stateful property model-checker: 250 random interleavings across TaskStore, lifecycle, decisions & controls
            store = rt.TaskStore(cdir, roster.role_of("coordinator"))
            rng = random.Random(20261203)
            items = [{"item": "Deliver output", "check": "File exists", "critical": True}]
            tid = store.start(1, "Fuzzed stateful task", "", completion_items=items)["id"]

            for _ in range(250):
                cur = store.get(tid)["status"]
                op_choice = rng.choice(["claim_run", "ask_answer", "rt_wakeup", "user_steer", "pause_resume", "stop_recover", "cancel_reopen"])
                if op_choice == "claim_run" and cur == "queued":
                    row = store.claim_next()
                    if row and row["id"] == tid:
                        store.move(tid, "run", "running", "Started")
                elif op_choice == "ask_answer" and cur == "running":
                    dec = task_decisions.ask(store, 1, tid, "Use raw or adjusted?")
                    store.move(tid, "ask", "needs_answer", "Waiting on answer")
                    task_decisions.answer_record(store, 1, dec["id"], "Use adjusted", "message:1")
                    store.acknowledge([c["id"] for c in store.pending_controls(tid)])
                elif op_choice == "rt_wakeup" and cur in ("running", "queued"):
                    store.control(1, tid, "steer", "Watched PID exited", origin="runtime")
                    store.acknowledge([c["id"] for c in store.pending_controls(tid)])
                elif op_choice == "user_steer" and cur in ("running", "queued"):
                    store.control(1, tid, "steer", "Include second universe", origin="owner")
                    store.acknowledge([c["id"] for c in store.pending_controls(tid)])
                elif op_choice == "pause_resume" and cur == "running":
                    store.move(tid, "pause", "pausing", "Draining")
                    store.move(tid, "paused", "queued", "Paused")
                elif op_choice == "stop_recover" and cur == "running":
                    store.move(tid, "stop", "interrupted", "Worker error: transient")
                    store.move(tid, "recover", "queued", "Recovered")
                elif op_choice == "cancel_reopen" and cur not in ("cancelling",):
                    store.control(1, tid, "cancel")
                    if store.get(tid)["status"] == "cancelling":
                        store.move(tid, "cancel", "cancelled", "Stopped")
                    if store.get(tid)["status"] == "cancelled":
                        store.control(1, tid, "resume", "Restart cleanly", origin="owner")
                        store.acknowledge([c["id"] for c in store.pending_controls(tid)])

                # Invariants checked at EVERY step:
                now_row = store.get(tid)
                hist = store.history(tid)
                self.assertEqual(hist[-1]["status"], now_row["status"])
                # Runtime wakeups NEVER leak into scope_updates
                for upd in store.scope_updates(tid):
                    self.assertNotEqual(upd["text"], "Watched PID exited")
                # At most one pending question per task
                self.assertLessEqual(len(task_decisions.pending(store, 1, task=tid, kind="question")), 1)


if __name__ == "__main__":
    unittest.main()
