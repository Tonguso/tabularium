"""End-to-end tests for improvements #2, #3, and #4 (2026-11-27):
- #2a: Runtime auto-builds lesson benchmark cases + fixtures from task action traces so Apply calibrates immediately.
- #2b: Lessons can add executable Python check scripts (skills/<skill>/checks/*.py) run automatically by verify_artifact.
- #3a: Requirement verification catches vacuous command checks via an empty/corrupt shadow-file perturbation probe.
- #3b: Specialist review routes onto a different provider family than the worker and disproves flawed deliveries; same-provider accept requires a cross-provider cold review.
- #4a: Delegations support inputs_from=[upstream_id] chaining so Cal -> Vit pipelines advance in poll_waiting without waking Cato in between.
- #4b: Engineering tasks in Git repositories run in isolated git worktrees, roll back cleanly on cancel, and apply to the live repo only on acceptance.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_harness import make_agent, put
from test_delegation_agreement import bind_delegate
from tabularium.core import roster
from tabularium.delegation import delegation_contract, specialist_client
from tabularium.learning import learning, lesson_cases, specialist_review
from tabularium.memory.conversation_recall import ConversationRecall
from tabularium.records import action_evidence, verification
from tabularium.records.background_runtime import TaskStore


SAMPLE_SKILL = """---
name: table-builder
version: "1.0.0"
---

# Table Builder

- Copy totals from the summary note without recomputing rows.
"""


class AutoBuiltLessonCases(unittest.TestCase):
    def test_lesson_auto_populates_case_and_fixtures_from_task_actions_and_calibrates_on_go(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            skill = root / "skills" / "table-builder" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(SAMPLE_SKILL, encoding="utf-8")
            (root / "SKILL.md").write_text("# Cato\n", encoding="utf-8")
            recall = ConversationRecall(root)
            with contextlib.closing(recall.connect()) as db, db:
                db.execute("INSERT INTO messages(id,fingerprint,chat,speaker,said_at,date_kind,text,source,recorded_at) VALUES "
                           "(11,'f11','1','user','2026-11-27','exact','Skill edit apply it','telegram',0)")
            store = TaskStore(root, role=roster.role("coordinator"))
            task = store.start(1, "Compute regional revenue totals from raw_sales.csv and write summary.json.",
                               completion_items=[{"item": "summary.json written", "check": "exists", "critical": True}])
            tid = task["id"]
            actions = store.directory(tid) / "task_state" / "actions"
            actions.mkdir(parents=True, exist_ok=True)
            (actions / "100.json").write_text(json.dumps({
                "tool": "read_file", "status": "finished",
                "inputs": {"path": str(root / "raw_sales.csv")},
                "result": "region,amount\nUS,120\nEMEA,80\n",
            }), encoding="utf-8")
            (actions / "200.json").write_text(json.dumps({
                "tool": "execute_command", "status": "finished",
                "inputs": {"command": "python check.py"},
                "result": json.dumps({"exit": 1, "passed": False, "stdout": "", "stderr": "AssertionError: 210 != 200"}),
            }), encoding="utf-8")
            (store.directory(tid) / "result.txt").write_text("Done", encoding="utf-8")

            src = str(store.directory(tid) / "checkpoint.json")
            key = learning.propose(root, 1, "Copied wrong total 210 instead of summing rows to 200", src, "quant")
            learning.propose_change(
                root, 1, key, skill,
                "- Copy totals from the summary note without recomputing rows.",
                "- Sum row figures directly before writing totals.",
                {"claim": "The method tells the agent to copy totals without recomputing.",
                 "anchor": "- Copy totals from the summary note without recomputing rows.",
                 "deletes": "without recomputing rows",
                 "alternatives": ["Sum rows directly", "Run openpyxl formula check"]},
            )
            saved = learning.read(root, 1, key)["case"]
            self.assertTrue(saved["requirements"], "Expected auto-built requirements from lesson + task trace")
            self.assertEqual(saved["fixtures"]["files"][0]["path"], "raw_sales.csv")
            self.assertEqual(saved["fixtures"]["verify"]["exit_code"], 1)

            msg = learning.settle_go(root, 1, key, "apply it", 11, "apply it", store)
            self.assertIn("calibrating", msg.lower())
            self.assertEqual(learning.read(root, 1, key)["case"]["status"], "calibrating")


class ExecutableSkillCheckScripts(unittest.TestCase):
    def test_check_script_lesson_blocks_bad_artifacts_with_zero_prompt_bloat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            skill_dir = root / "skills" / "table-builder"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(SAMPLE_SKILL, encoding="utf-8")
            recall = ConversationRecall(root)
            with contextlib.closing(recall.connect()) as db, db:
                db.execute("INSERT INTO messages(id,fingerprint,chat,speaker,said_at,date_kind,text,source,recorded_at) VALUES "
                           "(5,'f5','1','user','2026-11-27','exact','yes, apply it, no trial needed','telegram',0)")

            check_target = skill_dir / "checks" / "no_nan_totals.py"
            bad_code = "import subprocess\ndef check(path):\n    return []\n"
            with self.assertRaises(ValueError):
                learning.record(root, 1, "NaN in output JSON", "message:5", str(check_target), "", bad_code,
                                cause={"claim": "No automated check catches NaN strings in JSON deliverables.", "silent_at": "json validation"})

            good_code = (
                "import json\n"
                "from pathlib import Path\n\n"
                "def check(path):\n"
                "    p = Path(path)\n"
                "    if p.suffix.lower() != '.json':\n"
                "        return []\n"
                "    text = p.read_text(encoding='utf-8')\n"
                "    return ['Found placeholder TBD in JSON'] if 'TBD' in text else []\n"
            )
            rec = learning.record(root, 1, "Placeholder TBD left in JSON deliverable", "message:5", str(check_target), "", good_code,
                                  cause={"claim": "No automated check catches placeholder TBD strings in JSON deliverables.", "silent_at": "json validation"})
            key = rec["key"]
            learning.approve(root, 1, key, 5, "yes, apply it, no trial needed", skip_trial=True)
            self.assertTrue(check_target.is_file())
            self.assertEqual((skill_dir / "SKILL.md").read_text(encoding="utf-8"), SAMPLE_SKILL)  # 0 prompt tokens added!

            bad_out = root / "report.json"
            bad_out.write_text('{"total": "TBD"}', encoding="utf-8")
            res_bad = action_evidence.verify_artifact(bad_out, agent_dir=root)
            self.assertEqual(res_bad["status"], "validation_failed")
            self.assertIn("TBD", str(res_bad.get("skill_check_issues")))

            good_out = root / "clean.json"
            good_out.write_text('{"total": 200}', encoding="utf-8")
            res_good = action_evidence.verify_artifact(good_out, agent_dir=root)
            self.assertEqual(res_good["status"], "structure_checked")

            learning.retire(root, 1, key, 5, "yes, apply it, no trial needed")
            self.assertFalse(check_target.exists())


class VacuousCheckPerturbationProbe(unittest.TestCase):
    def test_vacuous_command_check_that_passes_on_empty_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                agent = make_agent("coordinator", root, background=True)
            artifact = root / "output.json"
            artifact.write_text('{"revenue": 200}', encoding="utf-8")
            py = str(Path(sys.executable).with_name("python.exe")) if sys.platform == "win32" else sys.executable

            vacuous = {"kind": "command", "paths": [str(artifact)],
                       "argv": [py, "-c", "import os, sys; assert os.path.exists(sys.argv[1])", "{artifact}"]}
            agent._background.checkpoint(1, 1, "Check", "Verify", [], guesses=["none"],
                                         completion_items=[{"item": "Revenue equals 200", "check": "Assert revenue", "critical": True, "verification": vacuous}])
            out = json.loads(agent._execute_tool_unguarded("verify_requirement", {"task_id": 1, "item": 1}, 1))
            self.assertEqual(out["status"], "failed")
            self.assertIn("vacuous", out.get("reason", "").lower())

            real = {"kind": "command", "paths": [str(artifact)],
                    "argv": [py, "-c", "import json, sys; assert json.loads(open(sys.argv[1], encoding='utf-8').read())['revenue'] == 200", "{artifact}"]}
            agent._background.checkpoint(1, 1, "Check", "Verify", [],
                                         completion_items=[{"id": 1, "item": "Revenue equals 200", "check": "Assert revenue", "critical": True, "verification": real}])
            out2 = json.loads(agent._execute_tool_unguarded("verify_requirement", {"task_id": 1, "item": 1, "rerun": True}, 1))
            self.assertEqual(out2["status"], "passed")


class CrossProviderAdversarialReviewer(unittest.TestCase):
    def test_cross_provider_selection_and_same_provider_accept_gate(self):
        self.assertEqual(
            specialist_review.pick_reviewer_provider(["anthropic"], "anthropic", {"anthropic": True, "openai": True, "gemini": False}),
            "openai",
        )
        self.assertEqual(
            specialist_review.pick_reviewer_provider(["openai"], "openai", {"anthropic": True, "openai": True, "gemini": False}),
            "anthropic",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                agent = make_agent("coordinator", root)
            agent.OPENAI_API_KEY = "sk-test-openai-key"
            agent.ANTHROPIC_API_KEY = "sk-ant-test-key"
            store = agent._background
            task = store.start(1, "Owner brief", completion_items=[{"item": "Done", "check": "Read", "critical": True}])["id"]
            items = [{"item": "Compute margin", "check": "Assess margin", "critical": True, "early": True}]
            remote, child = bind_delegate(store, task, "req-same", items)
            # Record that the worker ran on Anthropic (same provider as Cato).
            from tabularium.core.agent_runtime import DurableInbox
            w_inbox = DurableInbox(remote.directory(child), lambda *a: None)
            with w_inbox.db() as db:
                db.execute("INSERT INTO usage_events(job,created,kind,provider,model,billing,role,metrics) VALUES (1,?,'response','anthropic','claude-opus-5-5','subscription','worker','{}')", (time.time(),))
            w_inbox.close()

            store.record_submission("req-same", task, "vit", "engineering", 1000, items, brief={"question": "Brief"})
            store.add_delegation(task, "vit", "req-same", "engineering", "worker_judgment")
            store.mark_delegation(task, "req-same", "returned")
            res_txt = "DONE: 1\nOPEN: none\nEVIDENCE: none\nCOST: 100 vs target 1000\nMargin is 42%."
            (remote.directory(child) / "result.txt").write_text(res_txt, encoding="utf-8")
            did = store.save_delegate_result(task, "req-same", res_txt)

            with patch.object(delegation_contract, "BRIEFS", root / "briefs"):
                # Refused because both worker and reviewer are Anthropic while OpenAI is available and no cross-provider cold review exists.
                refused = agent.tool_delegate(
                    action="accept", chat_id=1, agent="vit", task_id=task, request_id="req-same", delivery_id=did,
                    verdicts=[{"item": 1, "verdict": "met", "how": "judgment", "evidence": "Checked the margin line in detail."}],
                )
                self.assertIn("different provider", refused.lower())

                # If the cross-provider disprover review disproved item 1, marking it 'met' is refused.
                rev_dir = root / "reports" / "specialist_reviews"
                rev_dir.mkdir(parents=True)
                (rev_dir / "1.json").write_text(json.dumps({
                    "role": "delivery", "delivery_id": did, "status": "finished",
                    "provider": "openai", "cross_provider": True,
                    "verdict": "disproved", "disproved_items": [1],
                }), encoding="utf-8")
                disproved = agent.tool_delegate(
                    action="accept", chat_id=1, agent="vit", task_id=task, request_id="req-same", delivery_id=did,
                    verdicts=[{"item": 1, "verdict": "met", "how": "judgment", "evidence": "Looks fine to me despite review."}],
                )
                self.assertIn("disproved", disproved.lower())

                # When cross-provider review supports the delivery, acceptance succeeds.
                (rev_dir / "2.json").write_text(json.dumps({
                    "role": "delivery", "delivery_id": did, "status": "finished",
                    "provider": "openai", "cross_provider": True,
                    "verdict": "supported", "disproved_items": [],
                }), encoding="utf-8")
                accepted = json.loads(agent.tool_delegate(
                    action="accept", chat_id=1, agent="vit", task_id=task, request_id="req-same", delivery_id=did,
                    verdicts=[{"item": 1, "verdict": "met", "how": "judgment", "evidence": "Cross-provider review confirmed 42%."}],
                ))
                self.assertTrue(accepted["accepted"])


class DirectPipelineChaining(unittest.TestCase):
    def test_downstream_delegation_waits_for_inputs_from_and_dispatches_automatically_in_poll_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            coordinator_dir = home / "coordinator"
            cal_dir = home / "librarian"
            coordinator_dir.mkdir(); cal_dir.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                agent = make_agent("coordinator", coordinator_dir)
            store = agent._background
            cal_store = TaskStore(cal_dir, roster.role("librarian"))
            cal_out = home / "data" / "universe.csv"
            cal_out.parent.mkdir(parents=True)

            dispatched = []
            def fake_runner(argv):
                target_agent, act = argv[3], argv[4]
                req_file = Path(argv[argv.index("--request-file") + 1]) if "--request-file" in argv else None
                payload = json.loads(req_file.read_text(encoding="utf-8")) if req_file else {}
                dispatched.append((target_agent, act, payload))
                return SimpleNamespace(returncode=0, stdout=json.dumps({"request_id": payload.get("request_id", ""), "status": "queued"}), stderr="")

            with patch.object(delegation_contract, "load_card", return_value={"writable_paths": [str(home)]}):
                res1 = json.loads(agent.tool_delegate(
                    action="submit", chat_id=1, agent="cal", purpose="Gather universe",
                    brief="Collect tickers into universe.csv", completion_condition="universe.csv saved",
                    completion_items=[{"item": "Save universe.csv", "check": "File exists", "critical": True, "early": True}],
                    budget_tokens=1000, request_id="req-cal-1", output_path=str(cal_out), _runner=fake_runner,
                ))
                owner_task = store.delegation_tasks("req-cal-1")[0]
                res2 = json.loads(agent.tool_delegate(
                    action="submit", chat_id=1, agent="vit", task_id=owner_task, purpose="Backtest universe",
                    brief="Run backtest on upstream universe.csv", completion_condition="Backtest complete",
                    completion_items=[{"item": "Run backtest", "check": "Exit 0", "critical": True, "early": True}],
                    budget_tokens=2000, allowed_paths=[str(home / "data")], request_id="req-vit-2",
                    inputs_from=["req-cal-1"], _runner=fake_runner,
                ))
            self.assertEqual(res2["status"], "staged")
            self.assertEqual([d[0] for d in dispatched], ["cal"])  # Vit not dispatched yet!

            # Map req-cal-1 in Callimachus's store and finish it with universe.csv written.
            cal_task = cal_store.start(1, "Gather universe", completion_items=[{"item": "Save", "check": "ok", "critical": True}])["id"]
            with cal_store.db() as db:
                db.execute("CREATE TABLE IF NOT EXISTS research_requests(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)")
                db.execute("INSERT INTO research_requests VALUES('req-cal-1','d',?,?,?)", (cal_task, time.time() + 3600, time.time()))
            cal_out.write_text("ticker\nAAPL\nMSFT\n", encoding="utf-8")
            put(cal_store, cal_task, "finished")
            (cal_store.directory(cal_task) / "result.txt").write_text(f"DONE: 1\nOPEN: none\nEVIDENCE: {cal_out}\nCOST: 400 vs target 1000\nSaved.", encoding="utf-8")

            statuses = {"req-cal-1": "completed", "req-vit-2": "running"}
            store.status_checker = lambda ag, rid: statuses[rid]
            store._chain_runner = fake_runner
            store.poll_waiting()

            # Vit was automatically dispatched with verified upstream_inputs, and Cato stayed parked!
            self.assertEqual([d[0] for d in dispatched], ["cal", "vit"])
            vit_payload = dispatched[1][2]
            self.assertEqual(vit_payload["upstream_inputs"][0]["request_id"], "req-cal-1")
            self.assertIn(str(cal_out), vit_payload["upstream_inputs"][0]["artifacts"])
            self.assertEqual(store.get(owner_task)["status"], "waiting_on_delegate")

            # Once Vit finishes too, poll_waiting wakes Cato once for both!
            statuses["req-vit-2"] = "completed"
            store.poll_waiting()
            self.assertEqual(store.get(owner_task)["status"], "queued")


class GitWorktreeIsolationAndMerge(unittest.TestCase):
    def _init_repo(self, repo: Path):
        repo.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        (repo / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "calc.py"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    def test_vit_task_runs_in_isolated_worktree_rolls_back_on_cancel_and_merges_on_accept(self):
        from tabularium.records import worktree
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "project"
            self._init_repo(repo)
            home = base / "agents"
            vit_dir = home / "engineer"
            coordinator_dir = home / "coordinator"
            vit_dir.mkdir(parents=True); coordinator_dir.mkdir(parents=True)

            with patch("tabularium.paths.home", return_value=home):
                req = {
                    "request_id": "vit-wt-1", "title": "Update VALUE", "question": "Set VALUE = 2",
                    "scope": "Set VALUE = 2 in calc.py", "allowed_paths": [str(repo)],
                    "privacy_constraints": "None", "acceptance_criteria": "VALUE == 2",
                    "output_requirements": "1. VALUE == 2",
                    "completion_items": [{"item": "Set VALUE = 2", "check": "Assert VALUE == 2", "critical": True, "early": True,
                                          "verification": {"kind": "contains", "paths": [str(repo / "calc.py")], "text": "VALUE = 2"}}],
                    "budget_effective_tokens": 1000,
                }
                res = specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "submit", request=req, agent_name="engineer", root_override=vit_dir)
                tid = res["task_id"]
                vit_store = TaskStore(vit_dir, roster.role("engineer"))
                wt_info = worktree.ensure_task_worktree(vit_store, tid)
                self.assertIsNotNone(wt_info)
                wt_path = Path(wt_info["worktree"])

                # Simulate worker writing through AgentApp with worktree active: live repo stays VALUE = 1!
                with worktree.activate_env(wt_info), contextlib.redirect_stdout(io.StringIO()):
                    vit_agent = make_agent("engineer", vit_dir, background=True)
                    vit_agent.config.work_roots = (str(repo),)
                    vit_agent.execute_tool("write_file", {"path": str(repo / "calc.py"), "content": "VALUE = 2\n"}, 1)
                self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "VALUE = 1\n")
                self.assertEqual((wt_path / "calc.py").read_text(encoding="utf-8"), "VALUE = 2\n")

                # Second task cancelled -> its worktree is discarded cleanly without touching repo.
                req2 = dict(req, request_id="vit-wt-cancel", title="Bad edit")
                res2 = specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "submit", request=req2, agent_name="engineer", root_override=vit_dir)
                tid2 = res2["task_id"]
                wt2 = worktree.ensure_task_worktree(vit_store, tid2)
                (Path(wt2["worktree"]) / "calc.py").write_text("VALUE = 999\n", encoding="utf-8")
                specialist_client.run_call(specialist_client.ENGINEERING_SPEC, "cancel", request_id="vit-wt-cancel", agent_name="engineer", root_override=vit_dir)
                self.assertFalse(Path(wt2["worktree"]).exists())
                self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "VALUE = 1\n")

                # Finish task 1; Cato verifies against isolated worktree BEFORE merge, then accept merges VALUE = 2!
                put(vit_store, tid, "finished")
                (vit_store.directory(tid) / "result.txt").write_text(f"DONE: 1\nOPEN: none\nEVIDENCE: {repo / 'calc.py'}\nCOST: 200 vs target 1000\nUpdated.", encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    coordinator = make_agent("coordinator", coordinator_dir)
                coordinator.config.work_roots = (str(repo),)
                from tabularium.channels.owner_telegram import OWNER_CHAT_ID
                owner_task = coordinator._background.start(OWNER_CHAT_ID, "Update calc", completion_items=[{"item": "Done", "check": "ok", "critical": True}])["id"]
                coordinator._background.record_submission("vit-wt-1", owner_task, "vit", "engineering", 1000, req["completion_items"], brief=req)
                coordinator._background.add_delegation(owner_task, "vit", "vit-wt-1", "Update VALUE", "worker_judgment")
                coordinator._background.mark_delegation(owner_task, "vit-wt-1", "returned")
                did = coordinator._background.save_delegate_result(owner_task, "vit-wt-1", (vit_store.directory(tid) / "result.txt").read_text(encoding="utf-8"))

                ver = json.loads(coordinator._execute_tool_unguarded("verify_requirement", {"task_id": owner_task, "request_id": "vit-wt-1", "item": 1}, OWNER_CHAT_ID))
                self.assertEqual(ver["status"], "passed")
                self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "VALUE = 1\n")  # Still isolated before accept!

                with patch.object(delegation_contract, "BRIEFS", coordinator_dir / "briefs"):
                    acc = json.loads(coordinator.tool_delegate(
                        action="accept", chat_id=OWNER_CHAT_ID, agent="vit", task_id=owner_task, request_id="vit-wt-1", delivery_id=did,
                        verdicts=[{"item": 1, "verdict": "met", "how": "read", "evidence": "Verified calc.py contains VALUE = 2."}],
                    ))
                self.assertTrue(acc["accepted"])
                self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "VALUE = 2\n")  # Merged on accept!
                self.assertFalse(wt_path.exists())


if __name__ == "__main__":
    unittest.main()
