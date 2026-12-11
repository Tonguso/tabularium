"""Acceptance tests for Phase 6: weekly pruning candidates, owner-gated retirement, and read-only rail ablations."""
from __future__ import annotations

from contextlib import closing
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tabularium.core import policy, roster
from tabularium.learning import learning


def _seed_owner_msg(root: Path, chat_id: int, msg_id: int, text: str) -> None:
    from tabularium.memory.conversation_recall import ConversationRecall

    recall = ConversationRecall(root)
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-{msg_id}", str(chat_id), "user", "2026-12-11", "exact", text, "telegram", 1796800000.0),
        )
    del recall


class WeeklyPruningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.coord = roster.role_of("coordinator").name
        self.root = self.home / self.coord
        (self.root / "task_state" / "background").mkdir(parents=True, exist_ok=True)
        self.skill = self.root / "skills" / "unused-basket" / "SKILL.md"
        self.skill.parent.mkdir(parents=True, exist_ok=True)
        self.skill.write_text("# Unused Basket\n\nBase prose.\n", encoding="utf-8")
        _seed_owner_msg(self.root, 1, 7, "Add a ledger note")
        _seed_owner_msg(self.root, 1, 8, "apply it, no trial needed")

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    def _create_applied_ledger_entry(self, applied_at: float) -> str:
        res = learning.record(
            self.root,
            1,
            "Rare corner note",
            "message:7",
            self.skill,
            "",
            "Check rare basket corner.",
            cause={
                "claim": "Skill is silent on rare basket corner.",
                "silent_at": "corner cases",
            },
        )
        key = res["key"]
        learning.approve(self.root, 1, key, 8, "apply it, no trial needed", skip_trial=True)
        learning._update(self.root, 1, key, lambda d: d["applied"].update(at=applied_at))
        return key

    # 6.1 & 6.2 Never-loaded ledger entry in 60 days is listed as retirement candidate; file stays untouched until owner says 'drop it'
    def test_never_loaded_entry_listed_and_untouched_until_owner_drop_it(self):
        from tabularium.learning import pruning

        now = 1796800000.0
        key = self._create_applied_ledger_entry(applied_at=now - 65 * 86400)

        # Initialize empty skill_uses.sqlite3 (0 loads in 60 days)
        uses_db = self.root / "task_state" / "skill_uses.sqlite3"
        with closing(sqlite3.connect(uses_db)) as db, db:
            db.execute("CREATE TABLE uses(skill TEXT, scope TEXT, ref TEXT, chat TEXT, at REAL)")

        before_sha = hashlib.sha256(self.skill.read_bytes()).hexdigest()
        candidates = pruning.retirement_candidates(self.root, 1, now=now)
        self.assertEqual([c["key"] for c in candidates], [key])
        self.assertIn("never_fired", candidates[0]["reasons"])
        self.assertEqual(candidates[0]["card_title"], f"Harness edit {key}: retire?")

        digest_txt = learning.digest(self.root, 1)
        self.assertIn(f"Harness edit {key}: retire?", digest_txt)

        # 6.2 File is 100% unchanged after weekly candidate computation and digest!
        self.assertEqual(hashlib.sha256(self.skill.read_bytes()).hexdigest(), before_sha)
        self.assertIn(f"- [{key}]", self.skill.read_text(encoding="utf-8"))

        # Only owner's `Harness edit <key>: drop it` retires and removes the ledger entry
        drop_line = f"Harness edit {key}: drop it."
        _seed_owner_msg(self.root, 1, 9, drop_line)
        outcome = learning.settle_go(self.root, 1, key, "drop it", 9, drop_line, store=None)
        self.assertIn("retired", outcome)
        self.assertNotIn(f"- [{key}]", self.skill.read_text(encoding="utf-8"))

    # 8.2 & 8.3 No measured effect (hurt >= helped after >=5 checks) and ledger ablation arm
    def test_no_measured_effect_candidate_and_ledger_ablation(self):
        from tabularium.learning import pruning

        now = 1796800000.0
        # Recent entry (10 days old, loaded 5 times) so never_fired does NOT trigger, but hurt=3 >= helped=2 (5 checks) DOES trigger
        key = self._create_applied_ledger_entry(applied_at=now - 10 * 86400)
        uses_db = self.root / "task_state" / "skill_uses.sqlite3"
        with closing(sqlite3.connect(uses_db)) as db, db:
            db.execute("CREATE TABLE uses(skill TEXT, scope TEXT, ref TEXT, chat TEXT, at REAL)")
            for i in range(5):
                db.execute("INSERT INTO uses(skill, scope, ref, chat, at) VALUES (?,?,?,?,?)", ("unused-basket", "fg", f"r{i}", "1", now - i * 3600))

        learning._update(self.root, 1, key, lambda d: d.update(helped=2, hurt=3))
        candidates = pruning.retirement_candidates(self.root, 1, now=now)
        self.assertEqual([c["key"] for c in candidates], [key])
        self.assertIn("no_measured_effect", candidates[0]["reasons"])

        # Ledger-entry ablation removes the entry in the ablated override arm without touching the live file
        ep = {"episode_id": "bg:1", "kind": "background", "agent": self.coord, "chat": "1", "created": now - 100, "task_type": "other", "request": "q", "context": "", "receipts": []}
        ablation = pruning.ablate_ledger_entry(
            self.root,
            1,
            key,
            [ep],
            driver=lambda episode, arm, srv, scr: {"status": "finished", "steps": 2, "tokens_in": 40, "tokens_out": 10, "final_output": "same"},
        )
        self.assertTrue(ablation["no_effect"])
        self.assertIn(f"- [{key}]", self.skill.read_text(encoding="utf-8"))

    # 6.3 RuntimePolicy rail ablations appear in report only and never create automatic proposals
    def test_rail_ablations_report_only_and_never_auto_propose(self):
        from tabularium.learning import pruning

        now = 1796800000.0
        before_lessons = learning._lessons(self.root, 1, learning.OPEN)
        episodes = [
            {"episode_id": f"bg:{i}", "kind": "background", "agent": self.coord, "chat": "1", "created": now - 100, "task_type": "other", "request": "q", "context": "", "receipts": []}
            for i in range(3)
        ]
        report = pruning.rail_ablation_report(
            self.root,
            episodes,
            rails=("no-promise-gate", "no-lesson-hints"),
            driver=lambda ep, arm, srv, scr: {"status": "finished", "steps": 3, "tokens_in": 50, "tokens_out": 20, "final_output": "ok"},
        )
        self.assertIn("no-promise-gate", report["rails"])
        self.assertIn("no-lesson-hints", report["rails"])
        self.assertIn("no-promise-gate", report["markdown"])
        # Zero proposals or candidates created by rail ablation!
        self.assertEqual(learning._lessons(self.root, 1, learning.OPEN), before_lessons)


if __name__ == "__main__":
    unittest.main()
