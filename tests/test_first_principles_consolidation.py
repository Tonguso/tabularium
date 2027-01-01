"""First-principles regression suite for 0.9.25 architectural consolidation:
1. Unified per-agent `usage_events` table (`task` column) eliminating per-task `inbox.sqlite3` sprawl and `_USAGE_DB_CACHE`.
2. Non-mutating `worker_lease.busy()`, active-only drain checks, resurrected zombie-lock cleanup, and 24h trial scratch pruning.
3. Shared `<home>/skills` and `<home>/scripts` layer across learning roles with strict `private`-role exclusion and legacy path resolution.
4. Single `specialist_client` delegation contract with pass-through `research_client.py` / `work_client.py` shims deleted.
5. Unified `sqlite_db.connect` across all `src/tabularium/` modules and removal of dead functions/helpers.
"""
from __future__ import annotations

import ast
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import agent_harness  # noqa: F401
from agent_harness import make_agent
from tabularium.core import agent_runtime, boundary, roster
from tabularium.delegation import delegate_local, specialist_client
from tabularium.learning import layers, learning, regression
from tabularium.memory import memory_store, semantic_index
from tabularium.ops import operations, retention
from tabularium.records import task_cost, worker_lease


WORK = [{"item": "Deliver output", "check": "Verified", "critical": True}]


class FirstPrinciplesConsolidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.coord_name = roster.role_of("coordinator").name
        self.lib_name = roster.role_of("librarian").name
        self.eng_name = roster.role_of("engineer").name
        self.priv_name = roster.role_of("private").name
        for name in (self.coord_name, self.lib_name, self.eng_name, self.priv_name):
            (self.home / name).mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        import gc

        gc.collect()
        self.tmp.cleanup()

    def test_1_worker_usage_writes_to_single_agent_inbox_without_per_task_sqlite_sprawl(self):
        coord_dir = self.home / self.coord_name
        fg = make_agent(self.coord_name, coord_dir, background=False)
        tid = fg._background.start(1, "Build summary workbook", "", completion_items=WORK)["id"]
        task_dir = fg._background.directory(tid)

        # Build a real worker inbox pointing at task_dir with owner_directory=coord_dir
        worker_inbox = agent_runtime.DurableInbox(
            task_dir,
            lambda *_: None,
            owner_directory=coord_dir,
            worker_task=tid,
        )
        # Worker must NOT create a separate per-task inbox.sqlite3!
        self.assertFalse((task_dir / "task_state" / "inbox.sqlite3").exists(), "Worker created per-task inbox.sqlite3!")

        fg._inbox.record_event(
            "response", "claude-sonnet-5", "api", "anthropic",
            {"input_tokens": 1000, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 50},
            role="foreground",
        )
        worker_inbox.record_event(
            "response", "gpt-6.3-astra", "subscription", "openai",
            {"input_tokens": 2500, "input_tokens_details": {"cached_tokens": 500, "cache_write_tokens": 0}, "output_tokens": 120},
            role="worker",
        )
        worker_inbox.record_event("tool_started")
        self.assertFalse((task_dir / "task_state" / "inbox.sqlite3").exists(), "record_event created per-task inbox.sqlite3!")

        # Task-specific readers see ONLY task `tid`'s events from the single agent inbox.sqlite3
        sp = task_cost.spend(task_dir)
        self.assertEqual(sp["turns"], 1)
        self.assertEqual(sp["input_total"], 2500)
        self.assertEqual(sp["output"], 120)
        self.assertEqual(sp["pending_tools"], 1)
        self.assertEqual(task_cost.providers(task_dir), ["openai"])
        self.assertIn("openai/subscription 1 turns", fg._background.route_line(tid))
        gen = regression.generation_usage(task_dir)
        self.assertEqual(gen["input_total"], 2500)
        self.assertEqual(gen["routes"], [{"provider": "openai", "model": "gpt-6.3-astra", "billing": "subscription"}])

        # Legacy per-task inbox.sqlite3 consolidates idempotently into the agent inbox and cleans up its file
        legacy_tid = 99
        legacy_db = coord_dir / "task_state" / "background" / str(legacy_tid) / "task_state" / "inbox.sqlite3"
        legacy_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.execute(
                "CREATE TABLE usage_events (id INTEGER PRIMARY KEY, job INTEGER, created REAL, kind TEXT, "
                "provider TEXT, model TEXT, billing TEXT, role TEXT, metrics TEXT)"
            )
            db.execute(
                "INSERT INTO usage_events(job,created,kind,provider,model,billing,role,metrics) VALUES (?,?,?,?,?,?,?,?)",
                (1, time.time(), "response", "anthropic", "claude-opus-5-5", "api", "worker",
                 json.dumps({"input_total": 400, "input_uncached": 400, "cache_read": 0, "cache_write": 0, "output": 30})),
            )
        moved = agent_runtime.DurableInbox.consolidate_worker_usage(coord_dir)
        self.assertEqual(moved, 1)
        self.assertFalse(legacy_db.exists(), "Legacy per-task inbox.sqlite3 was not removed after consolidation!")
        self.assertEqual(task_cost.spend(coord_dir / "task_state" / "background" / str(legacy_tid))["input_total"], 400)

        # Dashboard and operations read both foreground and worker usage from the single DB without _USAGE_DB_CACHE
        import tabularium.dashboard.server as dserver
        self.assertFalse(hasattr(dserver, "_USAGE_DB_CACHE"), "_USAGE_DB_CACHE band-aid still present in server.py!")
        with patch.object(dserver, "ROOT", self.home):
            groups, recent = dserver.usage(self.coord_name)
        self.assertGreaterEqual(sum(g["calls"] for g in groups), 3)
        self.assertIsNotNone(recent)

    def test_2_worker_lease_busy_never_creates_zombie_folders_and_retention_cleans_resurrected_locks(self):
        ghost = self.home / "nonexistent_task_dir" / "worker.lock"
        self.assertFalse(worker_lease.busy(ghost))
        self.assertFalse(ghost.parent.exists(), "worker_lease.busy() created a zombie directory on disk!")

        now = time.time()
        coord_bg = self.home / self.coord_name / "task_state" / "background"
        (coord_bg / "archive").mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(coord_bg / "jobs.sqlite3")) as db, db:
            db.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status TEXT)")
            db.executemany(
                "INSERT INTO tasks VALUES (?,?)",
                [(7, "finished"), (8, "finished"), (9, "finished")],
            )
        # Task 7: already archived (`archive/7.zip` exists) + resurrected zombie folder holding only `worker.lock`
        (coord_bg / "archive" / "7.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        (coord_bg / "7").mkdir(parents=True)
        (coord_bg / "7" / "worker.lock").write_bytes(b"")

        # Task 8: settled 2-day-old `[Evaluation ...]` trial scratch folder -> pruned after 24h without waiting 14 days
        (coord_bg / "8").mkdir(parents=True)
        (coord_bg / "8" / "context.json").write_text(json.dumps({"trial": {"cohort": "c"}}), encoding="utf-8")
        (coord_bg / "8" / "result.txt").write_text("trial output", encoding="utf-8")
        old_ts = now - 2 * 86400
        for p in (coord_bg / "8" / "context.json", coord_bg / "8" / "result.txt", coord_bg / "8"):
            os.utime(p, (old_ts, old_ts))

        # Task 9: 2-day-old real owner task -> kept intact until 14 days
        (coord_bg / "9").mkdir(parents=True)
        (coord_bg / "9" / "context.json").write_text(json.dumps({"context": "real task"}), encoding="utf-8")
        (coord_bg / "9" / "result.txt").write_text("real output", encoding="utf-8")
        for p in (coord_bg / "9" / "context.json", coord_bg / "9" / "result.txt", coord_bg / "9"):
            os.utime(p, (old_ts, old_ts))

        retention.sweep_tasks(self.home, now)
        self.assertFalse((coord_bg / "7").exists(), "Resurrected worker.lock zombie folder was not cleaned!")
        self.assertFalse((coord_bg / "8").exists(), "2-day-old finished trial scratch folder was not pruned!")
        self.assertTrue((coord_bg / "9").exists(), "2-day-old real owner task folder must be kept!")

    def test_3_shared_home_skills_and_scripts_discovered_by_learning_roles_and_excluded_from_private_role(self):
        shared_skill = self.home / "skills" / "shared-deck-style" / "SKILL.md"
        shared_skill.parent.mkdir(parents=True, exist_ok=True)
        shared_skill.write_text(
            "---\nname: shared-deck-style\ndescription: Unified deck rules\n---\n\n# Shared Deck Style\n- Keep one chart per slide.\n",
            encoding="utf-8",
        )
        shared_script = self.home / "scripts" / "shared_helper.py"
        shared_script.parent.mkdir(parents=True, exist_ok=True)
        shared_script.write_text("VALUE = 42\n", encoding="utf-8")

        coord = make_agent(self.coord_name, self.home / self.coord_name)
        lib = make_agent(self.lib_name, self.home / self.lib_name)
        eng = make_agent(self.eng_name, self.home / self.eng_name)
        priv = make_agent(self.priv_name, self.home / self.priv_name)

        for ag in (coord, lib, eng):
            self.assertIn("shared-deck-style", ag.discover_skills())
            self.assertIn("Keep one chart per slide.", ag.tool_skill("shared-deck-style", 1))
            self.assertIsNone(boundary.refusal(ag, shared_skill, write=False))
            self.assertIsNone(boundary.refusal(ag, shared_script, write=False))
            self.assertIsNotNone(boundary.refusal(ag, shared_skill, write=True))

        # Private role never inherits shared work-agent skills or scripts
        self.assertNotIn("shared-deck-style", priv.discover_skills())
        self.assertIsNotNone(boundary.refusal(priv, shared_skill, write=False))
        self.assertIsNotNone(boundary.refusal(priv, shared_script, write=False))

        # Agent-local override wins over shared skill when present
        local_override = self.home / self.coord_name / "skills" / "shared-deck-style" / "SKILL.md"
        local_override.parent.mkdir(parents=True, exist_ok=True)
        local_override.write_text(
            "---\nname: shared-deck-style\ndescription: Coordinator override\n---\n\n# Coordinator Override\n",
            encoding="utf-8",
        )
        self.assertIn("Coordinator Override", coord.discover_skills()["shared-deck-style"]["body"])
        self.assertIn("Keep one chart per slide.", eng.discover_skills()["shared-deck-style"]["body"])
        local_override.unlink()
        local_override.parent.rmdir()

        # Layer registry and legacy stored lesson paths resolve `<agent>/skills/<name>` -> `<home>/skills/<name>`
        lyr = layers.target(self.home / self.coord_name, shared_skill, repo_root=self.home)
        self.assertEqual(lyr.name, "skill")
        resolved = learning.resolve_skill_path(
            self.home / self.coord_name,
            self.home / self.coord_name / "skills" / "shared-deck-style" / "SKILL.md",
        )
        self.assertEqual(resolved, shared_skill.resolve())

    def test_4_specialist_client_is_single_delegation_entry_and_shims_are_deleted(self):
        deleg_dir = Path(specialist_client.__file__).resolve().parent
        self.assertFalse((deleg_dir / "research_client.py").exists(), "Pass-through shim research_client.py still exists!")
        self.assertFalse((deleg_dir / "work_client.py").exists(), "Pass-through shim work_client.py still exists!")

        with patch("tabularium.paths.home", return_value=self.home), patch.object(delegate_local, "_home", return_value=self.home):
            eng_role = roster.role_of("engineer")
            resp, rc = delegate_local.invoke_inprocess(
                eng_role.handle,
                "submit",
                request={
                    "request_id": "req-single-client-1",
                    "title": "Test unified client",
                    "question": "Verify single specialist_client dispatch",
                    "scope": "unit test",
                    "allowed_paths": [str(self.home / self.eng_name)],
                    "privacy_constraints": "local",
                    "acceptance_criteria": "queued",
                    "output_requirements": "status",
                    "completion_items": WORK,
                },
            )
            self.assertEqual(rc, 0, resp)
            self.assertEqual(resp["status"], "queued")
            st, rc2 = delegate_local.invoke_inprocess(eng_role.handle, "status", request_id="req-single-client-1")
            self.assertEqual(rc2, 0)
            self.assertEqual(st["status"], "queued")

    def test_5_persistent_sqlite_connections_use_unified_sqlite_db_and_dead_helpers_removed(self):
        src_root = Path(specialist_client.__file__).resolve().parents[1]
        offenders = []
        for p in sorted(src_root.rglob("*.py")):
            if p.name == "sqlite_db.py":
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "sqlite3"
                    and node.func.attr == "connect"
                ):
                    offenders.append(f"{p.relative_to(src_root).as_posix()}:{node.lineno}")
        self.assertEqual(offenders, [], f"Raw sqlite3.connect calls remain outside sqlite_db.py: {offenders}")
        self.assertFalse(hasattr(memory_store, "delete_section"), "Dead memory_store.delete_section still exists!")
        self.assertFalse(hasattr(semantic_index, "unindexed"), "Dead semantic_index.unindexed still exists!")


if __name__ == "__main__":
    unittest.main()
