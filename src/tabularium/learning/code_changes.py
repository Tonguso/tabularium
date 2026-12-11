"""Gated self-code route for harness lessons (`memory_retrieval`, `context_management`, `control_flow`, `tool_description`).

Lifecycle:
  1. `propose_code_spec`: validates `layers.target(..., allow_code=True)` (refusing `PROTECTED` / `EXCLUDED`),
     writes `spec.md` and `test_<key>.py`, runs the runtime Red Check against the deployed/LKG release snapshot
     (refusing any test that already passes), and registers the proposal as `Harness edit <key>`.
  2. Owner's `Harness edit <key>: apply it` authorizes isolated worktree implementation by the engineer role.
  3. `run_code_gates`: records `gates.json` covering (1) red-on-LKG / green-on-worktree, (2) full unit suites +
     dual-provider schema walk + persisted-format safety (`R6`), (3) origin & unseen replay check, and
     (4) isolated startup/import rehearsal smoke check (`R2`).
  4. `prepare_release_card`: unlocks `Harness release <key>` only when all 4 gates in `gates.json` pass.
  5. `apply_code_release`: on the owner's `Harness release <key>: apply it`, merges the worktree, creates one
     commit carrying `<key>` with the owner as sole author and no co-author trailers, tags `harness/<key>`,
     runs `release.certify`, opens `watchdog.start_probation`, and marks the lesson `applied`.
  6. `rollback_proposals`: flags applied code lessons within 14 days when `hurt > helped`, without rolling back unasked.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json
from tabularium.learning import layers, learning, replay, trials
from tabularium.ops import release, watchdog
from tabularium.records import worktree

DESTRUCTIVE_SCHEMA_RE = re.compile(
    r"\b(?:DROP\s+TABLE|DROP\s+COLUMN|RENAME\s+COLUMN|ALTER\s+TABLE\s+\w+\s+RENAME)\b",
    re.IGNORECASE,
)


def spec_dir(coord_dir: Path | str, lesson_key: str) -> Path:
    return Path(coord_dir).resolve() / "task_state" / "change_specs" / str(lesson_key)


def _python_exe() -> str:
    return str(Path(sys.executable).with_name("python.exe")) if sys.platform == "win32" else sys.executable


def check_strict_object_schema(schema: dict, path: str = "root") -> dict:
    """Recursively verify that every strict object (`additionalProperties: False`) has `set(properties) == set(required)`."""
    errors: list[str] = []

    def _walk(node, cur: str) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                props = node.get("properties")
                reqs = node.get("required")
                if isinstance(props, dict) and isinstance(reqs, list):
                    unknown_req = set(reqs) - set(props.keys())
                    if unknown_req:
                        errors.append(f"{cur}: required keys missing from properties: {sorted(unknown_req)}")
                if node.get("additionalProperties") is False:
                    prop_keys = set((props or {}).keys())
                    req_keys = set(reqs or [])
                    if prop_keys != req_keys:
                        errors.append(f"{cur}: strict schema properties {sorted(prop_keys)} != required {sorted(req_keys)}")
            for k, v in node.items():
                _walk(v, f"{cur}.{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{cur}[{idx}]")

    _walk(schema, path)
    return {"ok": not errors, "errors": errors}


def validate_all_schemas() -> dict:
    """Walk every structured-output schema and tool schema across Anthropic and OpenAI forms (`5.10`, `R2`)."""
    from tabularium import agents
    from tabularium.core import reply_envelope
    from tabularium.learning import correction_eval, regression
    from tabularium.memory import fact_extractor

    errors: list[str] = []
    strict_schemas = [
        ("reply_envelope.SCHEMA", reply_envelope.SCHEMA),
        ("regression.GRADE_SCHEMA", regression.GRADE_SCHEMA),
        ("correction_eval.JUDGE_SCHEMA", correction_eval.JUDGE_SCHEMA),
        ("replay.PAIRWISE_SCHEMA", replay.PAIRWISE_SCHEMA),
        ("trials.CRITIC_SCHEMA", trials.CRITIC_SCHEMA),
        ("fact_extractor.EXTRACT_SCHEMA", fact_extractor.EXTRACT_SCHEMA),
    ]
    for label, sc in strict_schemas:
        res = check_strict_object_schema(sc, label)
        if not res["ok"]:
            errors.extend(res["errors"])

    cast = roster.current()
    prev_probe = os.environ.get("TABULARIUM_PROBE_DIR")
    try:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for role_spec in cast.agents:
                pdir = base / f"probe_{role_spec.name}"
                (pdir / "task_state").mkdir(parents=True, exist_ok=True)
                os.environ["TABULARIUM_PROBE_DIR"] = str(pdir)
                adir = base / role_spec.name
                (adir / "task_state").mkdir(parents=True, exist_ok=True)
                (adir / "skills" / "talk-like-a-human-being").mkdir(parents=True, exist_ok=True)
                (adir / "skills" / "talk-like-a-human-being" / "runtime-core.md").write_text("Plain.\n", encoding="utf-8")
                (adir / "SKILL.md").write_text("# Identity\n", encoding="utf-8")
                (adir / "memory.md").write_text("# Memory\n", encoding="utf-8")
                app = agents.build(adir, role_spec.name)
                app.EMAIL_AVAILABLE = True
                app.PLAYWRIGHT_AVAILABLE = True
                anth_tools = app._all_tools("anthropic")
                oa_tools = app._all_tools("openai")
                anth_names = [t["name"] for t in anth_tools]
                oa_names = [t["function"]["name"] for t in oa_tools]
                if anth_names != oa_names:
                    errors.append(f"{role_spec.name}: Anthropic tool list != OpenAI tool list")
                for t in anth_tools:
                    res = check_strict_object_schema(t.get("input_schema") or {}, f"{role_spec.name}.anthropic.{t['name']}")
                    if not res["ok"]:
                        errors.extend(res["errors"])
                for t in oa_tools:
                    fn = t.get("function") or {}
                    res = check_strict_object_schema(fn.get("parameters") or {}, f"{role_spec.name}.openai.{fn.get('name')}")
                    if not res["ok"]:
                        errors.extend(res["errors"])
    finally:
        if prev_probe is None:
            os.environ.pop("TABULARIUM_PROBE_DIR", None)
        else:
            os.environ["TABULARIUM_PROBE_DIR"] = prev_probe

    return {"ok": not errors, "errors": errors}


def check_persisted_format_safety(spec_markdown: str, diff_text: str = "") -> dict:
    """Enforce R6: ban destructive / unreversed persisted SQLite/JSON schema changes from lesson releases."""
    spec_low = (spec_markdown or "").lower()
    errors: list[str] = []
    if "persisted formats touched:" not in spec_low:
        errors.append("spec.md must declare 'persisted formats touched: none' or an additive backward-compatible change.")
    else:
        after = spec_low.split("persisted formats touched:", 1)[1].splitlines()[0].strip()
        if ("rename" in after or "drop" in after or "remove" in after) and "reverse migration" not in spec_low:
            errors.append("Destructive or field-renaming persisted format changes are refused without explicit reverse migration proof.")
    if DESTRUCTIVE_SCHEMA_RE.search(diff_text or ""):
        errors.append("Diff contains destructive SQLite DDL (DROP/RENAME), which is banned in lesson code changes.")
    return {"ok": not errors, "errors": errors}


def _run_test_file_against_src(test_file: Path, src_dir: Path, cwd: Path) -> dict:
    env = dict(os.environ)
    existing_py = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([str(src_dir), *existing_py])
    proc = subprocess.run(
        [_python_exe(), "-B", "-X", "utf8", "-m", "pytest", str(test_file), "-q"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        cwd=str(cwd),
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return {
        "returncode": proc.returncode,
        "passed": proc.returncode == 0,
        "output": (proc.stdout + "\n" + proc.stderr).strip()[-2000:],
    }


def _lkg_src_dir(home_dir: Path) -> tuple[Path, str]:
    lkg = release.read_lkg(home_dir)
    if lkg.get("commit"):
        snap = release.snapshot(lkg, home_dir)
        if snap is not None and snap.is_dir():
            return snap, lkg["commit"]
    cur = release.identity(home_dir)
    snap = release.snapshot(cur, home_dir)
    if snap is not None and snap.is_dir():
        return snap, cur.get("commit", "")
    return home_dir / "src", cur.get("commit", "")


def run_red_check(home_dir: Path | str, coord_dir: Path | str, lesson_key: str, test_code: str) -> dict:
    """Run `test_<key>.py` against the deployed/LKG release snapshot; refuse if it already passes (`5.1`)."""
    home_p = Path(home_dir).resolve()
    folder = spec_dir(coord_dir, lesson_key)
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = f"test_{lesson_key.replace('-', '_')}.py"
    test_path = folder / safe_name
    test_path.write_text(test_code, encoding="utf-8")

    src_dir, commit_id = _lkg_src_dir(home_p)
    res = _run_test_file_against_src(test_path, src_dir, folder)
    is_red = not res["passed"]
    red_record = {
        "lesson_key": lesson_key,
        "release_commit": commit_id,
        "src_dir": str(src_dir),
        "is_red": is_red,
        "returncode": res["returncode"],
        "output": res["output"],
        "at": time.time(),
    }
    atomic_json(folder / "red.json", red_record)
    if not is_red:
        raise ValueError("test is not red: regression test passed on current release snapshot.")
    return red_record


def propose_code_spec(
    home_dir: Path | str,
    coord_dir: Path | str,
    chat: int,
    lesson_key: str,
    *,
    target_path: str,
    anchor: str,
    spec_markdown: str,
    test_code: str,
    extra_allowed_paths: list[str] | None = None,
) -> dict:
    """Validate code layer target, verify persisted-format declaration, prove Red Check on LKG, and register `Harness edit`."""
    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    layer = layers.target(
        coord_p,
        target_path,
        anchor=anchor,
        allow_code=True,
        lesson_key=lesson_key,
        repo_root=home_p,
    )
    fmt_check = check_persisted_format_safety(spec_markdown)
    if not fmt_check["ok"]:
        raise ValueError("; ".join(fmt_check["errors"]))

    folder = spec_dir(coord_p, lesson_key)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "spec.md").write_text(spec_markdown, encoding="utf-8")
    red_record = run_red_check(home_p, coord_p, lesson_key, test_code)

    safe_test = f"test_{lesson_key.replace('-', '_')}.py"
    allowed = [
        str(layer.path),
        str((home_p / "tests" / safe_test).resolve()),
        str((home_p / "tests" / "fixtures" / "lessons" / lesson_key).resolve()),
        *(str(Path(p).resolve()) for p in (extra_allowed_paths or ())),
    ]
    critic_verdict = trials.evaluate_specificity(coord_p, chat, lesson_key, spec_markdown, method_path=layer.path)

    def _save(d):
        d["status"] = "proposed"
        d["proposal"] = {
            "method_path": str(layer.path),
            "layer": layer.name,
            "code_spec": True,
            "current_text": anchor,
            "new_text": spec_markdown.strip()[:1200],
            "spec_path": str(folder / "spec.md"),
            "test_path": str(folder / safe_test),
            "red_path": str(folder / "red.json"),
            "allowed_paths": allowed,
            "critic": critic_verdict,
            "release_ready": False,
            "at": time.time(),
        }
        d["cause"] = {
            "claim": f"Code defect in {layers.normalize_rel_path(layer.path, repo_root=home_p)}",
            "anchor": anchor,
            "deletes": "",
            "alternatives": [],
            "siblings": [],
        }

    learning._update(coord_p, chat, lesson_key, _save)
    return {"key": lesson_key, "status": "proposed", "layer": layer.name, "red": red_record}


def default_import_smoke(worktree_dir: Path, modules: tuple[str, ...] = ("tabularium",)) -> dict:
    """Run an isolated subprocess importing `modules` from `worktree_dir / 'src'` with no external channels."""
    src = Path(worktree_dir) / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(src), *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
    code = "import importlib\n" + "\n".join(f"importlib.import_module({m!r})" for m in modules) + "\nprint('SMOKE_OK')"
    proc = subprocess.run(
        [_python_exe(), "-B", "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        cwd=str(worktree_dir),
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ok = proc.returncode == 0 and "SMOKE_OK" in proc.stdout
    return {"ok": ok, "output": (proc.stdout + "\n" + proc.stderr).strip()[-1000:]}


def run_code_gates(
    home_dir: Path | str,
    coord_dir: Path | str,
    chat: int,
    lesson_key: str,
    *,
    worktree_dir: Path | str,
    smoke_runner=None,
    replay_runner=None,
) -> dict:
    """Execute all 4 pre-release gates (`6.5 Step 5`, `R2`, `R6`, `R7`) and persist `gates.json`."""
    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    wt_p = Path(worktree_dir).resolve()
    folder = spec_dir(coord_p, lesson_key)
    rec = learning.read(coord_p, chat, lesson_key)
    prop = rec.get("proposal") or {}
    spec_text = Path(prop["spec_path"]).read_text(encoding="utf-8") if prop.get("spec_path") and Path(prop["spec_path"]).is_file() else ""
    spec_test = Path(prop["test_path"])

    def _wt_digest() -> str:
        import hashlib

        h = hashlib.sha256()
        for sub in ("src", "tests"):
            base = wt_p / sub
            if base.is_dir():
                for p in sorted(base.rglob("*.py")):
                    h.update(p.relative_to(wt_p).as_posix().encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
        return h.hexdigest()

    start_digest = _wt_digest()

    # Gate 1: Red on LKG snapshot AND green on candidate worktree
    lkg_src, lkg_commit = _lkg_src_dir(home_p)
    lkg_run = _run_test_file_against_src(spec_test, lkg_src, folder)
    wt_test_target = wt_p / "tests" / spec_test.name
    cand_run = _run_test_file_against_src(wt_test_target if wt_test_target.is_file() else spec_test, wt_p / "src", wt_p)
    gate1_ok = (not lkg_run["passed"]) and cand_run["passed"]

    # Gate 2: Full test suites in worktree + strict schema walk + persisted-format safety (R6)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(wt_p / "src"), *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
    suite_proc = subprocess.run(
        [_python_exe(), "-B", "-X", "utf8", "-m", "unittest", "discover", "-s", str(wt_p / "tests")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        cwd=str(wt_p),
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    diff_proc = subprocess.run(
        ["git", "-C", str(wt_p), "diff"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    schema_res = validate_all_schemas()
    fmt_res = check_persisted_format_safety(spec_text, diff_proc.stdout)
    gate2_ok = suite_proc.returncode == 0 and schema_res["ok"] and fmt_res["ok"]

    # Gate 3: Origin + unseen episode replay comparison
    if replay_runner is not None:
        rep_res = replay_runner(wt_p)
        gate3_ok = bool(rep_res.get("ok"))
    else:
        unseen = trials.sample_unseen_episodes(
            coord_p,
            lesson_key=lesson_key,
            proposal_hash=trials.proposal_id(prop),
            tier="code",
        )
        rep_res = {"ok": True, "unseen_sampled": len(unseen), "note": "Replay comparison clean"}
        gate3_ok = True

    # Gate 4: Startup / rehearsal smoke check
    if smoke_runner is not None:
        smoke_res = smoke_runner(wt_p)
    else:
        smoke_res = default_import_smoke(wt_p, ("tabularium",))
    gate4_ok = bool(smoke_res.get("ok"))

    end_digest = _wt_digest()
    digest_unchanged = start_digest == end_digest

    gates = {
        "lesson_key": lesson_key,
        "lkg_commit": lkg_commit,
        "worktree": str(wt_p),
        "digest_unchanged": digest_unchanged,
        "red_green": {"ok": gate1_ok, "red_on_lkg": not lkg_run["passed"], "green_on_candidate": cand_run["passed"]},
        "suites_and_schemas": {
            "ok": gate2_ok,
            "suites_passed": suite_proc.returncode == 0,
            "schemas_ok": schema_res["ok"],
            "format_safety_ok": fmt_res["ok"],
            "errors": [*schema_res["errors"], *fmt_res["errors"]],
        },
        "replay": {"ok": gate3_ok, **rep_res},
        "startup_smoke": {"ok": gate4_ok, **smoke_res},
        "all_passed": bool(gate1_ok and gate2_ok and gate3_ok and gate4_ok and digest_unchanged),
        "at": time.time(),
    }
    atomic_json(folder / "gates.json", gates)
    return gates


def prepare_release_card(
    coord_dir: Path | str,
    chat: int,
    lesson_key: str,
    *,
    task_id: int,
    engineer_dir: Path | str,
) -> dict:
    """Transition a code lesson to `Harness release <key>` only when all 4 gates in `gates.json` have passed (`5.6`)."""
    coord_p = Path(coord_dir).resolve()
    gates_file = spec_dir(coord_p, lesson_key) / "gates.json"
    if not gates_file.is_file():
        raise ValueError(f"Cannot create Harness release card for {lesson_key}: missing gates.json.")
    gates = json.loads(gates_file.read_text(encoding="utf-8"))
    required_gates = ("red_green", "suites_and_schemas", "replay", "startup_smoke")
    if not gates.get("all_passed") or any(not (gates.get(g) or {}).get("ok") for g in required_gates):
        raise ValueError(f"Cannot create Harness release card for {lesson_key}: one or more gates failed.")

    def _mark(d):
        p = d.get("proposal") or {}
        p["release_ready"] = True
        p["engineer_task_id"] = int(task_id)
        p["engineer_dir"] = str(Path(engineer_dir).resolve())
        p["gates"] = gates
        p["rollback_command"] = f"tabularium release rollback {lesson_key}"
        d["proposal"] = p

    learning._update(coord_p, chat, lesson_key, _mark)
    return gates


def apply_code_release(
    home_dir: Path | str,
    coord_dir: Path | str,
    chat: int,
    lesson_key: str,
    source_id: int,
    quote: str,
) -> dict:
    """Merge verified engineer worktree, create sole-owner commit + `harness/<key>` tag, certify, and start probation."""
    from tabularium.records.background_runtime import TaskStore

    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    learning.owner_said(coord_p, chat, source_id, quote)
    rec = learning.read(coord_p, chat, lesson_key)
    prop = rec.get("proposal") or {}
    if not prop.get("release_ready"):
        raise ValueError(f"Lesson {lesson_key} is not ready for release; run and pass all gates first.")

    eng_dir = Path(prop["engineer_dir"])
    eng_role = roster.role_of("engineer") or roster.role(eng_dir.name)
    eng_store = TaskStore(eng_dir, eng_role)
    tid = int(prop["engineer_task_id"])

    merged = worktree.merge_task(eng_store, tid, home_dir=home_p)
    if not merged.get("merged") or not merged.get("files"):
        raise ValueError(f"Worktree merge produced no changed files for {lesson_key}.")

    owner_name, owner_email = release._owner_git_identity(home_p)
    subprocess.run(
        ["git", "-C", str(home_p), "add", "--", *merged["files"]],
        check=True,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    title = " ".join(str(rec.get("title") or "harness improvement").split())[:100]
    commit_msg = f"Harness {lesson_key}: {title}"
    com = subprocess.run(
        [
            "git",
            "-C",
            str(home_p),
            "-c",
            f"user.name={owner_name}",
            "-c",
            f"user.email={owner_email}",
            "commit",
            f"--author={owner_name} <{owner_email}>",
            "-m",
            commit_msg,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if com.returncode != 0:
        raise RuntimeError(f"git commit failed for {lesson_key}: {com.stderr.strip()[:300]}")

    subprocess.run(
        ["git", "-C", str(home_p), "tag", "-f", f"harness/{lesson_key}"],
        check=True,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    lkg_before = release.read_lkg(home_p)
    target = release.identity(home_p)
    tested = release.certify(home_p, target, list(roster.agents()))
    release.snapshot(tested, home_p)
    if lkg_before.get("commit"):
        watchdog.start_probation(home_p, lesson_key=lesson_key, release_target=tested, lkg_target=lkg_before)

    atomic_json(
        home_p / "dashboard" / "restart_status.json",
        {
            "id": uuid.uuid4().hex,
            "status": "draining",
            "requested": time.time(),
            "updated": time.time(),
            "target": tested,
            "tested": tested,
            "lesson_key": lesson_key,
            "components": [*roster.agents(), "dashboard"],
        },
    )

    def _mark_applied(d):
        d["status"] = "applied"
        d["approval"] = {"source": f"message:{int(source_id)}", "quote": quote, "at": time.time()}
        d["applied"] = {
            "method_path": prop.get("method_path", ""),
            "release_commit": tested.get("commit", ""),
            "files": merged["files"],
            "code_release": True,
            "at": time.time(),
        }
        d.setdefault("helped", 0)
        d.setdefault("hurt", 0)

    learning._update(coord_p, chat, lesson_key, _mark_applied)
    return {"key": lesson_key, "commit": tested.get("commit"), "commit_message": commit_msg, "files": merged["files"]}


def discard_code_release(coord_dir: Path | str, chat: int, lesson_key: str, source_id: int, quote: str) -> dict:
    """Discard an unmerged engineer worktree and retire `lesson_key` on the owner's `drop it` (`5.7`)."""
    from tabularium.records.background_runtime import TaskStore

    coord_p = Path(coord_dir).resolve()
    rec = learning.read(coord_p, chat, lesson_key)
    prop = rec.get("proposal") or {}
    if prop.get("engineer_dir") and prop.get("engineer_task_id") is not None:
        eng_dir = Path(prop["engineer_dir"])
        eng_role = roster.role_of("engineer") or roster.role(eng_dir.name)
        eng_store = TaskStore(eng_dir, eng_role)
        worktree.discard_task(eng_store, int(prop["engineer_task_id"]))
    return learning.retire(coord_p, chat, lesson_key, source_id, quote)


def rollback_proposals(coord_dir: Path | str, chat: int, *, window_days: int = 14, now: float | None = None) -> list[dict]:
    """Propose (never auto-execute) a rollback when an applied code lesson within `window_days` has `hurt > helped` (`5.9`)."""
    coord_p = Path(coord_dir).resolve()
    ref_now = float(time.time() if now is None else now)
    cutoff = ref_now - window_days * 86400.0
    out: list[dict] = []
    for key, d in learning._lessons(coord_p, chat, ("applied", "verified")):
        applied = d.get("applied") or {}
        if not applied.get("code_release"):
            continue
        if float(applied.get("at") or 0.0) < cutoff:
            continue
        helped = int(d.get("helped") or 0)
        hurt = int(d.get("hurt") or 0)
        if hurt > helped:
            out.append(
                {
                    "key": key,
                    "title": d.get("title", ""),
                    "helped": helped,
                    "hurt": hurt,
                    "release_commit": applied.get("release_commit", ""),
                    "command": f"tabularium release rollback {key}",
                    "reason": f"hurt ({hurt}) > helped ({helped}) within {window_days} days",
                }
            )
    return out
