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
