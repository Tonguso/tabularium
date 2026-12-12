"""Acceptance tests for Phase 1 & Phase 2: replay testbed, strict receipt server, step-prefix replay, and comparison."""
from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tabularium import agents, cli
from tabularium.core import policy, roster
from tabularium.delegation import delegation_contract
from tabularium.learning import trials


def _init_agent_dir(base: Path, name: str) -> Path:
    d = base / name
    (d / "task_state" / "background" / "archive").mkdir(parents=True, exist_ok=True)
    (d / "task_state" / "actions").mkdir(parents=True, exist_ok=True)
    (d / "task_state" / "context_archive" / "results").mkdir(parents=True, exist_ok=True)
    (d / "skills" / "talk-like-a-human-being").mkdir(parents=True, exist_ok=True)
    (d / "skills" / "talk-like-a-human-being" / "runtime-core.md").write_text("Speak plainly.\n", encoding="utf-8")
    (d / "SKILL.md").write_text("# Agent Identity\n\n## Lessons\n- Existing lesson.\n", encoding="utf-8")
    (d / "memory.md").write_text("# Memory\n", encoding="utf-8")
    return d


def _seed_synthetic_history(agent_dir: Path, chat_id: int = 777) -> None:
    bg_root = agent_dir / "task_state" / "background"
    # Initialize background TaskStore tables via TaskStore
    from tabularium.records.background_runtime import TaskStore

    role = roster.role(agent_dir.name)
    store = TaskStore(agent_dir, role)

    t0 = 1796800000.0
    # Archived tool output file for resolution test
    archived_blob = agent_dir / "task_state" / "context_archive" / "results" / "full_read.txt"
    archived_blob.write_text("FULL_ARCHIVED_CONTENT_0123456789", encoding="utf-8")
    missing_blob = agent_dir / "task_state" / "context_archive" / "results" / "missing_read.txt"

    # Background task 101: live directory on disk
    f101 = bg_root / "101"
    (f101 / "task_state" / "actions").mkdir(parents=True, exist_ok=True)
    (f101 / "context.json").write_text(
        json.dumps({"request": "Audit index rebalance figures", "context": "Q4 rebalance"}),
        encoding="utf-8",
    )
    (f101 / "result.txt").write_text("Rebalance verified: 12 constituents.", encoding="utf-8")
    (f101 / f"conversation_{chat_id}.json").write_text(
        json.dumps([{"role": "assistant", "content": "Rebalance verified: 12 constituents."}]),
        encoding="utf-8",
    )
    (f101 / "task_state" / "claude_system_prompt.txt").write_text("SYSTEM_PROMPT_101", encoding="utf-8")
    (f101 / "task_state" / "routing_state.json").write_text(
        json.dumps({"route": {"kind": "anthropic_subscription", "model": "claude-sonnet-4-6"}}),
        encoding="utf-8",
    )
    (f101 / "task_state" / "actions" / "1796800001000000000.json").write_text(
        json.dumps(
            {
                "tool": "read_file",
                "inputs": {"path": str(agent_dir / "notes.txt")},
                "status": "finished",
                "result": f"Preview...\n[Archived tool output: {archived_blob}]",
            }
        ),
        encoding="utf-8",
    )
    (f101 / "task_state" / "actions" / "1796800002000000000.json").write_text(
        json.dumps(
            {
                "tool": "read_file",
                "inputs": {"path": str(agent_dir / "gone.txt")},
                "status": "finished",
                "result": f"Truncated...\n[Archived tool output: {missing_blob}]",
            }
        ),
        encoding="utf-8",
    )

    # Background task 102: zipped under background/archive/102.zip ONLY (no live directory)
    zip_path = bg_root / "archive" / "102.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("context.json", json.dumps({"request": "Build Python parser", "context": "stdlib only"}))
        zf.writestr("result.txt", "Parser built and tested.")
        zf.writestr("task_state/claude_system_prompt.txt", "SYSTEM_PROMPT_102")
        zf.writestr(
            "task_state/routing_state.json",
            json.dumps({"route": {"kind": "openai_subscription", "model": "gpt-5.4"}}),
        )
        zf.writestr(
            "task_state/actions/1796800101000000000.json",
            json.dumps(
                {
                    "tool": "read_file",
                    "inputs": {"path": str(agent_dir / "spec.md")},
                    "status": "finished",
                    "result": "SPEC_BODY_TEXT",
                }
            ),
        )
    zip_path.write_bytes(buf.getvalue())

    with store.db() as db:
        db.execute(
            "INSERT INTO tasks(id, chat, request, status, created, updated, release) VALUES (?,?,?,?,?,?,?)",
            (101, chat_id, "Audit index rebalance figures", "finished", t0, t0 + 20, "abc111"),
        )
        db.execute(
            "INSERT INTO tasks(id, chat, request, status, created, updated, release) VALUES (?,?,?,?,?,?,?)",
            (102, chat_id, "Build Python parser", "finished", t0 + 100, t0 + 140, "abc222"),
        )
        db.execute(
            "INSERT INTO scorecard(request_id, task, agent, task_type, items_total, items_met, critical_total, critical_met, reworks, created, accepted) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("req-101", 101, "cal", "research", 2, 2, 1, 1, 0, t0 + 2, t0 + 15),
        )
        db.execute(
            "INSERT INTO delegations(task, request_id, agent, purpose, source, status, created, updated) VALUES (?,?,?,?,?,?,?,?)",
            (101, "req-101", "cal", "verify", "bg", "read", t0 + 2, t0 + 15),
        )
        db.execute(
            "INSERT INTO requirements(task, request, items) VALUES (?,?,?)",
            (
                101,
                "",
                json.dumps([{"id": 1, "item": "Count", "check": "text", "critical": True, "status": "passed"}]),
            ),
        )

    # Foreground job 55 + follow-up owner correction job 56
    from tabularium.core.agent_runtime import DurableInbox
    from tabularium.records.outbox import Outbox

    inbox = DurableInbox(agent_dir, lambda *a: None)
    inbox.close()
    outbox = Outbox(agent_dir, lambda: None)
    if hasattr(outbox, "close"):
        outbox.close()
    with closing(sqlite3.connect(agent_dir / "task_state" / "inbox.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO jobs(id, chat, message, handler, payload, status, created) VALUES (?,?,?,?,?,?,?)",
            (55, chat_id, 9001, "text", json.dumps({"text": "Check ticker NVDA weight"}), "done", t0 + 200),
        )
        db.execute(
            "INSERT INTO jobs(id, chat, message, handler, payload, status, created) VALUES (?,?,?,?,?,?,?)",
            (
                56,
                chat_id,
                9002,
                "text",
                json.dumps({"text": "Wrong, you used stale shares", "reply_to_message": {"message_id": 9101}}),
                "done",
                t0 + 240,
            ),
        )
        db.execute(
            "INSERT INTO usage_events(job, created, kind, provider, model, billing, role, metrics) VALUES (?,?,?,?,?,?,?,?)",
            (
                56,
                t0 + 241,
                "correction",
                "anthropic",
                "claude-sonnet-4-6",
                "subscription",
                "primary",
                json.dumps({"details": {"message_id": 9002}}),
            ),
        )
    with closing(sqlite3.connect(agent_dir / "task_state" / "outbox.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO outbox(chat, text, original, first, status, created, sent, message_id, job) VALUES (?,?,?,?,?,?,?,?,?)",
            (chat_id, "NVDA weight is 4.1%", "NVDA weight is 4.1%", 1, "sent", t0 + 210, t0 + 211, 9101, 55),
        )
    (agent_dir / "task_state" / "actions" / "1796800205000000000.json").write_text(
        json.dumps(
            {
                "job": 55,
                "tool": "read_file",
                "inputs": {"path": str(agent_dir / "weights.csv")},
                "status": "finished",
                "result": "NVDA,0.041\n",
            }
        ),
        encoding="utf-8",
    )
    del outbox


class ReplayTestbedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.coord_name = roster.role_of("coordinator").name
        self.agent_dir = _init_agent_dir(self.base, self.coord_name)
        self._prev_probe = os.environ.get("TABULARIUM_PROBE_DIR")

    def tearDown(self):
        import gc
        gc.collect()
        if self._prev_probe is None:
            os.environ.pop("TABULARIUM_PROBE_DIR", None)
        else:
            os.environ["TABULARIUM_PROBE_DIR"] = self._prev_probe
        self.tmp.cleanup()

    def _build_probe_app(self, agent_dir: Path, name: str):
        probe_dir = self.base / f"probe_{name}_{time.time_ns()}"
        (probe_dir / "task_state").mkdir(parents=True, exist_ok=True)
        os.environ["TABULARIUM_PROBE_DIR"] = str(probe_dir)
        return agents.build(agent_dir, name)

    # 1.1 Episode extraction across live bg, zipped bg, foreground, archive marker resolution, and record labels
    def test_extract_background_zip_foreground_and_archive_markers(self):
        from tabularium.learning import replay

        _seed_synthetic_history(self.agent_dir)
        episodes = replay.extract(self.agent_dir)
        by_id = {ep["episode_id"]: ep for ep in episodes}
        self.assertEqual(set(by_id), {"bg:101", "bg:102", "fg:55"})

        ep101 = by_id["bg:101"]
        self.assertEqual(ep101["kind"], "background")
        self.assertEqual(ep101["release"], "abc111")
        self.assertEqual(len(ep101["receipts"]), 2)
        self.assertTrue(ep101["receipts"][0]["complete"])
        self.assertEqual(
            replay.read_blob(self.agent_dir, ep101["receipts"][0]["result_sha"]),
            "FULL_ARCHIVED_CONTENT_0123456789",
        )
        self.assertFalse(ep101["receipts"][1]["complete"])
        self.assertTrue(ep101["labels"]["delegation_first_pass"])
        self.assertTrue(ep101["labels"]["completion_items_met"])

        ep102 = by_id["bg:102"]
        self.assertFalse((self.agent_dir / "task_state" / "background" / "102").exists())
        self.assertEqual(replay.read_blob(self.agent_dir, ep102["final_output_sha"]), "Parser built and tested.")

        ep_fg = by_id["fg:55"]
        self.assertEqual(ep_fg["kind"], "foreground")
        self.assertTrue(ep_fg["labels"]["owner_correction"])

        # Re-extracting is idempotent (immutable JSONL lines, no duplicates)
        again = replay.extract(self.agent_dir)
        self.assertEqual(len(again), 3)
        loaded = replay.load_episodes(self.agent_dir)
        self.assertEqual(len(loaded), 3)

    # 1.2 Every registered tool across all roles and providers has a SIDE_EFFECT class
    def test_side_effect_covers_every_registered_tool(self):
        from tabularium.learning import replay

        cast = roster.current()
        seen = set()
        for role_spec in cast.agents:
            d = _init_agent_dir(self.base, f"slot_{role_spec.name}")
            app = self._build_probe_app(d, role_spec.name)
            app.EMAIL_AVAILABLE = True
            app.PLAYWRIGHT_AVAILABLE = True
            for provider in ("anthropic", "openai"):
                tools = app._all_tools(provider) + app.get_tools(provider)
                replay.verify_tool_classifications(tools)
                for t in tools:
                    name = (t.get("function") or t)["name"]
                    seen.add(name)
                    self.assertIn(replay.SIDE_EFFECT[name], ("read", "write_local", "external", "shell"))
        self.assertGreaterEqual(len(seen), 48)
        with self.assertRaises(KeyError):
            replay.verify_tool_classifications([{"name": "brand_new_unclassified_tool"}])

    # 1.3 Strict receipt matching, canonicalization, read_file slicing, and no positional fallback
    def test_strict_receipt_server_canonicalization_and_divergence(self):
        from tabularium.learning import replay

        app = self._build_probe_app(self.agent_dir, self.coord_name)
        target_path = self.agent_dir / "sub" / ".." / "Report.TXT"
        canonical_target = str((self.agent_dir / "report.txt").resolve())
        receipts = [
            {
                "seq": 0,
                "tool": "read_file",
                "inputs": {"path": canonical_target},
                "status": "finished",
                "result": "0123456789ABCDEFGHIJ",
                "complete": True,
            },
            {
                "seq": 1,
                "tool": "web_search",
                "inputs": {"query": "alpha beta"},
                "status": "finished",
                "result": "SEARCH_HIT_1",
                "complete": True,
            },
        ]
        server = replay.ReplayReceiptServer(
            receipts,
            scratch_dir=self.base / "scratch_strict",
            tool_schemas=app._all_tools("anthropic"),
        )
        with app.rehearsal(("read_file", "web_search", "execute_command"), strict_server=server):
            # Different path casing, .. segment, and sub-range offset/limit on complete receipt succeeds
            sliced = app._execute_tool_unguarded(
                "read_file", {"path": str(target_path), "offset": 4, "limit": 6}
            )
            self.assertEqual(sliced, "456789")
            # Unmatched web_search input must diverge immediately, NEVER fall back positionally to SEARCH_HIT_1!
            with self.assertRaises(replay.ReplayDiverged) as ctx:
                app._execute_tool_unguarded("web_search", {"query": "different query"})
            self.assertEqual(ctx.exception.tool, "web_search")

    # 1.4 Replay isolation: scratch write_local, zero live mutations, zero external calls
    def test_replay_isolation_scratch_writes_and_no_external_side_effects(self):
        from tabularium.learning import replay

        _seed_synthetic_history(self.agent_dir)
        episodes = replay.extract(self.agent_dir)
        ep = next(e for e in episodes if e["episode_id"] == "bg:101")

        def snapshot_hashes(root: Path) -> dict[str, str]:
            out = {}
            for p in sorted(root.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                if rel.startswith("task_state/replay/"):
                    continue
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
            return out

        def db_counts(root: Path) -> tuple[int, int, int]:
            in_uri = f"file:{(root / 'task_state' / 'inbox.sqlite3').as_posix()}?mode=ro"
            out_uri = f"file:{(root / 'task_state' / 'outbox.sqlite3').as_posix()}?mode=ro"
            with closing(sqlite3.connect(in_uri, uri=True)) as db:
                j = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
                u = db.execute("SELECT count(*) FROM usage_events").fetchone()[0]
            with closing(sqlite3.connect(out_uri, uri=True)) as db:
                o = db.execute("SELECT count(*) FROM outbox").fetchone()[0]
            return j, u, o

        before_counts = db_counts(self.agent_dir)
        before_files = snapshot_hashes(self.agent_dir)
        external_spy = mock.MagicMock()

        # Runner executes a write_local then reads back its scratch file, then tries an unmatched external call
        def scripted_driver(episode, arm, server, scratch_dir):
            out_file = str(self.agent_dir / "draft_out.txt")
            server.handle("write_file", {"path": out_file, "content": f"hello-{arm['arm']}"})
            read_back = server.handle("read_file", {"path": out_file})
            self.assertEqual(read_back, f"hello-{arm['arm']}")
            return {
                "status": "finished",
                "steps": 2,
                "tool_calls": {"write_local": 1, "read": 1},
                "tokens_in": 100,
                "tokens_out": 40,
                "final_output": read_back,
                "refusals": 0,
            }

        with mock.patch("tabularium.core.agent_app.AgentApp.send_message", external_spy):
            run_rec = replay.run(
                self.agent_dir,
                [ep],
                [{"arm": "baseline"}, {"arm": "candidate"}],
                repetitions=1,
                driver=scripted_driver,
            )

        self.assertEqual(before_files, snapshot_hashes(self.agent_dir))
        self.assertEqual(before_counts, db_counts(self.agent_dir))
        external_spy.assert_not_called()
        self.assertFalse((self.agent_dir / "draft_out.txt").exists())
        self.assertEqual(len(run_rec["outcomes"]), 2)

    # 1.5 Overrides for delegate cards, brief guidance, and skill files
    def test_overrides_cover_delegation_cards_and_brief_guidance(self):
        card_live = delegation_contract.CARDS / "vit.json"
        card_frozen = self.base / "frozen_vit.json"
        card_frozen.write_text(json.dumps({"writable_paths": ["D:\\FrozenOnly"]}), encoding="utf-8")

        briefs_dir = self.base / "briefs"
        briefs_dir.mkdir(parents=True, exist_ok=True)
        live_lessons = briefs_dir / "lessons.md"
        live_lessons.write_text("# Brief lessons\n\n- 2026-12-01 vit req-1 (unmet items [1]): live pitfall alpha\n", encoding="utf-8")
        frozen_lessons = self.base / "frozen_lessons.md"
        frozen_lessons.write_text("# Brief lessons\n\n- 2026-12-01 vit req-1 (unmet items [1]): frozen pitfall omega\n", encoding="utf-8")

        with trials.override_map({card_live: card_frozen, live_lessons: frozen_lessons}):
            card = delegation_contract.load_card("vit")
            self.assertEqual(card.get("writable_paths"), ["D:\\FrozenOnly"])
            guidance = delegation_contract.retrieve_brief_guidance("vit", "engineering", "pitfall", briefs_dir=briefs_dir)
            self.assertIn("frozen pitfall omega", guidance)
            self.assertNotIn("live pitfall alpha", guidance)

    # Owner Improvement #2: Step-prefix (decision-point) replay when Step-0 rollout diverges on an extra read
    def test_step_prefix_decision_point_replay(self):
        from tabularium.learning import replay

        ep = {
            "episode_id": "bg:700",
            "kind": "background",
            "agent": self.coord_name,
            "chat": 777,
            "created": 1796800500.0,
            "task_type": "engineering",
            "request": "Update config parser",
            "context": "",
            "receipts": [
                {"seq": 0, "tool": "read_file", "inputs": {"path": "D:\\a.py"}, "status": "finished", "result": "A_CODE", "complete": True},
                {"seq": 1, "tool": "read_file", "inputs": {"path": "D:\\b.py"}, "status": "finished", "result": "B_CODE", "complete": True},
                {"seq": 2, "tool": "write_file", "inputs": {"path": "D:\\out.py", "content": "OLD"}, "status": "finished", "result": "ok", "complete": True},
            ],
        }

        # From step 0, candidate checks an unrecorded file D:\extra.py -> diverges at step 0
        def step0_driver(episode, arm, server, scratch_dir):
            if arm["arm"] == "candidate":
                server.handle("read_file", {"path": "D:\\extra.py"})
            server.handle("read_file", {"path": "D:\\a.py"})
            return {"status": "finished", "steps": 1, "final_output": "ok"}

        full_run = replay.run(self.agent_dir, [ep], [{"arm": "baseline"}, {"arm": "candidate"}], repetitions=1, driver=step0_driver)
        by_arm = {o["arm"]: o for o in full_run["outcomes"]}
        self.assertEqual(by_arm["baseline"]["status"], "finished")
        self.assertEqual(by_arm["candidate"]["status"], "diverged")

        # Step-prefix replay feeds recorded prefix [0, 1] and evaluates decision at step 2
        def prefix_decision_driver(episode, arm, prefix_receipts, server, scratch_dir):
            self.assertEqual(len(prefix_receipts), 2)
            content = "FIXED_NEW" if arm["arm"] == "candidate" else "OLD"
            return {"status": "finished", "steps": 1, "final_output": content}

        prefix_run = replay.run_step_prefix(
            self.agent_dir,
            [ep],
            [{"arm": "baseline"}, {"arm": "candidate"}],
            decision_step=2,
            repetitions=1,
            driver=prefix_decision_driver,
        )
        p_by_arm = {o["arm"]: o for o in prefix_run["outcomes"]}
        self.assertEqual(p_by_arm["candidate"]["status"], "finished")
        self.assertEqual(
            replay.read_blob(self.agent_dir, p_by_arm["candidate"]["final_output_sha"]),
            "FIXED_NEW",
        )

    # 1.7 Concurrency respects the 8-worker cap
    def test_concurrency_respects_worker_cap(self):
        from tabularium.learning import replay

        episodes = [
            {"episode_id": f"bg:{i}", "kind": "background", "agent": self.coord_name, "chat": 1, "created": 1.0, "task_type": "other", "request": "r", "context": "", "receipts": []}
            for i in range(20)
        ]
        lock = threading.Lock()
        active = 0
        peak = 0

        def slow_driver(episode, arm, server, scratch_dir):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return {"status": "finished", "steps": 1, "final_output": "done"}

        replay.run(self.agent_dir, episodes, [{"arm": "baseline"}], repetitions=1, workers=24, driver=slow_driver)
        self.assertLessEqual(peak, 8)

    # 2.1 Paired deltas use paired_bootstrap_ci against A/A noise floor
    def test_paired_bootstrap_deltas_and_aa_noise_floor(self):
        from tabularium.learning import replay

        identical_outcomes = []
        shifted_outcomes = []
        for i in range(8):
            eid = f"bg:{i}"
            identical_outcomes.append({"episode_id": eid, "arm": "baseline", "repetition": 1, "status": "finished", "steps": 4, "tokens_in": 100, "tokens_out": 50, "refusals": 0})
            identical_outcomes.append({"episode_id": eid, "arm": "candidate", "repetition": 1, "status": "finished", "steps": 4, "tokens_in": 100, "tokens_out": 50, "refusals": 0})
            shifted_outcomes.append({"episode_id": eid, "arm": "baseline", "repetition": 1, "status": "finished", "steps": 4, "tokens_in": 100, "tokens_out": 50, "refusals": 0})
            shifted_outcomes.append({"episode_id": eid, "arm": "candidate", "repetition": 1, "status": "finished", "steps": 7, "tokens_in": 100, "tokens_out": 50, "refusals": 0})

        aa_floor = replay.aa_noise_floor(identical_outcomes, arm_a="baseline", arm_b="candidate")
        same_cmp = replay.compare_arms(identical_outcomes, aa_floor=aa_floor)
        self.assertFalse(same_cmp["metrics"]["steps"]["significant"])

        diff_cmp = replay.compare_arms(shifted_outcomes, aa_floor=aa_floor)
        self.assertAlmostEqual(diff_cmp["metrics"]["steps"]["mean_delta"], 3.0)
        self.assertTrue(diff_cmp["metrics"]["steps"]["significant"])

    # 2.2 Judge randomization, blinding, strict schema (properties == required), cross-provider, and calibration
    def test_blinded_cross_provider_judge_and_calibration(self):
        from tabularium.learning import replay

        schema = replay.PAIRWISE_SCHEMA
        self.assertEqual(set(schema["properties"].keys()), set(schema["required"]))
        self.assertIs(schema["additionalProperties"], False)

        self.assertEqual(replay.select_judge_provider("anthropic"), "openai")
        self.assertEqual(replay.select_judge_provider("openai"), "anthropic")
        with self.assertRaises(ValueError):
            replay.verify_cross_provider("anthropic", "anthropic")

        prompts_seen = []

        def fake_judge(prompt: str, judge_schema: dict) -> str:
            prompts_seen.append(prompt)
            self.assertEqual(judge_schema, replay.PAIRWISE_SCHEMA)
            lowered = prompt.lower()
            self.assertNotIn("baseline", lowered)
            self.assertNotIn("candidate", lowered)
            payload = json.loads(prompt)
            winner = "A" if "GOOD_ANSWER" in payload["output_a"] else "B"
            return json.dumps({"better": winner, "reason": "accurate", "evidence_a": "a", "evidence_b": "b"})

        orders = set()
        for seed in range(10):
            verdict = replay.judge_pair(
                request="Compute NVDA weight",
                context="",
                baseline_output="STALE_ANSWER",
                candidate_output="GOOD_ANSWER",
                arm_provider="anthropic",
                judge_provider="openai",
                judge_fn=fake_judge,
                seed=seed,
            )
            orders.add(verdict["order"])
            self.assertEqual(verdict["winner"], "candidate")
        self.assertEqual(orders, {("baseline", "candidate"), ("candidate", "baseline")})

        # Calibration check against owner_correction pairs
        cal_pairs = [
            {"request": f"q{i}", "corrected_output": "STALE_ANSWER", "accepted_output": "GOOD_ANSWER"}
            for i in range(5)
        ]
        cal = replay.calibrate_judge(cal_pairs, arm_provider="anthropic", judge_provider="openai", judge_fn=fake_judge)
        self.assertEqual(cal["agreement"], 1.0)
        self.assertTrue(cal["calibrated"])

    # 2.3 Report lists diverged episodes with first missing call, dashboard surfaces summary, CLI works
    def test_report_and_dashboard_replay_panel(self):
        from tabularium.dashboard import server
        from tabularium.learning import replay

        _seed_synthetic_history(self.agent_dir)
        episodes = replay.extract(self.agent_dir)

        def mixed_driver(episode, arm, server_obj, scratch_dir):
            if episode["episode_id"] == "bg:102" and arm["arm"] == "candidate":
                server_obj.handle("execute_command", {"command": "Get-ChildItem D:\\unrecorded"})
            return {"status": "finished", "steps": 2, "tokens_in": 50, "tokens_out": 20, "final_output": "ok"}

        run_rec = replay.run(
            self.agent_dir,
            episodes,
            [{"arm": "baseline"}, {"arm": "candidate"}],
            repetitions=1,
            driver=mixed_driver,
        )
        report_info = replay.write_report(self.agent_dir, run_rec["run_id"])
        report_md = Path(report_info["report_path"]).read_text(encoding="utf-8")
        self.assertIn("bg:102", report_md)
        self.assertIn("execute_command", report_md)

        latest = replay.latest_summary(self.agent_dir)
        self.assertIsNotNone(latest)
        self.assertEqual(len(latest["not_evaluable"]), 1)
        self.assertEqual(latest["not_evaluable"][0]["episode_id"], "bg:102")
        self.assertEqual(latest["not_evaluable"][0]["missing"]["tool"], "execute_command")


class ReplayCollectsOnlyFromRolesThatLearnTests(unittest.TestCase):
    """A role that does not learn keeps its conversations to itself: no entry point copies or replays them."""

    def test_private_role_is_refused_at_every_entry(self):
        from tabularium.learning import replay
        private = roster.role_of("private").name
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / private / "task_state").mkdir(parents=True)
            with self.assertRaises(ValueError):
                replay.extract(home / private)
            for sub in ("extract", "run", "report"):
                with self.assertRaises(ValueError):
                    replay.cli_main(home, [sub, private])
            self.assertFalse((home / private / "task_state" / "replay").exists())


if __name__ == "__main__":
    unittest.main()
