"""Tests for framework audit fixes (2026-11-27):
1. All runtime/trial/calibration/prep tasks run in the meta lane without starving the owner's worker slot.
2. remember(kind='lesson') accepts causal rewrite fields (deletes, alternatives, siblings) instead of failing on anchored edits.
3. A failed first measured check (worked=False) removes an unverified ledger entry from the skill file on disk.
4. One foreground_bounce check enforces strong-language and decision_id declarations across API and subscription loops.
5. correction_eval reuses unchanged case verdicts when code, route, memory and skills have not changed.
6. memory_exam skips skill-edit verdict lines regardless of channel and shows preceding assistant context to the examiner.
"""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agent_harness import make_agent
from tabularium.agents.private import PRIVATE_ALLOWED_TOOLS
from tabularium.core import reply_envelope
from tabularium.core import roster
from tabularium.learning import correction_eval as ce
from tabularium.learning import learning
from tabularium.memory import memory_exam as me
from tabularium.memory.conversation_recall import ConversationRecall
from tabularium.records.background_runtime import TaskStore, meta


SKILL_DOC = """---
name: sample-method
version: "1.0.0"
---

# Sample Method

- Always guess the schema from the filename.
"""


class MetaLaneRouting(unittest.TestCase):
    def test_evaluation_calibration_and_trial_prep_use_the_meta_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(tmp, role=roster.role("coordinator"))
            self.assertTrue(meta("[Evaluation abc/0] Check output"))
            self.assertTrue(meta("[Calibration abc/floor-0] Check output"))
            self.assertTrue(meta("[Skill trial prep lesson-123] Fill case"))
            # Owner job holds the single real slot on Cato; a calibration/evaluation job still claims the meta slot.
            owner = store.start(1, "Build Q4 basket", "", completion_items=[{"item": "file written", "check": "exists", "critical": True}])
            calib = store.start(1, "[Calibration abc/floor-0] Build Q4 basket", "", extra={"trial": {"cohort": "x"}, "notify_telegram": False})
            claimed_1 = store.claim_next()
            claimed_2 = store.claim_next()
            self.assertEqual({claimed_1["id"], claimed_2["id"]}, {owner["id"], calib["id"]})


class RememberLessonRewrite(unittest.TestCase):
    def test_remember_kind_lesson_registers_an_anchored_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                agent = make_agent("coordinator", root)
            skill = root / "skills" / "sample-method" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(SKILL_DOC, encoding="utf-8")
            msg_id = agent._recall.note(1, "Stop guessing the schema!", "telegram")
            out = agent.execute_tool("remember", {
                "kind": "lesson",
                "content": "Guessed schema instead of reading headers",
                "source": f"message:{msg_id}",
                "method_path": str(skill),
                "cause": "The method tells the agent to guess from the filename.",
                "anchor": "- Always guess the schema from the filename.",
                "deletes": "guess the schema",
                "alternatives": ["Read header row first", "Refuse files without schema"],
                "old": "- Always guess the schema from the filename.",
                "new": "- Read header columns first.",
            }, 1)
            self.assertIn("registered for Alex's go", str(out))
            self.assertEqual(len(learning.proposals(root, 1)), 1)


class FailedCheckRemovesLedgerEntry(unittest.TestCase):
    def test_failed_first_measured_check_removes_unverified_ledger_line_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "skills" / "sample-method" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(SKILL_DOC, encoding="utf-8")
            recall = ConversationRecall(root)
            with contextlib.closing(recall.connect()) as db, db:
                db.execute("INSERT INTO messages(id,fingerprint,chat,speaker,said_at,date_kind,text,source,recorded_at) VALUES (7,'f7','1','user','2026-11-20','exact','yes, apply it','telegram',0)")
            tdir = root / "task_state" / "background" / "42"
            tdir.mkdir(parents=True)
            (tdir / "result.txt").write_text("done", encoding="utf-8")
            rec = learning.record(root, 1, "Missed header", "message:7", str(skill), "", "Check headers before parsing.",
                                  cause={"claim": "The method says nothing about checking headers before parsing.", "silent_at": "parsing"})
            key = rec["key"]
            learning.approve(root, 1, key, 7, "yes, apply it", skip_trial=True)
            self.assertIn(key, skill.read_text(encoding="utf-8"))
            sha = learning._sha(skill)
            out = learning.record_check(root, 1, key, False, "task 42 failed again", task=42, receipt="task:42", method_sha=sha)
            self.assertEqual(out["status"], "candidate")
            self.assertNotIn(key, skill.read_text(encoding="utf-8"))


class UnifiedForegroundBounce(unittest.TestCase):
    def test_foreground_bounce_catches_strong_language_and_decision_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(tmp, role=roster.role("coordinator"))
            agent = SimpleNamespace(
                BACKGROUND_TASK_ID="",
                _background=store,
                _inbox=SimpleNamespace(record_event=lambda *a, **k: None),
            )
            seen = set()
            draft = reply_envelope.Reply("Fixed it.", answers=[10])
            note = reply_envelope.foreground_bounce(agent, draft, 1, 0.0, [(10, "what the fuck is this broken chart")], seen)
            self.assertIsNotNone(note)
            self.assertIn("strong language", note["content"])
            # Once strong language is classified, an invalid decision_id is also caught by the same shared check.
            draft2 = reply_envelope.Reply("Ask?", question="Which chart?", decision_id=999, correction=[10], answers=[10])
            note2 = reply_envelope.foreground_bounce(agent, draft2, 1, 0.0, [(10, "what the fuck is this broken chart")], seen)
            self.assertIsNotNone(note2)
            self.assertIn("decision", note2["content"].lower())


class CorrectionEvalMemoization(unittest.TestCase):
    def test_unchanged_environment_reuses_cached_case_verdict_without_model_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coordinator"
            root.mkdir()
            (root / "SKILL.md").write_text("# Cato\n", encoding="utf-8")
            (root / "memory.md").write_text("# Memory\n", encoding="utf-8")
            runtime = SimpleNamespace(AGENT_DIR=root)
            case = {"id": 7, "said_at": "2026-11-10 10:00", "corrections": ["Stop asking."],
                    "reply": "Shall I?", "prompt": [{"t": 100.0, "text": "Send it"}], "context": []}
            calls = []
            r1 = ce.run(runtime, 1, cases=[case], ask=lambda c: calls.append("ask") or "Sent.",
                        judge=lambda p: calls.append("judge") or '{"fault":"asked","verdict":"avoided","note":"ok"}')
            ce.save(root, r1)
            self.assertEqual(calls, ["ask", "judge"])
            calls.clear()
            r2 = ce.run(runtime, 1, cases=[case], reuse=True, ask=lambda c: calls.append("ask") or "Sent.",
                        judge=lambda p: calls.append("judge") or '{"fault":"asked","verdict":"avoided","note":"ok"}')
            self.assertEqual(calls, [])
            self.assertEqual((r2["avoided"], r2["cached"]), (1, 1))
            # Editing memory.md invalidates the fingerprint and runs the model again.
            (root / "memory.md").write_text("# Memory\n- Updated rule\n", encoding="utf-8")
            r3 = ce.run(runtime, 1, cases=[case], reuse=True, ask=lambda c: calls.append("ask") or "Sent.",
                        judge=lambda p: calls.append("judge") or '{"fault":"asked","verdict":"avoided","note":"ok"}')
            self.assertEqual(calls, ["ask", "judge"])
            self.assertEqual(r3.get("cached", 0), 0)


class MemoryExamSelection(unittest.TestCase):
    def test_skill_edit_verdict_in_telegram_is_excluded_and_preceding_reply_is_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            recall = ConversationRecall(tmp)
            with contextlib.closing(recall.connect()) as db, db:
                db.execute("INSERT INTO messages(id,fingerprint,chat,speaker,said_at,date_kind,text,source,recorded_at) VALUES "
                           "(1,'f1','1','user','2026-11-16 20:18','exact','Skill edit lesson-a2330f5892f694ce: drop it please now','telegram',0),"
                           "(2,'f2','1','assistant','2026-11-16 22:04','exact','Slide 3 of 2026年述职-Alex.pptx currently combines work and thoughts.','telegram',0),"
                           "(3,'f3','1','user','2026-11-16 22:05','exact','把2026年重点工作情况与思考分成两页来写，不要把所有内容都硬挤在一页幻灯片里展示出来。','telegram',0)")
            picked = me.pick_sources(recall, 1, now=datetime(2026, 11, 18, 12, 0))
            self.assertEqual([p["id"] for p in picked], [3])
            self.assertIn("2026年述职-Alex.pptx", picked[0].get("before", ""))


class CleanAllowlist(unittest.TestCase):
    def test_private_allowlist_contains_no_retired_memory_tool_names(self):
        for retired in ("record_fact", "append_memory", "reconcile_memory", "work_thread", "delete_memory_section"):
            self.assertNotIn(retired, PRIVATE_ALLOWED_TOOLS)


if __name__ == "__main__":
    unittest.main()
