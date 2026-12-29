from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_taste_upgrade import _seed_chat_msg
from tabularium.core import roster
from tabularium.learning import correction_eval
from tabularium.memory import memory_store, work_facts, taste, memory_consolidation
from tabularium.memory.conversation_recall import ConversationRecall


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / roster.role_of("coordinator").name
        self.other = self.root.parent / roster.role_of("engineer").name
        self.root.mkdir()
        self.other.mkdir()
        self.file = self.root / "memory.md"
        self.file.write_text("# Core\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf8")
        self.recall = ConversationRecall(self.root)

    def test_missed_write_recovers_without_retry_then_deletion_propagates(self):
        text = "Use saffron on the slides"
        _seed_chat_msg(self.root, 1, 15, "user", text)
        failure = patch.object(work_facts, "_connect", side_effect=OSError("index unavailable"))
        failure.start()
        try:
            memory_store.record_fact(self.file, self.recall, 1, text, "user_preference", "message:15", text)
        finally:
            failure.stop()
        self.assertEqual(work_facts.search(self.other, "saffron")[0]["content"], text)
        self.file.write_text("# Core", encoding="utf8")
        self.assertEqual(work_facts.search(self.other, "saffron"), [])

    def test_explicit_replies_and_missing_targets(self):
        sent = [{"role":"assistant", "message_id":n, "t":n, "text":str(n)} for n in (100, 102)]
        sent += [dict(role="user", message_id=n, t=n, reply_to=target, text="ok") for n, target in [(104, 100),(105, 99)]]
        self.assertEqual(correction_eval.reply_pairs(sent), {2: 0})

    def test_task_specific_rules(self):
        text = "## Conditional taste rules\n- [slides] For decks, label units.\n- [photo] Preserve dates.\n"
        self.assertIn("label units", taste.selected_rules(text, "Make PowerPoint slides"))
        self.assertNotIn("Preserve dates", taste.selected_rules(text, "Make PowerPoint slides"))
        self.assertFalse(taste.selected_rules(text, "Buy some milk"))

    def test_pair_verdict(self):
        def grade(*values):
            return dict(items=[dict(id=i, case_sha=str(i), verdict=v) for i, v in enumerate(values)])
        before = grade("repeated", "avoided", "repeated")
        self.assertFalse(correction_eval.improved(before, before))
        self.assertFalse(correction_eval.improved(before, grade("avoided", "repeated", "avoided")))
        self.assertFalse(correction_eval.improved(before, grade("avoided")))
        self.assertTrue(correction_eval.improved(before, grade("avoided", "avoided", "repeated")))

    def test_reindex_crash_and_exact_retirement(self):
        for i, text in [(11,"Library saffron"), (12,"Library sapphire")]:
            _seed_chat_msg(self.root, 1, i, "user", text)
        old = memory_store.record_fact(self.file, self.recall, 1, "Library saffron", "user_preference",
                                       "message:11", "saffron").split()[2]
        work_facts.sync_from_memory(self.root)
        work_facts.bump_repetition(self.root, old, "2026-12-22", message_id=23)
        self.assertEqual(work_facts.bump_repetition(self.root, old, "2026-12-22", message_id=23), 2)
        memory_store.record_fact(self.file, self.recall, 1, "Library sapphire", "user_preference",
                                 "message:12", "sapphire", supersedes=old)
        fault = patch.object(work_facts, "index_text", side_effect=RuntimeError("interrupted"))
        fault.start()
        try:
            self.assertRaises(RuntimeError, work_facts.sync_from_memory, self.root)
        finally:
            fault.stop()
        new = work_facts.search(self.other, "sapphire")[0]["id"]
        self.assertFalse(work_facts.search(self.other, "saffron"))
        db = work_facts._connect(self.root.parent)
        try:
            self.assertEqual(tuple(db.execute("SELECT superseded_by, repeat_count FROM work_facts WHERE id=?", (old,)).fetchone()), (new, 2))
            self.assertEqual(db.execute("SELECT count(*) FROM work_facts_fts").fetchone()[0], 2)
        finally:
            db.close()

    def test_historical_and_live_pair_the_same_short_answer(self):
        from test_correction_eval import Records, CHAT
        from tabularium.memory import fact_extractor
        from types import SimpleNamespace
        r = Records(self.root)
        self.addCleanup(r.inbox.close)
        now = 1800000000
        r.said("Name the photos", now - 95)
        target = r.replied("Time first or place first?", now - 90)
        r.replied("Another answer", now - 30)
        msg = r.said("Time", now - 20, reply_to=target)
        r.corrected(msg)
        r.said("Time", now - 19, reply_to=9999)
        cases = correction_eval.build_cases(self.root, CHAT, now=now, days=14, receipts=False)
        self.assertEqual([x["reply"] for x in cases], ["Time first or place first?"])
        self.recall.ingest_saved(CHAT)
        db = self.recall.connect()
        try:
            mid = db.execute("SELECT id FROM messages WHERE text='Time' ORDER BY id").fetchone()[0]
        finally:
            db.close()
        def extract(prompt, schema):
            self.assertIn("Time first or place first?", prompt)
            return json.dumps(dict(items=[], taste_events=[dict(message_id=mid, kind="choose", summary="Time first",
                quote="Time", domain="photo", artifact_path="invented.jpg")]))
        fact_extractor.extract_for_chat(SimpleNamespace(AGENT_DIR=self.root, _recall=self.recall), CHAT, examiner=extract)
        e = taste.list_events(self.root)[0]
        self.assertEqual((e["assistant_message_id"], e["user_message_id"], e["artifact_path"]), (target, mid, ""))

    def test_induction_requires_the_cited_evidence(self):
        ids = []
        for day in [11, 12, 20]:
            text = "Please redo these slides"
            _seed_chat_msg(self.root, 1, day, "user", text, f"2026-12-{day}T12:00:00+00:00")
            ids.append(taste.record_event(self.root, self.recall, 1, kind="reject", domain="slides",
                       summary="Redo slides", quote=text, user_message_id=day, assistant_message_id=day+70))
        def induce(prompt, schema):
            self.assertNotIn(ids[2], prompt)
            return json.dumps(dict(rules=[dict(domain="slides", condition="For slides", preference="Short",
                event_ids=refs, fact_ids=[]) for refs in ([ids[0], ids[0]], ids, ids[:2])]))
        result = taste.induce_rules(self.root, before="2026-12-14", inducer=induce)
        self.assertEqual(len(result["rules"]), 1)
        self.assertEqual(len(result["hypotheses"]), 1)
        self.assertFalse(taste.induce_rules(self.root)["rules"])
        memory_consolidation.propose(self.root, "# Core", "# New")
        self.assertFalse(taste.stage_consolidation_candidates(self.root, result["rules"]))
        self.assertIn("# New", memory_consolidation.diff(self.root))

    def test_rule_trial_requires_real_gain_and_owner(self):
        from agent_harness import make_agent
        from tabularium.memory import memory_exam
        app = make_agent(self.root.name, self.root)
        app.send_message = lambda *a: None
        original = self.file.read_bytes()
        q = dict(source_id=1, question="Slides?", expected="Units", said_at="2026-12-05")
        case = dict(id=4, said_at="2026-12-22", context=[], prompt=[dict(t=1, text="Make slides")],
                    reply="Slides.", corrections=["Units missing."])
        for module, key, value in [
            (memory_exam, "pick_sources", lambda *a, **kw: []),
            (memory_exam, "prepare", lambda *a: ([q], 0)),
            (memory_exam, "ask_agent", lambda *a, **kw: ("Units", [])),
            (memory_exam, "examiner_call", lambda *a: json.dumps(dict(score="correct"))),
            (correction_eval, "build_cases", lambda *a, **kw: [case]),
            (correction_eval, "answer", lambda runtime, chat, case: "Units" if "Conditional taste" in runtime._exam_memory else "Slides"),
            ("tabularium.core.side_call", "ready", lambda *a: True)]:
            swap = patch(module+"."+key, value) if isinstance(module, str) else patch.object(module,key,value)
            swap.start()
            self.addCleanup(swap.stop)
        for gain in [False, True]:
            rule = dict(status="rule", distinct_dates=2, domain="slides", condition="Make slides", preference="Label units")
            self.assertTrue(taste.stage_consolidation_candidates(self.root, [rule]))
            def judge(agent, role, system, prompt, schema):
                won = gain and "<new_reply>\nUnits" in prompt
                return json.dumps(dict(verdict="avoided" if won else "repeated")), None
            swap = patch("tabularium.core.side_call.side_call", judge)
            swap.start()
            try:
                result = memory_consolidation.trial(app, 1)
            finally:
                swap.stop()
            self.assertEqual(bool(result["error"]), not gain, result)
            self.assertEqual(bool(memory_consolidation.status(self.root)), gain)
            self.assertEqual(self.file.read_bytes(), original)
        app._park = lambda *args: "asked"
        self.assertEqual(memory_consolidation.apply(app, 1), "asked")
        self.assertEqual(self.file.read_bytes(), original)

    def test_a_decision_can_be_a_rejection(self):
        for source, text in [(51,"Both look terrible"), (52,"B")]:
            _seed_chat_msg(self.root, 1, source, "user", text)
            record = dict(chat=1, kind="question", question="A or B?", message_ids="[40]",
                          source=json.dumps(dict(source_id=source, quote=text)))
            taste.record_choice(self.root, self.recall, record)
        self.assertEqual([row["quote"] for row in taste.list_events(self.root)], ["B"])

    def test_sync_from_memory_reconciles_non_message_fact_sources_without_collision(self):
        fid = "f66009d9f7c62365"
        block = (
            f"### Fact {fid}\n```json\n"
            + json.dumps({
                "kind": "user_decision",
                "content": "Keep market tick storage partitioned by trading month.",
                "valid_from": "2026-10-08",
                "evidence": {
                    "source": "claude_code_session:2026-10-08",
                    "quote": "partitioned by trading month",
                    "said_at": "2026-10-08T10:00:00+00:00",
                },
            })
            + "\n```\n"
        )
        self.file.write_text(f"# Core\n<!-- MEMORY-DETAIL-BELOW -->\n\n## Sourced facts\n{block}", encoding="utf8")
        # Pre-existing backfilled row with empty memory_digest and non-message source, plus an independent task receipt
        work_facts.record(
            self.root,
            "Keep market tick storage partitioned by trading month.",
            "user_decision",
            "claude_code_session:2026-10-08",
            "partitioned by trading month",
            fact_id=fid,
            valid_from="2026-10-08",
        )
        receipt_id = work_facts.record(
            self.root,
            "Vendor endpoint /v2/bars requires UTC timestamps.",
            "observation",
            "task_receipt:77",
            "timestamps must be UTC",
        )
        hits = work_facts.search(self.other, "market tick trading month")
        self.assertEqual([h["id"] for h in hits], [fid])
        self.assertTrue(work_facts.search(self.other, "Vendor endpoint UTC timestamps"))
        # Once reconciled into memory_digest ownership, deleting the fact from memory.md removes it while keeping task receipts
        self.file.write_text("# Core\n<!-- MEMORY-DETAIL-BELOW -->\n", encoding="utf8")
        self.assertEqual(work_facts.search(self.other, "market tick trading month"), [])
        self.assertEqual([h["id"] for h in work_facts.search(self.other, "Vendor endpoint UTC timestamps")], [receipt_id])

    def test_live_weekly_review_induces_recent_events_and_stages_when_no_recent_corrections(self):
        from agent_harness import make_agent
        from tabularium.memory import memory_exam, memory_review

        app = make_agent(self.root.name, self.root)
        app.send_message = lambda *a: None
        for idx, day in [(61, "2026-12-23"), (62, "2026-12-26")]:
            txt = "Library EPUB covers should keep clean serif titles."
            _seed_chat_msg(self.root, 1, idx, "user", txt, f"{day}T11:00:00+00:00")
            taste.record_event(
                self.root,
                self.recall,
                1,
                kind="adopt",
                domain="library",
                summary="Adopted clean serif titles on Library EPUB covers.",
                user_message_id=idx,
                assistant_message_id=idx + 100,
                quote="clean serif titles",
            )

        def fake_inducer(prompt, schema):
            eids = [e["id"] for e in taste.list_events(self.root, domain="library")]
            return json.dumps({
                "rules": [{
                    "domain": "library",
                    "condition": "When typesetting Library EPUB covers",
                    "preference": "use clean serif titles",
                    "event_ids": eids,
                    "fact_ids": [],
                    "counterexample": "",
                }]
            })

        rev = memory_review.run(
            self.root,
            today="2026-12-28",
            chat=1,
            recall=self.recall,
            examiner=lambda p, s: json.dumps({"changed": False, "message_id": 0, "quote": "", "note": ""}),
            taste_inducer=fake_inducer,
        )
        self.assertEqual(len(rev["taste_rules"]), 1, rev)
        self.assertTrue(taste.stage_consolidation_candidates(self.root, rev["taste_rules"]))

        q = dict(source_id=61, question="EPUB covers?", expected="Clean serif", said_at="2026-12-23")
        with (
            patch.object(memory_exam, "pick_sources", return_value=[]),
            patch.object(memory_exam, "prepare", return_value=([q], 0)),
            patch.object(memory_exam, "ask_agent", return_value=("Clean serif", [])),
            patch.object(memory_exam, "examiner_call", return_value=json.dumps({"score": "correct"})),
            patch.object(correction_eval, "build_cases", return_value=[]),
        ):
            t = memory_consolidation.trial(app, 1)
        self.assertEqual(t["error"], "", t)
        self.assertTrue(memory_consolidation.status(self.root))
        app._park = lambda *args: "asked"
        self.assertEqual(memory_consolidation.apply(app, 1), "asked")

    def test_record_choice_resolves_inbox_message_id_without_archive_id_collision(self):
        import sqlite3 as _sq

        # Older archive message id=201 also happens to contain "好"
        _seed_chat_msg(self.root, 1, 201, "user", "好的，之前那版收到了。", "2026-12-01T09:00:00+00:00")
        inbox_db = _sq.connect(self.root / "task_state" / "inbox.sqlite3")
        with inbox_db:
            inbox_db.execute("CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, chat INTEGER, message INTEGER, payload TEXT, created REAL)")
            inbox_db.execute("INSERT INTO jobs(id, chat, message, payload, created) VALUES (?,?,?,?,?)",
                             (9, 1, 201, json.dumps({"text": "好"}), 1798543750.0))
        inbox_db.close()
        with closing(_sq.connect(self.root / "task_state" / "conversation_recall.sqlite3")) as rdb, rdb:
            rdb.execute(
                "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (202, "inbox:1:9", "1", "user", "2026-12-29T11:28:00+00:00", "exact", "好",
                 str((self.root / "task_state" / "inbox.sqlite3").resolve()) + "#job=9", 1798543751.0),
            )
        record = dict(
            chat=1,
            kind="question",
            question="p.23 两栏文字 A 压成一页，还是 B 拆成两页（1998 与 2000 各配一张图）？",
            answer="B: split into two pages (1998 page, 2000 page), each with one capex chart.",
            message_ids="[200]",
            source=json.dumps({"message_id": 201, "quote": "好"}, ensure_ascii=False),
        )
        eid = taste.record_choice(self.root, self.recall, record)
        self.assertTrue(eid)
        events = taste.list_events(self.root, kind="choose")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["user_message_id"], 202)
        self.assertIn("B: split into two pages", events[0]["summary"])
