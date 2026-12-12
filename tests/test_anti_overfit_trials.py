"""Acceptance tests for Phase 4: tiered unseen episode sampling, extended `clean_pass`, and specificity critic."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tabularium.core import roster
from tabularium.learning import learning, replay, trials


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


class AntiOverfitTrialsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.coord = roster.role_of("coordinator").name
        self.root = self.home / self.coord
        (self.root / "task_state" / "background").mkdir(parents=True, exist_ok=True)
        self.skill = self.root / "skills" / "basket" / "SKILL.md"
        self.skill.parent.mkdir(parents=True, exist_ok=True)
        self.skill.write_text("# Basket Skill\n\nCompute weights from latest shares.\n", encoding="utf-8")
        _seed_owner_msg(self.root, 1, 7, "NVDA shares were stale on the rebalance")

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    def _seed_episode_pool(self, base_time: float = 1796800000.0) -> None:
        ep_dir = self.root / "task_state" / "replay" / "episodes"
        ep_dir.mkdir(parents=True, exist_ok=True)
        rows = []
        # 8 research episodes, 8 engineering episodes, 2 future look-ahead episodes, 1 stale (>120d) episode
        for i in range(8):
            rows.append(
                {
                    "episode_id": f"bg:res-{i}",
                    "kind": "background",
                    "agent": self.coord,
                    "chat": "1",
                    "created": base_time - (i + 1) * 3600,
                    "task_type": "research",
                    "request": f"Research task {i}",
                    "context": "",
                    "receipts": [],
                    "exposed_to": ["lesson-1:prop-old"] if i == 0 else [],
                }
            )
            rows.append(
                {
                    "episode_id": f"bg:eng-{i}",
                    "kind": "background",
                    "agent": self.coord,
                    "chat": "1",
                    "created": base_time - (i + 1) * 3600,
                    "task_type": "engineering",
                    "request": f"Engineering task {i}",
                    "context": "",
                    "receipts": [],
                    "exposed_to": [],
                }
            )
        rows.append(
            {
                "episode_id": "bg:future-1",
                "kind": "background",
                "agent": self.coord,
                "chat": "1",
                "created": base_time + 7200,
                "task_type": "research",
                "request": "Look-ahead future task",
                "context": "",
                "receipts": [],
                "exposed_to": [],
            }
        )
        rows.append(
            {
                "episode_id": "bg:stale-1",
                "kind": "background",
                "agent": self.coord,
                "chat": "1",
                "created": base_time - 130 * 86400,
                "task_type": "research",
                "request": "Too old task",
                "context": "",
                "receipts": [],
                "exposed_to": [],
            }
        )
        (ep_dir / "2026-12.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # 4.1 Unseen sampling: excludes origin, exposed, look-ahead, >120d; deterministic by seed; revision draws disjoint set; tiered sizes
    def test_unseen_sampling_exclusions_determinism_and_tiered_sizing(self):
        t_src = 1796800000.0
        self._seed_episode_pool(t_src)

        # Tier 'text' defaults to fast sample size (4), stratified half research / half other
        draw1 = trials.sample_unseen_episodes(
            self.root,
            lesson_key="lesson-1",
            proposal_hash="prop-v1",
            origin_ids=("bg:res-1",),
            source_created=t_src,
            task_types=("research",),
            tier="text",
            now=t_src,
        )
        draw1_repeat = trials.sample_unseen_episodes(
            self.root,
            lesson_key="lesson-1",
            proposal_hash="prop-v1",
            origin_ids=("bg:res-1",),
            source_created=t_src,
            task_types=("research",),
            tier="text",
            now=t_src,
        )
        ids1 = [e["episode_id"] for e in draw1]
        self.assertEqual(ids1, [e["episode_id"] for e in draw1_repeat])
        self.assertEqual(len(ids1), trials.UNSEEN_FAST_N)
        self.assertNotIn("bg:res-1", ids1)  # origin excluded
        self.assertNotIn("bg:res-0", ids1)  # previously exposed to lesson-1 excluded
        self.assertNotIn("bg:future-1", ids1)  # look-ahead excluded
        self.assertNotIn("bg:stale-1", ids1)  # >120d excluded

        # Stratified: 2 research + 2 non-research
        res_count = sum(1 for e in draw1 if e["task_type"] == "research")
        self.assertEqual(res_count, 2)

        # Persist exposure and draw for revised wording prop-v2 -> disjoint set!
        trials.record_unseen_exposure(self.root, ids1, lesson_key="lesson-1", proposal_hash="prop-v1")
        draw2 = trials.sample_unseen_episodes(
            self.root,
            lesson_key="lesson-1",
            proposal_hash="prop-v2",
            origin_ids=("bg:res-1",),
            source_created=t_src,
            task_types=("research",),
            tier="code",
            now=t_src,
        )
        ids2 = [e["episode_id"] for e in draw2]
        self.assertEqual(len(ids2), trials.UNSEEN_N)
        self.assertTrue(set(ids1).isdisjoint(set(ids2)))

    # 4.2 Extended clean_pass: own case passes + unseen hurt fails; own case passes + unseen neutral passes; >50% candidate divergence inconclusive
    def test_clean_pass_fails_when_unseen_sample_regresses_and_passes_when_neutral(self):
        base_record = {
            "folder": str(self.root / "task_state" / "trials" / "lesson-9" / "run1"),
            "cases": [{"id": "lesson-9-case", "requirements": [{"id": "r1"}]}],
            "outcomes": [
                {"case": "lesson-9-case", "arm": "baseline", "attempt": 1, "status": "finished", "grade": {"passed": False, "quality": 0.0}},
                {"case": "lesson-9-case", "arm": "variant", "attempt": 1, "status": "finished", "grade": {"passed": True, "quality": 1.0}},
            ],
        }
        # Neutral unseen sample -> clean_pass True
        neutral = {
            **base_record,
            "unseen_replay": {
                "metrics": {"steps": {"mean_delta": 0.1, "significant": False}, "refusals": {"mean_delta": 0.0, "significant": False}},
                "judge": {"wins": 2, "ties": 2, "losses": 0, "calibrated": True},
                "baseline_diverged_share": 0.0,
                "candidate_diverged_share": 0.25,
            },
        }
        self.assertTrue(trials.clean_pass(neutral))

        # Unseen sample regresses on calibrated judge losses > wins + TIE_MARGIN -> clean_pass False
        judge_hurt = {
            **base_record,
            "unseen_replay": {
                "metrics": {"steps": {"mean_delta": 0.0, "significant": False}},
                "judge": {"wins": 0, "ties": 1, "losses": 3, "calibrated": True},
                "baseline_diverged_share": 0.0,
                "candidate_diverged_share": 0.0,
            },
        }
        self.assertFalse(trials.clean_pass(judge_hurt))

        # Unseen sample regresses on refusals beyond A/A floor -> clean_pass False
        metric_hurt = {
            **base_record,
            "unseen_replay": {
                "metrics": {"refusals": {"mean_delta": 1.5, "significant": True}},
                "judge": {"wins": 1, "ties": 3, "losses": 0, "calibrated": True},
                "baseline_diverged_share": 0.0,
                "candidate_diverged_share": 0.0,
            },
        }
        self.assertFalse(trials.clean_pass(metric_hurt))

        # >50% unseen divergence on candidate only -> inconclusive (clean_pass False)
        div_heavy = {
            **base_record,
            "unseen_replay": {
                "metrics": {},
                "judge": None,
                "baseline_diverged_share": 0.1,
                "candidate_diverged_share": 0.75,
            },
        }
        self.assertTrue(trials.unseen_inconclusive(div_heavy))
        self.assertFalse(trials.clean_pass(div_heavy))

    # 4.4 Specificity critic flags origin-only ticker (NVDA) and checks strict cross-provider schema
    def test_specificity_critic_flags_origin_only_ticker_and_validates_schema(self):
        schema = trials.CRITIC_SCHEMA
        self.assertEqual(set(schema["properties"].keys()), set(schema["required"]))
        self.assertIs(schema["additionalProperties"], False)

        det = trials.deterministic_specificity(
            new_text="Always verify NVDA float shares in 2026-12-11_rebalance.csv before weight calc.",
            origin_texts=["User reported NVDA float shares in 2026-12-11_rebalance.csv were stale."],
            other_case_texts=[
                "Verify constituent float shares before computing index weights.",
                "Check corporate action divisors across semiconductor constituents.",
            ],
        )
        self.assertIn("NVDA", det["origin_only_terms"])
        self.assertIn("2026-12-11_rebalance.csv", det["origin_only_terms"])
        self.assertTrue(det["flagged"])

        # A rule shares ordinary words with the lesson it came from; that is not specificity
        plain = trials.deterministic_specificity(
            new_text="Verify float shares before computing weights.",
            origin_texts=["Float shares were stale when computing weights; verify them first."],
            other_case_texts=[],
        )
        self.assertEqual(plain, {"flagged": False, "origin_only_terms": []})

        # Proposal created with origin mentioning NVDA stores deterministic critic result on proposal
        key = learning.propose(self.root, 1, "NVDA float shares were stale in basket build", "message:7", "basket_build")
        learning.propose_change(
            self.root,
            1,
            key,
            self.skill,
            "Compute weights from latest shares.",
            "Check NVDA shares first.",
            cause={
                "claim": "Rule did not verify shares.",
                "anchor": "Compute weights from latest shares.",
                "deletes": "Compute weights from latest",
                "alternatives": ["Check NVDA shares first.", "Verify float shares first."],
            },
        )
        rec = learning.read(self.root, 1, key)
        critic = rec["proposal"].get("critic") or {}
        self.assertIn("NVDA", critic.get("specific_terms", []))
        self.assertTrue(critic.get("case_specific"))

    # 4.5 Trials run by default on 'apply it'; only 'apply it, no trial needed' skips them
    def test_trials_run_by_default_on_apply_it(self):
        from tabularium.records.background_runtime import TaskStore

        store = TaskStore(self.root, roster.role_of("coordinator"))
        key = learning.propose(self.root, 1, "Float shares must be verified before weights", "message:7", "basket_build")
        learning.propose_change(
            self.root,
            1,
            key,
            self.skill,
            "Compute weights from latest shares.",
            "Verify float shares first.",
            cause={
                "claim": "Rule assumed shares were fresh.",
                "anchor": "Compute weights from latest shares.",
                "deletes": "Compute weights from latest",
                "alternatives": ["Verify float shares first.", "Cross-check share count."],
            },
        )
        _seed_owner_msg(self.root, 1, 9, f"Skill edit {key}: apply it.")
        outcome = learning.settle_go(self.root, 1, key, "apply it", 9, f"Skill edit {key}: apply it.", store)
        # Must NOT have applied directly to self.skill without trial!
        self.assertEqual(learning.read(self.root, 1, key)["status"], "proposed")
        self.assertIn("Compute weights from latest shares.", self.skill.read_text(encoding="utf-8"))
        self.assertTrue("calibrating" in outcome or "trial" in outcome)


if __name__ == "__main__":
    unittest.main()
