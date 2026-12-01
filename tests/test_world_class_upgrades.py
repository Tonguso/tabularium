"""End-to-end regression tests for Phase 1–4 world-class Tabularium upgrades."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

from tests.agent_harness import make_agent
from tabularium.core import roster, turn_loop
from tabularium.core.reply_envelope import Reply
from tabularium.delegation import delegate_local
from tabularium.learning import learning, regression, specialist_review
from tabularium.memory import conversation_recall, memory_exam, semantic_index, work_facts
from tabularium.paths import tool_env
from tabularium.records import background_runtime as rt, task_decisions, verification, worktree
from tabularium.tools import code_intel


class Phase1Fixes(unittest.TestCase):
    def test_worktree_merge_preserves_git_committed_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "engineer").mkdir(parents=True)
            repo = root / "project"
            repo.mkdir()
            for cmd in (
                ["git", "init"],
                ["git", "config", "user.email", "builder@example.com"],
                ["git", "config", "user.name", "Builder"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / "alpha.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            store = rt.TaskStore(home / "engineer", roster.role_of("engineer"))
            tid = store.start(1, "Implement feature", "", completion_items=[
                {"item": "Write feature", "check": "File exists", "critical": True}
            ])["id"]
            info = worktree.ensure_task_worktree(store, tid, [str(repo)])
            self.assertIsNotNone(info)
            wt = Path(info["worktree"])
            # Engineer commits inside the isolated worktree (leaving git status clean!)
            (wt / "alpha.py").write_text("x = 2\n", encoding="utf-8")
            (wt / "beta.py").write_text("y = 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "engineer commit"], cwd=wt, check=True, capture_output=True)
            self.assertEqual(worktree._dirty_relpaths(wt), [])

            merged = worktree.merge_task(store, tid)
            self.assertTrue(merged["merged"])
            self.assertEqual(sorted(merged["files"]), ["alpha.py", "beta.py"])
            self.assertEqual((repo / "alpha.py").read_text(encoding="utf-8"), "x = 2\n")
            self.assertEqual((repo / "beta.py").read_text(encoding="utf-8"), "y = 42\n")

    def test_verify_requirement_on_prose_items_never_triggers_runaway_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = Path(tmp) / "librarian"
            lib_dir.mkdir()
            agent = make_agent(roster.role_of("librarian").name, lib_dir, background=True)
            items = [{"item": f"Prose pack section {i}", "check": "Read markdown", "critical": True} for i in range(1, 7)]
            tid = agent._background.start(1, "Build pack", "", completion_items=items)["id"]
            agent.BACKGROUND_TASK_ID = str(tid)
            with agent._background.db() as db:
                db.execute("CREATE TABLE IF NOT EXISTS research_requests(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)")
                db.execute("INSERT INTO research_requests VALUES ('req-lib-1', 'd', ?, ?, ?)", (tid, time.time() + 3600, time.time()))
            # Call verify_requirement 6 times in a row (including with own request_id): must NOT raise RunawayStop!
            for idx in range(1, 7):
                res = agent.execute_tool("verify_requirement", {"task_id": tid, "item": idx, "request_id": "req-lib-1"}, 1)
                parsed = json.loads(res)
                self.assertEqual(parsed["status"], "unverified")
                self.assertTrue(parsed["judgment_only"])

    def test_wait_for_pids_fast_exit_race_queues_immediate_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng_dir = Path(tmp) / "engineer"
            eng_dir.mkdir()
            store = rt.TaskStore(eng_dir, roster.role_of("engineer"))
            tid = store.start(1, "Run fast solver", "", completion_items=[
                {"item": "Solver output", "check": "Check json", "critical": True,
                 "verification": {"kind": "contains", "paths": [str(eng_dir / "out.json")], "text": "ok"}}
            ])["id"]
            with store.db() as db:
                db.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
            # PID 99999999 has already exited by the time finish() runs
            store.checkpoint(1, tid, "Started solver", "Read out.json", [], guesses=["none"], wait_for_pids=[99999999])
            state = task_decisions.finish(store, tid, Reply("Waiting on solver PID", complete=True, task_outcome="waiting"))
            self.assertEqual(state, "queued")
            controls = store.pending_controls(tid)
            self.assertEqual(len(controls), 1)
            self.assertIn("99999999", controls[0]["text"])

    def test_specialist_review_markdown_verdict_and_fail_closed_default(self):
        self.assertEqual(specialist_review.parse_verdict("**VERDICT:** disproved\n**DISPROVED_ITEMS:** 1, 3"), ("disproved", [1, 3]))
        self.assertEqual(specialist_review.parse_verdict("No structured header returned at all."), ("insufficient_evidence", []))
        self.assertEqual(regression.JUDGE_MODEL, "claude-haiku-4-5")

    def test_memory_exam_strips_attachment_cache_paths_and_tool_env_prepends_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = conversation_recall.ConversationRecall(Path(tmp))
            msg = (
                "[2026-11-30 Monday 10:00] Remember that my Tokyo office lease renews every October.\n"
                "Saved originals: D:\\Agents\\coordinator\\attachments\\images\\123456789\\abcdef0123456789.jpg"
            )
            rec.record(1, [{"role": "user", "content": msg}], "test")
            picked = memory_exam.pick_sources(rec, 1, days=3650)
            self.assertEqual(len(picked), 1)
            self.assertNotIn("Saved originals", picked[0]["text"])
            self.assertNotIn("attachments", picked[0]["text"])
        env = tool_env()
        py_dir = str(Path(sys.executable).resolve().parent).lower()
        self.assertEqual(env["PATH"].split(os.pathsep)[0].lower(), py_dir)


class Phase2SpeedAndCaching(unittest.TestCase):
    def test_core_memory_pins_to_seed_keeping_middle_turns_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "coordinator"
            cdir.mkdir()
            agent = make_agent(roster.role_of("coordinator").name, cdir)
            (cdir / "memory.md").write_text("# Memory\n\n- Preferred currency: GBP\n", encoding="utf-8")
            msgs = agent.load_memory_context() + [
                {"role": "user", "content": "[2026-12-01 Tuesday 10:00] First question"},
                {"role": "assistant", "content": "First answer"},
                {"role": "user", "content": "[2026-12-01 Tuesday 10:05] Second question"},
                {"role": "assistant", "content": "Second answer"},
            ]
            wire1 = agent.trim_history(msgs, 1)
            msgs.extend([
                {"role": "user", "content": "[2026-12-01 Tuesday 10:10] Third question"},
                {"role": "assistant", "content": "Third answer"},
                {"role": "user", "content": "[2026-12-01 Tuesday 10:15] Fourth question"},
            ])
            wire2 = agent.trim_history(msgs, 1)
            self.assertIn("Preferred currency: GBP", json.dumps(wire2[0]))
            self.assertEqual(wire1[0], wire2[0])
            # Completed earlier turns stay 100% byte-identical across subsequent turns!
            self.assertEqual(wire1[2], wire2[2])

    def test_parallel_safe_tools_execute_concurrently_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            ldir = Path(tmp) / "librarian"
            ldir.mkdir()
            agent = make_agent(roster.role_of("librarian").name, ldir)

            all_started = threading.Barrier(4, timeout=5.0)
            last_finished_first = threading.Event()

            def barrier_fetch(url: str, query: str = ""):
                # Proves all 4 calls run concurrently (sequential execution cannot pass a 4-party barrier)
                # and forces url /3 to return before /0../2 to prove call-order preservation.
                all_started.wait()
                if url.endswith("/3"):
                    last_finished_first.set()
                else:
                    assert last_finished_first.wait(timeout=5.0)
                return f"fetched:{url}"

            agent.tool_web_fetch = barrier_fetch
            calls = [(f"c{i}", "web_fetch", {"url": f"https://example.com/{i}"}) for i in range(4)]
            blocks = [{"type": "tool_use", "id": cid, "name": n, "input": inp} for cid, n, inp in calls]
            step = [0]

            class FakeProvider:
                def exchange(self, api_messages):
                    step[0] += 1
                    if step[0] == 1:
                        return turn_loop.Exchange(blocks=blocks, calls=calls, history=api_messages)
                    return turn_loop.Exchange(text='{"reply": "All fetched"}', blocks=[{"type": "text", "text": "All fetched"}], calls=[], history=api_messages)

            msgs = agent.load_memory_context() + [{"role": "user", "content": "Fetch 4 pages"}]
            reply = turn_loop.run(agent, msgs, 1, FakeProvider())
            self.assertEqual(str(reply), "All fetched")
            tool_results = [m for m in msgs if m["role"] == "user" and isinstance(m["content"], list) and m["content"][0].get("type") == "tool_result"][-1]["content"]
            self.assertEqual([r["content"] for r in tool_results], [f"fetched:https://example.com/{i}" for i in range(4)])

    def test_inprocess_delegation_and_resume_steer_without_rework_penalty(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            roster_data = {
                "version": 1,
                "owner": {"name": "Alex"},
                "agents": [
                    {"key": "lead", "role": "coordinator", "display_name": "Lead", "short_name": "Lead", "title": "Chief", "handle": "lead"},
                    {"key": "builder", "role": "engineer", "display_name": "Builder", "short_name": "Build", "title": "Engineer", "handle": "build"},
                ],
            }
            (home / "roster.json").write_text(json.dumps(roster_data), encoding="utf-8")
            (home / "lead").mkdir()
            (home / "builder").mkdir()
            proj = home.parent / f"proj_{os.getpid()}"
            proj.mkdir(exist_ok=True)
            try:
                with patch.dict(os.environ, {"TABULARIUM_HOME": str(home), "TABULARIUM_ROSTER": str(home / "roster.json")}):
                    coord = make_agent("lead", home / "lead")
                    real_run = subprocess.run

                    def guard_no_python_delegate(argv, *a, **kw):
                        joined = " ".join(str(x) for x in argv)
                        if "tabularium.delegation" in joined:
                            raise AssertionError(f"Must run delegation in-process, got subprocess: {joined}")
                        return real_run(argv, *a, **kw)

                    from tabularium.channels.owner_telegram import OWNER_CHAT_ID
                    with patch("subprocess.run", side_effect=guard_no_python_delegate):
                        sub = json.loads(coord.tool_delegate(
                            action="submit", chat_id=OWNER_CHAT_ID, agent="build",
                            brief="Stage 1 probe", purpose="Stage 1",
                            completion_condition="Probe saved", budget_tokens=50000,
                            allowed_paths=[str(proj)],
                            completion_items=[{"item": "Probe", "check": "File saved", "critical": True, "early": True}],
                        ))
                        rid = sub["request_id"]
                        steered = json.loads(coord.tool_delegate(
                            action="steer", chat_id=OWNER_CHAT_ID, agent="build", request_id=rid,
                            note="Stage 1 looks good; proceed to Stage 2.",
                        ))
                        self.assertEqual(steered["request_id"], rid)
                        card = coord._background.scorecard(rid)
                        self.assertEqual(card["reworks"] or 0, 0)
            finally:
                import shutil
                shutil.rmtree(proj, ignore_errors=True)


class Phase3MemoryCodeAndBrowser(unittest.TestCase):
    def test_bilingual_recall_temporal_work_facts_and_vector_rrf(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cdir = home / "coordinator"
            cdir.mkdir()
            rec = conversation_recall.ConversationRecall(cdir)
            rec.record(1, [{"role": "user", "content": "[2026-11-29 Sunday 14:00] 看看隐含波动率曲面和协整配对的回撤"}], "chat")
            hits = rec.search(1, query="implied volatility")
            self.assertTrue(hits["matches"])
            self.assertIn("隐含波动率", hits["matches"][0]["excerpt"])

            old_id = work_facts.record(cdir, "Vendor endpoint v1 uses /api/v1/vol", "api", "task:1", "verified v1", subject="vol_api")
            new_id = work_facts.record(cdir, "Vendor endpoint v2 uses /api/v2/波动率", "api", "task:2", "verified v2", subject="vol_api", supersedes=old_id)
            active = work_facts.search(cdir, "volatility")
            self.assertEqual([h["id"] for h in active], [new_id])
            all_hist = work_facts.search(cdir, "endpoint", include_expired=True)
            self.assertEqual({h["id"] for h in all_hist}, {old_id, new_id})

            # SemanticVectorStore + RRF rescues pure semantic vector match with zero lexical overlap
            sem_id = work_facts.record(cdir, "Equities desk holiday calendar shifts settlement T+1", "ops", "task:3", "settlement", subject="settlement")
            vs = semantic_index.SemanticVectorStore(home / "task_state" / "semantic_vectors.sqlite3")
            vs.upsert_vectors("work_facts", [(sem_id, "settlement", np.array([1.0, 0.0, 0.0], dtype=np.float32))])
            vec_hits = work_facts.search(cdir, "nonexistent_lexical_token", query_vector=np.array([0.99, 0.05, 0.0], dtype=np.float32))
            self.assertEqual(vec_hits[0]["id"], sem_id)

    def test_ast_code_outline_and_references_and_browser_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg"
            pkg.mkdir()
            src_file = pkg / "calc.py"
            src_file.write_text(
                "class SpreadEngine:\n"
                "    def compute_half_life(self, series):\n"
                "        return len(series)\n\n"
                "def run_pipeline(data):\n"
                "    eng = SpreadEngine()\n"
                "    return eng.compute_half_life(data)\n",
                encoding="utf-8",
            )
            outline = code_intel.code_outline(str(src_file))
            self.assertIn("class SpreadEngine", outline)
            self.assertIn("def compute_half_life(series)", outline)
            jumped = code_intel.code_outline(str(src_file), symbol="SpreadEngine.compute_half_life")
            self.assertIn("return len(series)", jumped)
            refs = code_intel.code_references(str(pkg), symbol="compute_half_life")
            meta = json.loads(refs.splitlines()[0])
            self.assertEqual((meta["definitions"], meta["references"]), (1, 1))

            from tabularium.core.web_tools import WebTools
            self.assertEqual(WebTools._resolve_browser_selector("@e7"), '[data-tabularium-ref="e7"]')
            self.assertEqual(WebTools._resolve_browser_selector("button.primary"), "button.primary")


class Phase4ElasticRosterLearningAndVoice(unittest.TestCase):
    def test_multi_specialist_roster_and_toml_worker_pool_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data = {
                "version": 1,
                "owner": {"name": "Alex"},
                "agents": [
                    {"key": "lead", "role": "coordinator", "display_name": "Lead", "short_name": "Lead", "title": "Chief", "handle": "lead"},
                    {"key": "reader", "role": "librarian", "display_name": "Reader", "short_name": "Read", "title": "Filings Librarian", "handle": "read"},
                    {"key": "pliny", "role": "librarian", "display_name": "Pliny", "short_name": "Pliny", "title": "Macro Librarian", "handle": "pliny"},
                    {"key": "builder", "role": "engineer", "display_name": "Builder", "short_name": "Build", "title": "Quant Engineer", "handle": "build"},
                    {"key": "archimedes", "role": "engineer", "display_name": "Archimedes", "short_name": "Arch", "title": "Systems Engineer", "handle": "arch"},
                ],
            }
            rf = home / "roster.json"
            rf.write_text(json.dumps(data), encoding="utf-8")
            cast = roster.load(rf)
            self.assertEqual(cast.keys(), ("lead", "reader", "pliny", "builder", "archimedes"))
            reader_dir = home / "reader"
            reader_dir.mkdir()
            (reader_dir / "agent.toml").write_text("workers = 6\n", encoding="utf-8")
            store = rt.TaskStore(reader_dir, cast.role("reader"))
            self.assertEqual(store.worker_limit(), 6)

    def test_executable_skill_helper_script_synthesis_and_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "engineer"
            (root / "skills" / "quant").mkdir(parents=True)
            (root / "skills" / "quant" / "SKILL.md").write_text("---\nname: quant\nversion: \"1.0.0\"\n---\nUse scripts.\n", encoding="utf-8")
            rec_db = conversation_recall.ConversationRecall(root)
            msg_id = rec_db.note(1, "apply it, no trial needed", "telegram")
            helper_path = root / "skills" / "quant" / "scripts" / "ou_half_life.py"
            code = "def half_life(beta: float) -> float:\n    import math\n    return -math.log(2.0) / beta\n"
            res = learning.record(
                root, 1, "Synthesize reusable OU half-life helper", f"message:{msg_id}",
                helper_path, "", code, task_type="engineering",
                cause={"claim": "No reusable OU helper script existed", "silent_at": "scripts/"},
            )
            learning.approve(root, 1, res["key"], msg_id, "apply it, no trial needed", skip_trial=True)
            self.assertTrue(helper_path.is_file())
            self.assertEqual(helper_path.read_text(encoding="utf-8"), code)


if __name__ == "__main__":
    unittest.main()
