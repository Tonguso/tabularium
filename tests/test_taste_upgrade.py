"""First-principles regression suite for the Taste upgrade (Phases A, B, and C):
- Phase A: Shared provenance-checked preferences & decisions across learning roles (`work_facts`),
  exact fact-ID supersession propagation, memory.md backfill, brief/worker attachment, and strict private-role exclusion.
- Phase B: Implicit taste event capture (`reject`, `choose`, `revise`, `adopt`, `probe`) with strict verbatim quote
  verification, repetition counting on deduplicated preferences, and zero background user-drive scanning.
- Phase C: Two-date conditional taste rule induction (`hypothesis` vs `rule`) integrated with `memory_review` and
  `memory_consolidation`, plus prompt-cache-safe Always-On core vs. per-turn Situational preference loading.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import agent_harness  # noqa: F401
from agent_harness import make_agent, put
from tabularium.core import roster
from tabularium.learning import code_changes
from tabularium.memory import (
    fact_extractor,
    memory_consolidation,
    memory_context,
    memory_review,
    taste,
    work_facts,
)
from tabularium.records import task_decisions


def _seed_chat_msg(root: Path, chat_id: int, msg_id: int, speaker: str, text: str, said_at: str = "2026-12-20T10:00:00+00:00") -> int:
    from tabularium.memory.conversation_recall import ConversationRecall

    recall = ConversationRecall(root)
    src = str((root / f"conversation_{chat_id}.json").resolve())
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-{speaker}-{msg_id}", str(chat_id), speaker, said_at, "exact", text, src, 1798000000.0 + msg_id),
        )
    del recall
    return msg_id


class TasteUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.coord_role = roster.role_of("coordinator")
        self.lib_role = roster.role_of("librarian")
        self.eng_role = roster.role_of("engineer")
        self.priv_role = roster.role_of("private")
        self.coord_dir = self.workspace / self.coord_role.name
        self.lib_dir = self.workspace / self.lib_role.name
        self.eng_dir = self.workspace / self.eng_role.name
        self.priv_dir = self.workspace / self.priv_role.name
        for d in (self.coord_dir, self.lib_dir, self.eng_dir, self.priv_dir):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    def test_1_phase_a_shared_preferences_supersession_backfill_and_private_exclusion(self):
        coord = make_agent(self.coord_role.name, self.coord_dir)
        lib = make_agent(self.lib_role.name, self.lib_dir, background=True)
        eng = make_agent(self.eng_role.name, self.eng_dir)
        priv = make_agent(self.priv_role.name, self.priv_dir)

        coord.MEMORY_FILE.write_text("# Core\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")
        m1 = _seed_chat_msg(
            self.coord_dir,
            1,
            101,
            "user",
            "Name every Library book folder systematically as Category/Author - Title (Year).",
        )
        r1 = coord.tool_remember(
            kind="user_preference",
            content="Library book folders use systematic Category/Author - Title (Year) naming.",
            source=f"message:{m1}",
            quote="Category/Author - Title (Year)",
            chat_id=1,
        )
        self.assertIn("Recorded fact ", r1)
        fid1 = r1.split("Recorded fact ", 1)[1].split(" ", 1)[0]

        # Librarian and Engineer immediately retrieve the preference with verbatim quote and source id
        hits_lib = work_facts.search(self.lib_dir, "Library book folder naming", limit=5)
        self.assertTrue(any(h["id"] == fid1 and h["kind"] == "user_preference" for h in hits_lib), hits_lib)
        block_lib = work_facts.format_block(self.lib_dir, "Name the new Library book folder")
        self.assertIn("Category/Author - Title (Year)", block_lib)
        self.assertIn("message:101", block_lib)

        # Specialist background worker wire context also attaches matching shared preferences automatically
        tid = lib._background.start(
            1,
            "File Feller Probability volume into Library book folder",
            "",
            completion_items=[{"item": "File book", "check": "Path exists", "critical": True}],
        )["id"]
        lib.BACKGROUND_TASK_ID = str(tid)
        try:
            seed_msgs = lib.load_memory_context() + [
                {"role": "user", "content": "File Feller Probability volume into Library book folder"}
            ]
            wire = lib._attach_current_context(list(seed_msgs), 1)
            self.assertIn("Category/Author - Title (Year)", json.dumps(wire, ensure_ascii=False))
        finally:
            lib.BACKGROUND_TASK_ID = ""

        # Superseding the preference retires fid1 in shared work_facts so stale preferences are never served
        m2 = _seed_chat_msg(
            self.coord_dir,
            1,
            102,
            "user",
            "Change Library book folder naming to Author_Year_ShortTitle without spaces.",
        )
        r2 = coord.tool_remember(
            kind="user_preference",
            content="Library book folders use Author_Year_ShortTitle without spaces.",
            source=f"message:{m2}",
            quote="Author_Year_ShortTitle without spaces",
            supersedes=fid1,
            chat_id=1,
        )
        self.assertIn("Current fact updated", r2)
        hits_after = work_facts.search(self.eng_dir, "Library book folder naming", limit=5)
        self.assertFalse(any(h["id"] == fid1 for h in hits_after), f"Superseded fact leaked: {hits_after}")
        self.assertTrue(any("Author_Year_ShortTitle" in h["content"] for h in hits_after), hits_after)

        # Backfill from memory.md reconstructs active facts into a fresh work_facts store without reviving superseded ones
        work_facts.store_path(self.workspace).unlink(missing_ok=True)
        synced = work_facts.sync_from_memory(self.coord_dir)
        self.assertGreaterEqual(synced["active"], 1)
        hits_rebuilt = work_facts.search(self.lib_dir, "Library book folder naming", limit=5)
        self.assertFalse(any(h["id"] == fid1 for h in hits_rebuilt))
        self.assertTrue(any("Author_Year_ShortTitle" in h["content"] for h in hits_rebuilt))

        # Private role (`learns=False`) is completely isolated in both directions
        self.assertEqual(work_facts.search(self.priv_dir, "Library book folder"), [])
        self.assertEqual(work_facts.format_block(self.priv_dir, "Library book folder"), "")
        self.assertEqual(work_facts.sync_from_memory(self.priv_dir), {"active": 0, "retired": 0})
        del eng, priv

    def test_2_phase_b_implicit_taste_events_and_repetition_count_without_disk_scanning(self):
        coord = make_agent(self.coord_role.name, self.coord_dir)
        priv = make_agent(self.priv_role.name, self.priv_dir)
        coord.MEMORY_FILE.write_text("# Core\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")

        # 1. `choose` event recorded automatically when owner answers a pending decision
        task = coord._background.start(
            1,
            "Rename vacation photos",
            "",
            completion_items=[{"item": "Rename files", "check": "Verified", "critical": True}],
        )["id"]
        put(coord._background, task, "running")
        dec = coord._background.ask(1, task, "Format A (place then date) or Format B (date then place)?")
        from datetime import datetime, timezone

        m_ans = _seed_chat_msg(
            self.coord_dir,
            1,
            201,
            "user",
            "选B，先时间再地点。",
            said_at=datetime.now(timezone.utc).isoformat(),
        )
        task_decisions.answer_user(coord._background, 1, dec["id"], "Format B: date then place", m_ans, "先时间再地点")
        events_choose = taste.list_events(self.coord_dir, kind="choose")
        self.assertEqual(len(events_choose), 1, events_choose)
        self.assertEqual(events_choose[0]["user_message_id"], m_ans)
        self.assertIn("先时间再地点", events_choose[0]["quote"])

        # 2. `probe` event detected deterministically on >=3 consecutive owner questions on one topic
        _seed_chat_msg(self.coord_dir, 1, 210, "assistant", "Here is the drift-burst indicator summary.", "2026-12-22T09:00:00+00:00")
        _seed_chat_msg(self.coord_dir, 1, 211, "user", "Why does drift-burst divide by volatility window h?", "2026-12-22T09:01:00+00:00")
        _seed_chat_msg(self.coord_dir, 1, 212, "assistant", "Because volatility scales with sqrt(h).", "2026-12-22T09:02:00+00:00")
        _seed_chat_msg(self.coord_dir, 1, 213, "user", "What happens to drift-burst when liquidity jumps at open?", "2026-12-22T09:03:00+00:00")
        _seed_chat_msg(self.coord_dir, 1, 214, "assistant", "Opening auctions distort the variance estimator.", "2026-12-22T09:04:00+00:00")
        _seed_chat_msg(self.coord_dir, 1, 215, "user", "How many minutes should we exclude for drift-burst at open?", "2026-12-22T09:05:00+00:00")

        # 3. `reject`, `revise` (chat-reported only), `adopt`, plus repetition bump on existing preference
        m_pref1 = _seed_chat_msg(
            self.coord_dir,
            1,
            220,
            "user",
            "正式述职PPT不要用口语化的词。",
            "2026-12-22T10:00:00+00:00",
        )
        coord.tool_remember(
            kind="user_preference",
            content="Formal review slides must avoid colloquial phrasing.",
            source=f"message:{m_pref1}",
            quote="述职PPT不要用口语化的词",
            chat_id=1,
        )
        _seed_chat_msg(self.coord_dir, 1, 221, "assistant", "这是第一版述职PPT草稿和EQD印章方案。", "2026-12-23T14:00:00+00:00")
        m_rej = _seed_chat_msg(
            self.coord_dir,
            1,
            222,
            "user",
            "这个印章比例太碎了，打回重做；而且PPT第三页我改了标题发回给你，还是不要口语化的词。",
            "2026-12-23T14:05:00+00:00",
        )

        def fake_examiner(prompt, schema):
            return json.dumps(
                {
                    "items": [
                        {
                            "message_id": m_rej,
                            "quote": "不要口语化的词",
                            "kind": "user_preference",
                            "content": "Formal review slides must avoid colloquial phrasing.",
                            "supersedes": "",
                        }
                    ],
                    "taste_events": [
                        {
                            "message_id": m_rej,
                            "quote": "这个印章比例太碎了，打回重做",
                            "kind": "reject",
                            "domain": "design",
                            "summary": "Rejected cluttered seal proportions and asked for a redesign.",
                        },
                        {
                            "message_id": m_rej,
                            "quote": "PPT第三页我改了标题发回给你",
                            "kind": "revise",
                            "domain": "slides",
                            "summary": "Returned an edited slide title on page 3.",
                        },
                        {
                            "message_id": m_rej,
                            "quote": "fabricated quote not in message",
                            "kind": "adopt",
                            "domain": "slides",
                            "summary": "Hallucinated event must be dropped.",
                        },
                    ],
                }
            )

        out = fact_extractor.extract_for_chat(coord, 1, examiner=fake_examiner)
        self.assertGreaterEqual(out["scanned"], 1)

        all_events = taste.list_events(self.coord_dir)
        kinds = {e["kind"] for e in all_events}
        self.assertIn("reject", kinds)
        self.assertIn("revise", kinds)
        self.assertIn("probe", kinds)
        self.assertFalse(any("Hallucinated" in e["summary"] for e in all_events))
        # Events are evidence only and never directly mutate memory.md
        mem_txt = coord.MEMORY_FILE.read_text(encoding="utf-8")
        self.assertNotIn("Rejected cluttered seal proportions", mem_txt)

        # Repeated preference incremented repeat_count in work_facts instead of vanishing silently
        slide_facts = work_facts.search(self.coord_dir, "Formal review slides colloquial phrasing", limit=3)
        self.assertTrue(slide_facts)
        self.assertGreaterEqual(slide_facts[0].get("repeat_count", 1), 2)

        # Schema walk validates updated EXTRACT_SCHEMA across all providers
        self.assertTrue(code_changes.validate_all_schemas()["ok"])
        self.assertEqual(taste.list_events(self.priv_dir), [])
        del priv

    def test_3_phase_c_two_date_conditional_rule_induction_and_consolidation_staging(self):
        coord = make_agent(self.coord_role.name, self.coord_dir)
        coord.MEMORY_FILE.write_text(
            "# Core\n\n## Preferences\n- Keep slides clean.\n\n<!-- MEMORY-DETAIL-BELOW -->\n",
            encoding="utf-8",
        )
        # Single-date evidence on 'photo' -> stays hypothesis only
        m1 = _seed_chat_msg(self.coord_dir, 1, 301, "user", "照片命名先写日期再写城市。", "2026-12-20T10:00:00+00:00")
        taste.record_event(
            self.coord_dir,
            coord._recall,
            1,
            kind="choose",
            domain="photo",
            summary="Chose date-before-city ordering for photo filenames.",
            user_message_id=m1,
            quote="先写日期再写城市",
        )

        # Two distinct dates on 'slides' -> eligible for conditional taste rule induction
        m2 = _seed_chat_msg(self.coord_dir, 1, 302, "user", "这页PPT字太多太口语化，重做。", "2026-12-18T11:00:00+00:00")
        m3 = _seed_chat_msg(self.coord_dir, 1, 303, "user", "述职PPT不要口语化，只留书面结论。", "2026-12-24T16:00:00+00:00")
        taste.record_event(
            self.coord_dir,
            coord._recall,
            1,
            kind="reject",
            domain="slides",
            summary="Rejected wordy colloquial slide text.",
            user_message_id=m2,
            quote="字太多太口语化，重做",
        )
        taste.record_event(
            self.coord_dir,
            coord._recall,
            1,
            kind="revise",
            domain="slides",
            summary="Replaced colloquial slide bullets with concise formal conclusions.",
            user_message_id=m3,
            quote="述职PPT不要口语化，只留书面结论",
        )

        def fake_inducer(prompt, schema):
            return json.dumps(
                {
                    "rules": [
                        {
                            "domain": "slides",
                            "condition": "When preparing presentation slides or formal decks",
                            "preference": "use concise formal written conclusions and avoid colloquial phrasing",
                            "event_ids": [e["id"] for e in taste.list_events(self.coord_dir, domain="slides")],
                            "fact_ids": [],
                            "counterexample": "In exploratory technical explanations in chat, detailed walkthroughs are preferred.",
                        }
                    ]
                }
            )

        induced = taste.induce_rules(self.coord_dir, inducer=fake_inducer)
        hyps = [x for x in induced["hypotheses"] if x["domain"] == "photo"]
        rules = [x for x in induced["rules"] if x["domain"] == "slides"]
        self.assertEqual(len(hyps), 1, induced)
        self.assertEqual(len(rules), 1, induced)
        self.assertGreaterEqual(rules[0]["distinct_dates"], 2)

        # Weekly memory_review surfaces induced conditional taste candidates without mutating memory.md
        rev = memory_review.run(self.coord_dir, today="2026-12-28", taste_inducer=fake_inducer)
        self.assertEqual(len(rev.get("taste_rules") or []), 1)
        report_md = (self.coord_dir / "task_state" / "memory_review.md").read_text(encoding="utf-8")
        self.assertIn("When preparing presentation slides", report_md)

        # Staging via memory_consolidation creates a candidate diff without touching live memory.md
        before_mem = coord.MEMORY_FILE.read_text(encoding="utf-8")
        taste.stage_consolidation_candidates(self.coord_dir, rules)
        self.assertEqual(coord.MEMORY_FILE.read_text(encoding="utf-8"), before_mem)
        self.assertIn("When preparing presentation slides", memory_consolidation.diff(self.coord_dir))

    def test_4_phase_c_always_on_core_stays_cache_stable_while_situational_selects_per_turn(self):
        coord = make_agent(self.coord_role.name, self.coord_dir)
        coord.MEMORY_FILE.write_text("# Core\n- Base identity\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")

        # Record 3 universal always-on preferences
        universals = [
            ("Never include AI co-author trailers in any git commit.", "AI co-author trailers"),
            ("Never open popup console windows on Windows.", "popup console windows"),
            ("Lead status replies with what action is needed from me.", "what action is needed"),
        ]
        msg_seq = 400
        for full_txt, q in universals:
            msg_seq += 1
            _seed_chat_msg(self.coord_dir, 1, msg_seq, "user", full_txt, f"2026-11-{(msg_seq % 20) + 10:02d}T09:00:00+00:00")
            coord.tool_remember(kind="user_preference", content=full_txt, source=f"message:{msg_seq}", quote=q, chat_id=1)

        # Record 40 older domain-specific situational preferences across diverse domains
        domains = [
            ("When retouching Meitu vacation portraits, keep neon background hue natural.", "neon background hue"),
            ("When filing Pinakes Library textbooks, preserve original scan until verified.", "preserve original scan"),
            ("When building PowerPoint executive decks, put unit labels in every chart subtitle.", "unit labels in every chart"),
            ("When running Kabuki tick backtests, exclude the first five minutes after market open.", "exclude the first five minutes"),
        ]
        for i in range(40):
            base_txt, q = domains[i % len(domains)]
            txt = f"{base_txt} (detail rule #{i + 1})"
            msg_seq += 1
            _seed_chat_msg(self.coord_dir, 1, msg_seq, "user", txt, f"2026-10-{(i % 28) + 1:02d}T10:00:00+00:00")
            coord.tool_remember(kind="user_preference", content=txt, source=f"message:{msg_seq}", quote=q, chat_id=1)

        # 1. Core header (`window[0]`) keeps 100% of the agent's own active preferences/decisions with verbatim quotes,
        #    stays 100% byte-identical across unrelated turns so provider prompt caches never churn, and never
        #    re-injects the agent's own facts onto `window[-1]`.
        base_conv = coord.load_memory_context()
        turn_library = list(base_conv) + [
            {"role": "user", "content": "[2026-12-28 Monday 14:00] File this new textbook into Pinakes Library"}
        ]
        turn_slides = list(base_conv) + [
            {"role": "user", "content": "[2026-12-28 Monday 14:05] Build a PowerPoint executive deck with three charts"}
        ]
        wire_library = coord._attach_current_context(turn_library, 1)
        wire_slides = coord._attach_current_context(turn_slides, 1)

        self.assertEqual(wire_library[0]["content"], wire_slides[0]["content"], "window[0] mutated across turns, breaking prompt cache!")
        w0_txt = json.dumps(wire_library[0]["content"], ensure_ascii=False)
        for full_txt, _ in universals:
            self.assertIn(full_txt, w0_txt)
        self.assertIn("detail rule #1)", w0_txt)
        self.assertIn("detail rule #40)", w0_txt)
        self.assertNotIn("detail rule #1)", json.dumps(wire_library[-1], ensure_ascii=False))

        # 2. Peer agents keep their own `window[0]` 100% byte-identical across turns and retrieve matching
        #    cross-agent preferences onto `window[-1]`!
        lib = make_agent(self.lib_role.name, self.lib_dir)
        lib.MEMORY_FILE.write_text("# Core\n- Librarian base\n\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf-8")
        lib_base = lib.load_memory_context()
        lib_wire_1 = lib._attach_current_context(
            list(lib_base) + [{"role": "user", "content": "[2026-12-28 Monday 14:00] File this new textbook into Pinakes Library"}],
            1,
        )
        lib_wire_2 = lib._attach_current_context(
            list(lib_base) + [{"role": "user", "content": "[2026-12-28 Monday 14:05] Build a PowerPoint executive deck with three charts"}],
            1,
        )
        self.assertEqual(lib_wire_1[0]["content"], lib_wire_2[0]["content"], "peer window[0] mutated across turns!")
        self.assertIn("preserve original scan", json.dumps(lib_wire_1[-1], ensure_ascii=False))
        self.assertIn("unit labels in every chart", json.dumps(lib_wire_2[-1], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
