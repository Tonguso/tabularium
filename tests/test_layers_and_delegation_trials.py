"""Acceptance tests for Phase 3: layer registry (`layers.py`), delegation-contract trials, and gated brief observations."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tabularium.core import roster
from tabularium.delegation import delegation_contract
from tabularium.learning import learning


def _seed_owner_message(root: Path, chat_id: int, msg_id: int, text: str) -> None:
    from tabularium.memory.conversation_recall import ConversationRecall

    recall = ConversationRecall(root)
    with closing(sqlite3.connect(root / "task_state" / "conversation_recall.sqlite3")) as db, db:
        db.execute(
            "INSERT INTO messages(id, fingerprint, chat, speaker, said_at, date_kind, text, source, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (msg_id, f"fp-{msg_id}", str(chat_id), "user", "2026-12-11", "exact", text, "telegram", 1796800000.0),
        )
    del recall


class LayerRegistryAndDelegationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.coord_name = roster.role_of("coordinator").name
        self.eng_role = roster.role_of("engineer")
        self.root = self.home / self.coord_name
        (self.root / "task_state" / "background").mkdir(parents=True, exist_ok=True)
        (self.root / "skills" / "work-delegation" / "references" / "delegates").mkdir(parents=True, exist_ok=True)
        (self.root / "skills" / "work-delegation" / "references" / "briefs").mkdir(parents=True, exist_ok=True)
        (self.root / "SKILL.md").write_text(
            "# Coordinator Persona\n\nDirect and concise.\n\n## Lessons\n- [lesson-old] (2026-12-01) Check scope first.\n",
            encoding="utf-8",
        )
        (self.home / "POLICY.md").write_text("# Authority Policy\nNever send unapproved mail.\n", encoding="utf-8")
        (self.root / "routing.json").write_text(json.dumps({"enabled": True, "routes": []}), encoding="utf-8")
        self.card_path = (
            self.root / "skills" / "work-delegation" / "references" / "delegates" / f"{self.eng_role.short.lower()}.json"
        )
        self.card_path.write_text(
            json.dumps({"writable_paths": ["D:\\OldRoot"], "notes": " Run unit tests only. "}, indent=2),
            encoding="utf-8",
        )
        _seed_owner_message(self.root, 1, 7, "Fix the delegate card and brief rules")

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    # 3.1 Delegate card JSON edit accepted, POLICY.md / routing.json / outside paths / malformed JSON / non-ledger persona prose refused
    def test_layer_registry_accepts_delegate_card_json_and_refuses_excluded_or_bad_json(self):
        from tabularium.learning import layers

        cause = {
            "claim": "Card restricts tests to unit tests only.",
            "anchor": '"notes": " Run unit tests only. "',
            "deletes": "unit tests only",
            "alternatives": [
                'Set notes to "Run unit and integration suites."',
                'Set notes to "Run pytest suites."',
            ],
        }
        key = learning.propose(self.root, 1, "Delegate card omitted integration suites", "message:7", "engineering")
        res = learning.propose_change(
            self.root,
            1,
            key,
            self.card_path,
            '"notes": " Run unit tests only. "',
            '"notes": " Run unit and integration suites. "',
            cause=cause,
        )
        self.assertEqual(res["status"], "proposed")
        stored = learning.read(self.root, 1, key)
        self.assertEqual(stored["proposal"]["layer"], "delegation_contract")

        # Malformed JSON after replacement is refused
        key_bad = learning.propose(self.root, 1, "Broken JSON edit", "message:7", "engineering")
        with self.assertRaisesRegex(ValueError, "JSON|parse"):
            learning.propose_change(
                self.root,
                1,
                key_bad,
                self.card_path,
                '"notes": " Run unit tests only. "',
                '"notes": UNQUOTED_BROKEN_JSON',
                cause=cause,
            )

        # Excluded: POLICY.md, routing.json, outside registry, and SKILL.md prose outside ## Lessons
        for bad_target in (self.home / "POLICY.md", self.root / "routing.json", self.home / "outside_random.txt"):
            bad_target.write_text("Some rule text here.\n", encoding="utf-8") if not bad_target.exists() else None
            with self.assertRaises(ValueError):
                layers.target(self.root, bad_target, anchor="Some")

        with self.assertRaisesRegex(ValueError, "excluded|Lessons"):
            layers.target(self.root, self.root / "SKILL.md", anchor="Direct and concise.")

        # Inside ## Lessons of SKILL.md is allowed as identity_ledger
        hit = layers.target(self.root, self.root / "SKILL.md", anchor="Check scope first.")
        self.assertEqual(hit.name, "identity_ledger")

    # 3.2 GO parses Skill edit, Harness edit, and Harness release and settles through settle_go
    def test_go_parses_skill_harness_edit_and_harness_release_prefixes(self):
        for prefix in ("Skill edit", "Harness edit", "Harness release"):
            line = f"{prefix} lesson-42: apply it"
            m = learning.GO.match(line)
            self.assertIsNotNone(m, f"Failed to match: {line}")
            self.assertEqual(m.group(1), "lesson-42")
            self.assertEqual(m.group(2), "apply it")

        # Settle Harness edit drop it via settle_go
        cause = {
            "claim": "Card restricts tests to unit tests only.",
            "anchor": '"notes": " Run unit tests only. "',
            "deletes": "unit tests only",
            "alternatives": ['Set notes to "Run full suites."', 'Set notes to "Run pytest."'],
        }
        key = learning.propose(self.root, 1, "Card note update", "message:7", "engineering")
        learning.propose_change(
            self.root,
            1,
            key,
            self.card_path,
            '"notes": " Run unit tests only. "',
            '"notes": " Run full suites. "',
            cause=cause,
        )
        verdict_line = f"Harness edit {key}: drop it."
        _seed_owner_message(self.root, 1, 8, verdict_line)
        outcome = learning.settle_go(self.root, 1, key, "drop it", 8, verdict_line, store=None)
        self.assertIn("retired", outcome)
        self.assertEqual(learning.read(self.root, 1, key)["status"], "retired")

    # 3.3 append_lesson writes to observations.md, leaves retrieve_brief_guidance unchanged, and creates candidate lesson
    def test_append_lesson_writes_observations_and_creates_candidate_lesson(self):
        briefs_dir = self.root / "skills" / "work-delegation" / "references" / "briefs"
        (briefs_dir / "lessons.md").write_text(
            "# Approved brief lessons\n\n- 2026-12-01 vit req-approved (unmet items [1]): approved guidance rule\n",
            encoding="utf-8",
        )
        before_guidance = delegation_contract.retrieve_brief_guidance("vit", "engineering", "guidance", briefs_dir=briefs_dir)

        obs_path = delegation_contract.append_lesson(
            "req-unreviewed-99",
            "vit",
            "Should have specified python path explicitly",
            [1],
            briefs_dir=briefs_dir,
            agent_root=self.root,
            chat=1,
            task_id=101,
        )
        self.assertEqual(obs_path.name, "observations.md")
        self.assertIn("req-unreviewed-99", obs_path.read_text(encoding="utf-8"))

        after_guidance = delegation_contract.retrieve_brief_guidance("vit", "engineering", "guidance", briefs_dir=briefs_dir)
        self.assertEqual(before_guidance, after_guidance)
        self.assertNotIn("req-unreviewed-99", after_guidance)

        candidates = learning._lessons(self.root, 1, ("candidate",))
        self.assertEqual(len(candidates), 1)
        self.assertIn("req-unreviewed-99", candidates[0][1]["title"] + " " + candidates[0][1].get("content", ""))

    # 3.4 Delegation-contract trial links coordinator submit to delegate episode, checks brief rules, and replays delegate
    def test_delegation_contract_trial_links_delegate_episode_and_checks_briefs(self):
        from tabularium.learning import replay
        from tabularium.records.background_runtime import TaskStore

        eng_dir = self.home / self.eng_role.name
        (eng_dir / "task_state" / "background" / "205" / "task_state" / "actions").mkdir(parents=True, exist_ok=True)
        (eng_dir / "task_state" / "background" / "205" / "context.json").write_text(
            json.dumps({"request": "Implement parser", "context": ""}),
            encoding="utf-8",
        )
        (eng_dir / "task_state" / "background" / "205" / "result.txt").write_text(
            "Delivered parser with unit tests.",
            encoding="utf-8",
        )

        coord_store = TaskStore(self.root, roster.role_of("coordinator"))
        eng_store = TaskStore(eng_dir, self.eng_role)
        req_id = "coord-eng-501"
        with coord_store.db() as db:
            db.execute(
                "INSERT INTO tasks(id, chat, request, status, created, updated) VALUES (?,?,?,?,?,?)",
                (501, 1, "Coordinate parser build", "finished", 1796800000.0, 1796800100.0),
            )
            db.execute(
                "INSERT INTO delegations(task, request_id, agent, purpose, source, status, created, updated) VALUES (?,?,?,?,?,?,?,?)",
                (501, req_id, self.eng_role.handle, "build parser", "bg", "read", 1796800010.0, 1796800090.0),
            )
        with eng_store.db() as db:
            db.execute(
                "INSERT INTO tasks(id, chat, request, status, created, updated) VALUES (?,?,?,?,?,?)",
                (205, 1, "Implement parser", "finished", 1796800012.0, 1796800085.0),
            )
            if self.eng_role.request_table:
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {self.eng_role.request_table}(request_id TEXT PRIMARY KEY, digest TEXT, task INTEGER, deadline REAL, created REAL)"
                )
                db.execute(
                    f"INSERT INTO {self.eng_role.request_table}(request_id, digest, task, deadline, created) VALUES (?,?,?,?,?)",
                    (req_id, "d1", 205, 0.0, 1796800012.0),
                )
        replay.extract(eng_dir)

        linked = replay.find_delegate_episode(self.home, self.root, task_id=501, request_id=req_id)
        self.assertIsNotNone(linked)
        self.assertEqual(linked["episode_id"], "bg:205")

        good_items = [{"item": "Parser passes tests", "check": "pytest -q", "critical": True, "early": True}]
        bad_items = [{"item": "Missing early flag", "check": "pytest -q", "critical": True}]

        trial_res = replay.run_delegation_trial(
            self.home,
            coordinator_dir=self.root,
            delegate_episode=linked,
            card={"writable_paths": ["D:\\Allowed"]},
            baseline_submit={"agent": self.eng_role.handle, "brief": "Old brief", "output_path": "D:\\Disallowed\\out.py", "completion_items": bad_items},
            candidate_submit={"agent": self.eng_role.handle, "brief": "Clear scoped brief", "output_path": "D:\\Allowed\\out.py", "completion_items": good_items},
            delegate_driver=lambda ep, arm, brief, server, scratch: {
                "status": "finished",
                "steps": 2,
                "final_output": f"Delegate report for: {brief['brief']}",
            },
        )
        self.assertFalse(trial_res["baseline"]["rules_ok"])
        self.assertTrue(trial_res["candidate"]["rules_ok"])
        self.assertEqual(trial_res["candidate"]["delegate_outcome"]["status"], "finished")
        self.assertIn("Clear scoped brief", trial_res["candidate"]["delegate_report"])

    # 6.2 Multi-skill warning on proposal card: "cause may sit below the skill layer"
    def test_multi_skill_observations_warn_cause_may_sit_below_skill_layer(self):
        s1 = self.root / "skills" / "alpha" / "SKILL.md"
        s2 = self.root / "skills" / "beta" / "SKILL.md"
        s1.parent.mkdir(parents=True, exist_ok=True)
        s2.parent.mkdir(parents=True, exist_ok=True)
        s1.write_text("# Alpha\n\nCheck cache manually.\n", encoding="utf-8")
        s2.write_text("# Beta\n\nCheck cache manually.\n", encoding="utf-8")

        k_other = learning.propose(self.root, 1, "Failed in beta skill too", "message:7", "research")
        learning._update(self.root, 1, k_other, lambda d: d.update(observed_skill="beta/SKILL.md"))
        k_main = learning.propose(self.root, 1, "Failed in alpha skill", "message:7", "research")
        learning.propose_change(
            self.root,
            1,
            k_main,
            s1,
            "Check cache manually.",
            "Verify cache hash.",
            cause={
                "claim": "Manual check misses stale entries.",
                "anchor": "Check cache manually.",
                "deletes": "manually",
                "alternatives": ["Verify cache hash.", "Clear cache first."],
                "siblings": [{"method_path": str(s2), "current_text": "Check cache manually.", "new_text": "Verify cache hash."}],
            },
            explains=[k_main, k_other],
        )
        cards = learning.proposals(self.root, 1)
        self.assertEqual(len(cards), 1)
        self.assertIn("cause may sit below the skill layer", cards[0]["shown"])


if __name__ == "__main__":
    unittest.main()
