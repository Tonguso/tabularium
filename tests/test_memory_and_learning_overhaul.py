"""Regression tests for the 2026-11-28 memory and self-learning overhaul."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from agent_harness import make_agent
from tabularium.core.outcome import Refused
from tabularium.core.reply_envelope import Reply
from tabularium.delegation import delegation_contract as dc
from tabularium.learning import corrections, dockets, learning, regression
from tabularium.memory import fact_extractor, memory_context, memory_exam, work_facts
from tabularium.records import lifecycle


class MemoryAndLearningOverhaulTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.coordinator_dir = self.workspace / "coordinator"
        self.cal_dir = self.workspace / "librarian"
        self.vit_dir = self.workspace / "engineer"
        self.priv_dir = self.workspace / "private"
        for d in (self.coordinator_dir, self.cal_dir, self.vit_dir, self.priv_dir):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_decisions_and_preferences_both_visible_in_current_context(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        coordinator.MEMORY_FILE.write_text("# Core\n- Identity line\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")
        m1 = coordinator._recall.note(1, "Keep stock baskets to six names maximum.", "telegram")
        m2 = coordinator._recall.note(1, "Always address me as Alex in English and Chinese.", "telegram")
        coordinator.tool_remember(kind="user_decision", content="Stock baskets capped at 6 names",
                           source=f"message:{m1}", quote="six names maximum", chat_id=1)
        coordinator.tool_remember(kind="user_preference", content="Address owner as Alex",
                           source=f"message:{m2}", quote="address me as Alex", chat_id=1)
        ctx = memory_context.current_context(self.coordinator_dir)
        self.assertIn("## Sourced preferences", ctx)
        self.assertIn("Address owner as Alex", ctx)
        self.assertIn("## Sourced decisions", ctx)
        self.assertIn("Stock baskets capped at 6 names", ctx)

    def test_fts5_bm25_and_cjk_search_in_recall_and_read_memory(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        coordinator.MEMORY_FILE.write_text(
            "# Core\n\n## Mobile Browser\n- On the Android phone, Barron's was blocked when Aperio ran.\n\n"
            "## Desk Scope\n- 调整为欧美D1业务，包括伦敦领导的香港night desk。\n",
            encoding="utf-8",
        )
        # Non-contiguous multi-word & CJK + English queries match via FTS5 chunk ranking
        res_en = coordinator.tool_read_memory(query="Barron's Android")
        self.assertIn("Barron's was blocked", res_en)
        res_zh = coordinator.tool_read_memory(query="欧美D1 香港 night desk")
        self.assertIn("伦敦领导的香港night desk", res_zh)

        # Recall BM25 ranks rare entity ("Kabuki") above common filler ("file", "data")
        coordinator._recall.record(1, [
            {"role": "user", "content": "[2026-11-18 Wednesday 09:00] Open the file and read the data."},
            {"role": "user", "content": "[2026-11-19 Thursday 09:30] Save the data into a local file."},
            {"role": "user", "content": "[2026-11-20 Friday 10:00] Check the file data and check the report."},
            {"role": "user", "content": "[2026-11-21 Saturday 11:00] Kabuki needs unadjusted closes across twelve exchanges."},
        ], "test")
        hits = coordinator._recall.search(1, query="Kabuki file data", limit=2)["matches"]
        self.assertGreaterEqual(len(hits), 1)
        self.assertIn("Kabuki", hits[0]["excerpt"])
        # Consolidation trials rely on EXAM_TOOLS scoping strictly to read_memory
        self.assertEqual(memory_exam.EXAM_TOOLS, ("read_memory",))

    def test_quiet_period_fact_extractor_enforces_verbatim_quote_and_excludes_private_role(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        coordinator.MEMORY_FILE.write_text("# Core\n", encoding="utf-8")
        mid = coordinator._recall.note(1, "把交易台统称为欧美D1，包含伦敦管的香港night desk。", "telegram")

        def fake_examiner(prompt, schema):
            return json.dumps({
                "items": [
                    {
                        "message_id": mid,
                        "quote": "统称为欧美D1，包含伦敦管的香港night desk",
                        "kind": "user_decision",
                        "content": "欧美D1 includes the local-led Hong Kong night desk.",
                        "supersedes": "",
                    },
                    {
                        "message_id": mid,
                        "quote": "hallucinated words never spoken",
                        "kind": "user_preference",
                        "content": "Fake preference",
                        "supersedes": "",
                    },
                ]
            })

        out = fact_extractor.extract_for_chat(coordinator, 1, examiner=fake_examiner)
        self.assertEqual(len(out["recorded"]), 1)
        ctx = memory_context.current_context(self.coordinator_dir)
        self.assertIn("欧美D1 includes the local-led Hong Kong night desk.", ctx)
        self.assertNotIn("Fake preference", coordinator.MEMORY_FILE.read_text(encoding="utf-8"))

        priv = make_agent("private", self.priv_dir)
        self.assertEqual(fact_extractor.flush(priv), {"recorded": [], "scanned": 0})

    def test_shared_work_facts_carry_across_work_agents_and_exclude_private_role(self):
        cal = make_agent("librarian", self.cal_dir)
        cal.MEMORY_FILE.write_text("# Cal\n", encoding="utf-8")
        act_dir = self.cal_dir / "task_state" / "background" / "1" / "task_state" / "actions"
        act_dir.mkdir(parents=True, exist_ok=True)
        act_file = act_dir / "001_web_fetch.json"
        act_file.write_text(json.dumps({
            "chat": 1,
            "tool": "web_fetch",
            "status": "finished",
            "result": "HTTP 401 Unauthorized: TwelveData demo API key only supports AAPL, MSFT, EUR/USD; HKEX tickers require a registered key.",
        }), encoding="utf-8")

        res = cal.tool_remember(
            kind="observation",
            content="TwelveData demo key returns 401 on non-US symbols such as HKEX; registered free key required.",
            source=str(act_file),
            quote="TwelveData demo API key only supports AAPL",
            chat_id=1,
        )
        self.assertIn("Recorded fact", res)

        # Visible to Cato and Vitruvius via shared workspace work_facts
        block_coordinator = work_facts.format_block(self.coordinator_dir, "TwelveData HKEX probe")
        self.assertIn("TwelveData demo key returns 401", block_coordinator)
        block_vit = work_facts.format_block(self.vit_dir, "TwelveData API key")
        self.assertIn("TwelveData demo key returns 401", block_vit)

        # Strictly excluded for private role (learns=False)
        self.assertFalse(work_facts.eligible(self.priv_dir))
        self.assertEqual(work_facts.search(self.priv_dir, "TwelveData"), [])
        self.assertEqual(work_facts.record(self.priv_dir, "secret", "observation", "src", "quote"), "")

    def test_coordinator_solo_search_limit_and_solo_checkpoint_override(self):
        coordinator = make_agent("coordinator", self.coordinator_dir, background=True)
        store = coordinator._background
        task = store.start(1, "Survey OHLCV order-flow literature across 20 papers", "",
                           completion_items=[{"item": "Deliver survey", "check": "Read report", "critical": True}])
        tid = task["id"]
        coordinator.BACKGROUND_TASK_ID = str(tid)
        act_dir = store.directory(tid) / "task_state" / "actions"
        act_dir.mkdir(parents=True, exist_ok=True)
        for i in range(6):
            (act_dir / f"{i:03d}.json").write_text(json.dumps({"tool": "web_search", "status": "finished"}), encoding="utf-8")

        blocked = coordinator._execute_tool_unguarded("web_search", {"query": "seventh solo search"}, 1)
        self.assertIsInstance(blocked, Refused)
        self.assertIn("solo-search limit", str(blocked))

        # Explicit `solo:` marker in checkpoint next_action lifts the block for bounded direct checks
        store.checkpoint(1, tid, completed="Checked 6 pages", next_action="solo: single URL check", evidence=[])
        self.assertIsNone(coordinator._coordinator_solo_search_refusal(tid))

    def test_brief_lessons_deduplicate_and_contrastive_guidance_retrieves_exemplars(self):
        bdir = self.workspace / "briefs"
        dc.append_lesson("coordinator-cal-101", "cal", "First draft of lesson.", [2], briefs_dir=bdir)
        dc.append_lesson("coordinator-cal-101", "cal", "Refined lesson: demo key returns 401 outside US.", [2, 3], briefs_dir=bdir)
        lines = [l for l in (bdir / "observations.md").read_text(encoding="utf-8").splitlines() if "coordinator-cal-101" in l]
        self.assertEqual(len(lines), 1)
        self.assertIn("Refined lesson", lines[0])
        # Only approved brief lessons in `lessons.md` enter future brief guidance (harness self-improvement §6.4a)
        (bdir / "lessons.md").write_text("# Brief lessons\n\n" + lines[0] + "\n", encoding="utf-8")

        acc = bdir / "accepted"
        acc.mkdir(parents=True, exist_ok=True)
        (acc / "coordinator-cal-99.md").write_text(
            "# Official exchange EOD vendor survey\n\nagent: cal | type: research | budget 220,000 | spent 180,000 | items met 4/4 | reworks 0\n\n"
            "## Completion items\n1. [critical] [early] Coverage matrix across HKEX and TSE\n",
            encoding="utf-8",
        )
        guidance = dc.retrieve_brief_guidance("cal", "research", "HKEX vendor demo key survey", briefs_dir=bdir)
        self.assertIn("Past brief pitfalls to avoid", guidance)
        self.assertIn("Refined lesson", guidance)
        self.assertIn("Closest accepted brief exemplar", guidance)

    def test_per_section_skill_proposal_lock_unblocks_unrelated_sections_while_blocking_same_section(self):
        (self.coordinator_dir / "task_state").mkdir(exist_ok=True)
        con = sqlite3.connect(self.coordinator_dir / "task_state" / "conversation_recall.sqlite3")
        con.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, chat TEXT, speaker TEXT, text TEXT)")
        con.execute("INSERT INTO messages VALUES (1, '1', 'user', 'fix both issues')")
        con.commit()
        con.close()

        skill = self.coordinator_dir / "skills" / "ops" / "SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(
            '---\nname: ops\nmetadata:\n  version: "1.0.0"\n---\n\n'
            "## Portal UI\n- Click the default portal button immediately.\n\n"
            "## Quant Signals\n- Score signals by predictive forward return IC.\n",
            encoding="utf-8",
        )
        k1 = learning.propose(self.coordinator_dir, 1, "Portal button wrong", "message:1", "other")
        learning.propose_change(
            self.coordinator_dir, 1, k1, skill,
            "- Click the default portal button immediately.",
            "- Inspect the portal state before clicking.",
            {"claim": "Clicks blindly", "anchor": "- Click the default portal button immediately.",
             "deletes": "default portal button immediately", "alternatives": ["a", "b"]},
        )
        # Unrelated section (`## Quant Signals`) is NOT blocked by `## Portal UI`
        k2 = learning.propose(self.coordinator_dir, 1, "Quant IC wrong", "message:1", "quant_research")
        learning.propose_change(
            self.coordinator_dir, 1, k2, skill,
            "- Score signals by predictive forward return IC.",
            "- Score trade signals by net-of-fee trade P&L.",
            {"claim": "Uses IC instead of trade P&L", "anchor": "- Score signals by predictive forward return IC.",
             "deletes": "predictive forward return IC", "alternatives": ["a", "b"]},
        )
        self.assertEqual(len(learning.proposals(self.coordinator_dir, 1)), 2)

        # Same section (`## Quant Signals`) without `explains` STILL blocks cleanly
        k3 = learning.propose(self.coordinator_dir, 1, "Another quant tweak", "message:1", "quant_research")
        with self.assertRaisesRegex(ValueError, "already has a pending proposal"):
            learning.propose_change(
                self.coordinator_dir, 1, k3, skill,
                "- Score signals by predictive forward return IC.",
                "- Score signals by realized net P&L.",
                {"claim": "Duplicate", "anchor": "- Score signals by predictive forward return IC.",
                 "deletes": "predictive forward return IC", "alternatives": ["a", "b"]},
            )

    def test_relevance_ranked_hints_balance_slots_and_attach_to_foreground(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        skill = self.coordinator_dir / "SKILL.md"
        skill.write_text("# Persona\n", encoding="utf-8")
        mid = coordinator._recall.note(1, "yes apply", "telegram")
        # Create 5 applied 'other' lessons that previously starved all candidates
        for n in range(5):
            k = learning.propose(self.coordinator_dir, 1, f"Generic applied rule {n} on archiving", f"message:{mid}", "other")
            learning.propose_change(self.coordinator_dir, 1, k, skill, "", f"Generic rule {n}.", {"claim": "c", "silent_at": "top"})
            learning.approve(self.coordinator_dir, 1, k, mid, "yes apply", skip_trial=True)

        cand = learning.propose(self.coordinator_dir, 1, "Kabuki vendor probes must handle demo 401 responses", f"message:{mid}", "research")
        out = learning.hints(self.coordinator_dir, 1, limit=4, query="Run Kabuki vendor probe")
        self.assertIn(cand, out)

        # Foreground wire context receives relevant open lesson without mutating saved conversation
        saved = coordinator.load_memory_context() + [{"role": "user", "content": "[2026-11-28 Saturday 21:00] Check Kabuki vendor probe"}]
        wire = coordinator._attach_current_context(list(saved), 1)
        self.assertIn(cand, json.dumps(wire, ensure_ascii=False))
        self.assertNotIn(cand, json.dumps(saved, ensure_ascii=False))

    def test_method_review_bounces_empty_completion_and_specialist_rework_queues_diagnosis(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        store = coordinator._background
        keys = []
        for n in range(3):
            tid = store.start(1, f"job {n}", "", completion_items=[{"item": "x", "check": "y", "critical": True}])["id"]
            keys.append(learning.propose(self.coordinator_dir, 1, f"Repeated pandas df.mode clash #{n}", str(store.directory(tid) / "checkpoint.json")))
        started = dockets.flush(coordinator)
        self.assertEqual(len(started), 1)
        rev_tid = started[0]
        with store.db() as db:
            lifecycle.move(db, rev_tid, "claim", "starting")
            lifecycle.move(db, rev_tid, "run", "running")
        # Finishing without ruling on the docket fails completion_evidence (`needs_attention`, not `finished`)
        from tabularium.records import task_decisions
        preview = task_decisions.finish(store, rev_tid, Reply("Looked at it.", task_outcome="completed"), commit=False)
        self.assertEqual(preview["state"], "needs_attention")
        self.assertTrue(any("Method review" in r for r in preview["reasons"]))

        # Specialist rework queues diagnosis on Callimachus
        queued = corrections.queue_specialist_diagnosis(self.cal_dir, 1, "coordinator-cal-500", "Item 2 missing URL quotes", worker_task_id=12)
        self.assertEqual(queued, 1)
        cal = make_agent("librarian", self.cal_dir)
        diag_started = corrections.flush(cal, now=time.time() + corrections.QUIET_SECONDS + 5)
        self.assertEqual(len(diag_started), 1)
        self.assertTrue(cal._background.get(diag_started[0])["request"].startswith(corrections.PREFIX))

    def test_auto_check_settled_graduates_applied_lessons_with_verification_receipt(self):
        coordinator = make_agent("coordinator", self.coordinator_dir)
        skill = self.coordinator_dir / "SKILL.md"
        skill.write_text("# Persona\n", encoding="utf-8")
        mid = coordinator._recall.note(1, "apply now", "telegram")
        key = learning.propose(self.coordinator_dir, 1, "Check status before reporting", f"message:{mid}")
        learning.propose_change(self.coordinator_dir, 1, key, skill, "", "Always check task status.", {"claim": "c", "silent_at": "status"})
        learning.approve(self.coordinator_dir, 1, key, mid, "apply now", skip_trial=True)

        now = time.time()
        # Set applied timestamp 2 days ago, and create a passed real task 30 hours ago with 0 owner corrections
        learning._update(self.coordinator_dir, 1, key, lambda d: d["applied"].update(at=now - 172800))
        store = coordinator._background
        tid = store.start(1, "Build weekly summary", "", completion_items=[{"item": "Summary written", "check": "Inspect summary", "critical": True}])["id"]
        with store.db() as db:
            lifecycle.move(db, tid, "claim", "starting")
            lifecycle.move(db, tid, "run", "running")
        state = store.finish(tid, Reply("Summary complete.", task_outcome="completed"))
        self.assertEqual(state, "finished")
        with store.db() as db:
            db.execute("UPDATE tasks SET updated=? WHERE id=?", (now - 108000, tid))

        grad = learning.auto_check_settled(self.coordinator_dir, now=now, grace_seconds=86400)
        self.assertEqual(grad, [(key, tid, "verified")])
        rec = learning.read(self.coordinator_dir, 1, key)
        self.assertEqual(rec["status"], "verified")
        self.assertEqual(rec["helped"], 1)

    def test_role_specific_benchmark_cases_validate_cleanly(self):
        repo_root = Path(__file__).resolve().parents[1]
        vit_cases = regression.load_cases(repo_root / "engineer")
        cal_cases = regression.load_cases(repo_root / "librarian")
        self.assertTrue(any(c["id"] == "vit-eng-bugfix-v1" for c in vit_cases))
        self.assertTrue(any(c["id"] == "cal-vendor-evidence-v1" for c in cal_cases))
        # Isolated temp agent folders with no evals/role_cases.json remain identical to base benchmark
        self.assertEqual(regression.load_cases(self.vit_dir), regression.load_cases(self.workspace))

    def test_dashboard_server_import_does_not_open_live_task_stores(self):
        import importlib
        import sys
        from unittest.mock import patch
        sys.modules.pop("tabularium.dashboard.server", None)
        with patch("tabularium.records.background_runtime.TaskStore") as mocked_store:
            dashboard = importlib.import_module("tabularium.dashboard.server")
            self.assertEqual(mocked_store.call_count, 0)
            self.assertEqual(dashboard.TASK_STORES, {})
            self.assertIsNone(dashboard.TASKS)

    def test_background_worker_prompts_never_treated_as_owner_words_or_duplicated(self):
        from datetime import datetime
        from tabularium.memory import memory_store

        cal = make_agent("librarian", self.cal_dir)
        cal.MEMORY_FILE.write_text("# Cal\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")

        bg_conv = self.cal_dir / "task_state" / "background" / "17" / "conversation_1.json"
        bg_conv.parent.mkdir(parents=True, exist_ok=True)
        bg_text = "[2026-12-10 Thursday 10:00] Research request contract (local caller; scope only, not permission to exceed boundaries)"
        bg_conv.write_text(json.dumps([
            {"role": "user", "content": bg_text},
            {"role": "assistant", "content": "Pack findings ready."},
        ]), encoding="utf-8")
        cal._recall.ingest_saved(1)

        from contextlib import closing
        with closing(sqlite3.connect(cal._recall.path)) as db, db:
            # ingest_saved no longer imports background worker transcripts into conversation_recall.sqlite3 at all
            self.assertIsNone(
                db.execute("SELECT id FROM messages WHERE instr(text, 'Research request contract')>0").fetchone()
            )
            # Seed a legacy pre-existing background-source row to verify all downstream defense-in-depth guards hold
            cur = db.execute(
                "INSERT INTO messages(fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("fp-legacy-bg-17", "1", "user", "2026-12-10T10:00:00", "exact", bg_text, str(bg_conv.resolve()), 1797000000.0),
            )
            bg_id = cur.lastrowid

        # 1. Direct record_fact rejects worker brief as owner decision/preference/domain_fact
        with self.assertRaisesRegex(ValueError, "worker briefs"):
            memory_store.record_fact(
                cal.MEMORY_FILE, cal._recall, 1,
                "Scope is bounded by research request contract", "domain_fact",
                f"message:{bg_id}", "Research request contract",
            )

        # 2. learning.owner_said rejects worker brief as approval quote
        with self.assertRaisesRegex(ValueError, "Exact user approval quote not found"):
            learning.owner_said(self.cal_dir, 1, bg_id, "Research request contract")

        # 3. recall.search(speaker='user'), recall.latest, and memory_exam.pick_sources exclude worker briefs
        self.assertEqual(cal._recall.search(1, query="Research request contract", speaker="user")["matches"], [])
        self.assertEqual(cal._recall.latest(1, ["request contract"], before="2026-12-11T00:00"), [])
        self.assertEqual(memory_exam.pick_sources(cal._recall, 1, now=datetime(2026, 12, 12, 12, 0)), [])

        # 4. fact_extractor skips background prompts, shows newest prepended facts (>40), and drops near-duplicates
        for idx in range(45):
            mid_i = cal._recall.note(1, f"[2026-12-11 Friday 09:{idx:02d}] Durable standing rule number {idx:02d} for testing.", "telegram")
            memory_store.record_fact(
                cal.MEMORY_FILE, cal._recall, 1,
                f"Durable standing rule number {idx:02d} for testing.", "user_decision",
                f"message:{mid_i}", f"Durable standing rule number {idx:02d} for testing.",
            )
        # Advance cursor just before a fresh real message so only the new message + any newer rows are scanned
        real_mid = cal._recall.note(1, "[2026-12-12 Saturday 14:00] Durable standing rule number 44 for testing again.", "telegram")
        (self.cal_dir / "task_state" / "fact_extractor_state.json").write_text(json.dumps({"1": bg_id - 1}), encoding="utf-8")

        seen_prompts = []

        def fake_examiner(prompt, schema):
            seen_prompts.append(prompt)
            return json.dumps({
                "items": [{
                    "message_id": real_mid,
                    "quote": "Durable standing rule number 44 for testing",
                    "kind": "user_decision",
                    "content": "Durable standing rule number 44 for testing.",
                    "supersedes": "",
                }]
            })

        # Set cursor right before real_mid while keeping bg_conv re-checked
        (self.cal_dir / "task_state" / "fact_extractor_state.json").write_text(json.dumps({"1": real_mid - 1}), encoding="utf-8")
        res = fact_extractor.extract_for_chat(cal, 1, examiner=fake_examiner)
        self.assertEqual(res["recorded"], [])  # near-duplicate of newest prepended fact #44 skipped
        self.assertIn("Durable standing rule number 44", seen_prompts[0])  # newest prepended fact visible in existing_block
        self.assertNotIn("Research request contract", seen_prompts[0])


if __name__ == "__main__":
    unittest.main()
