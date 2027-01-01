"""Gated self-code route for harness lessons (`memory_retrieval`, `context_management`, `control_flow`, `tool_description`).

Lifecycle:
  1. `propose_code_spec`: validates `layers.target(..., allow_code=True)` (refusing `PROTECTED` / `EXCLUDED`),
     writes `spec.md` and `test_<key>.py`, runs the runtime Red Check against the deployed/LKG release snapshot
     (refusing any test that already passes), and immediately starts the isolated engineer worktree build.
  2. `run_code_gates`: records `gates.json` covering (1) red-on-LKG / green-on-worktree, (2) full unit suites +
     three-provider schema walk (Anthropic, OpenAI, Gemini) + persisted-format safety (`R6`), (3) origin & unseen
     replay check, and (4) isolated startup/import rehearsal smoke check (`R2`).
  3. `prepare_release_card`: unlocks `Harness release <key>` on the owner's dashboard only when all 4 gates pass.
  4. `apply_code_release`: on the owner's single `Harness release <key>: apply it`, merges the worktree, creates one
     commit carrying `<key>` with the owner as sole author and no co-author trailers, tags `harness/<key>`,
     and queues an ordinary release (`release.queue`): the supervisor certifies and deploys it and opens the
     probation when it is live. Nothing is tested or drained from the process that takes the owner's yes.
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
from pathlib import Path

from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json
from tabularium.learning import layers, learning, replay, trials
from tabularium.records import sqlite_db
from tabularium.ops import release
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
    """Walk every structured-output schema and tool schema across Anthropic, OpenAI, and Gemini forms (`5.10`, `R2`)."""
    from tabularium import agents
    from tabularium.core import reply_envelope
    from tabularium.learning import correction_eval, regression
    from tabularium.memory import fact_extractor, memory_review, taste
    from tabularium.models import gemini_api

    errors: list[str] = []
    strict_schemas = [
        ("reply_envelope.SCHEMA", reply_envelope.SCHEMA),
        ("regression.grade_schema", regression.grade_schema(["R1", "R2"])),
        ("correction_eval.JUDGE_SCHEMA", correction_eval.JUDGE_SCHEMA),
        ("replay.PAIRWISE_SCHEMA", replay.PAIRWISE_SCHEMA),
        ("trials.CRITIC_SCHEMA", trials.CRITIC_SCHEMA),
        ("fact_extractor.EXTRACT_SCHEMA", fact_extractor.EXTRACT_SCHEMA),
        ("memory_review.CHANGE_SCHEMA", memory_review.CHANGE_SCHEMA),
        ("taste.INDUCE_SCHEMA", taste.INDUCE_SCHEMA),
    ]
    for label, sc in strict_schemas:
        res = check_strict_object_schema(sc, label)
        if not res["ok"]:
            errors.extend(res["errors"])
    errors.extend(gemini_api.validate_schema(gemini_api.clean_schema(reply_envelope.SCHEMA), "gemini.reply_envelope.SCHEMA"))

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
                for mode, tool_list in (("folded", app.get_tools("anthropic")), ("all", anth_tools)):
                    gem_decls = gemini_api.declarations(tool_list)
                    errors.extend(gemini_api.validate_declarations(gem_decls, f"{role_spec.name}.gemini.{mode}"))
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


def _run_test_file_against_src(test_file: Path, src_dir: Path, cwd: Path, extra_paths: tuple[Path, ...] = ()) -> dict:
    env = dict(os.environ)
    existing_py = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    sibling_tests = src_dir.parent / "tests"
    path_items = [str(src_dir)]
    if sibling_tests.is_dir():
        path_items.append(str(sibling_tests))
    for ep in extra_paths:
        if ep.is_dir() and str(ep) not in path_items:
            path_items.append(str(ep))
    env["PYTHONPATH"] = os.pathsep.join([*path_items, *existing_py])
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
    res = _run_test_file_against_src(test_path, src_dir, folder, extra_paths=(home_p / "tests",))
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
    cause_claim: str = "",
    explains: list[str] | None = None,
    start_build: bool = True,
) -> dict:
    """Validate code layer target, verify persisted-format declaration, prove Red Check on LKG, and start isolated worktree build."""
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

    # Clean up any unmerged worktree from an earlier draft of the same lesson before recording a new spec
    try:
        prev = learning.read(coord_p, chat, lesson_key)
        prev_p = (prev.get("proposal") or {}) if isinstance(prev, dict) else {}
        if prev_p.get("engineer_dir") and prev_p.get("engineer_task_id") is not None:
            from tabularium.records.background_runtime import TaskStore

            prev_eng = Path(prev_p["engineer_dir"])
            prev_role = roster.role_of("engineer") or roster.role(prev_eng.name)
            worktree.discard_task(TaskStore(prev_eng, prev_role), int(prev_p["engineer_task_id"]))
    except Exception:
        pass

    def _save(d):
        d["status"] = "proposed"
        for stale_key in ("case_requested", "auto_apply", "trial", "spec_approved", "code_build_failed", "go_blocked"):
            d.pop(stale_key, None)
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
            "claim": (cause_claim or "").strip() or f"Code defect in {layers.normalize_rel_path(layer.path, repo_root=home_p)}",
            "anchor": anchor,
            "deletes": "",
            "alternatives": [],
            "siblings": [],
        }
        if explains:
            d["explains"] = list(dict.fromkeys([lesson_key, *[str(x) for x in explains if x]]))

    learning._update(coord_p, chat, lesson_key, _save)
    out = {"key": lesson_key, "status": "proposed", "layer": layer.name, "red": red_record}
    eng_spec = roster.role_of("engineer")
    if start_build and eng_spec is not None and (home_p / eng_spec.name).is_dir():
        build = start_code_build(home_p, coord_p, chat, lesson_key)
        out.update(status="building", engineer_task_id=build["engineer_task_id"], worktree=build["worktree"])
    return out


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

    def _untracked_relpaths() -> list[str]:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(wt_p), "ls-files", "-z", "--others", "--exclude-standard"],
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return []
        return [p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p]

    start_digest = _wt_digest()
    pre_untracked = set(_untracked_relpaths())
    try:
        # Gate 1: Red on LKG snapshot AND green on candidate worktree
        lkg_src, lkg_commit = _lkg_src_dir(home_p)
        lkg_run = _run_test_file_against_src(spec_test, lkg_src, folder, extra_paths=(home_p / "tests",))
        wt_test_target = wt_p / "tests" / spec_test.name
        cand_run = _run_test_file_against_src(wt_test_target if wt_test_target.is_file() else spec_test, wt_p / "src", wt_p, extra_paths=(wt_p / "tests", home_p / "tests"))
        gate1_ok = (not lkg_run["passed"]) and cand_run["passed"]

        # Gate 2: Full test suites in worktree + strict schema walk + persisted-format safety (R6)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(wt_p / "src"), str(wt_p / "tests"), *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
        # Every suite the release runs (release.suites), not the first one: on 2026-12-25 a lesson passed this gate,
        # was offered and approved, and its release failed a test in an agent folder's suite and was taken back.
        from tabularium.ops import release
        for directory in release.suites(wt_p):
            suite_proc = subprocess.run(
                [_python_exe(), "-B", "-X", "utf8", "-m", "unittest", "discover", "-s", str(wt_p / directory)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1200,
                cwd=str(wt_p),
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if suite_proc.returncode != 0:
                break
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
        else:      # a gate that was not run has not passed
            rep_res = {"ok": False, "note": "No replay was run: a release needs a replay comparison (replay_runner)."}
            gate3_ok = False

        # Gate 4: Startup / rehearsal smoke check
        if smoke_runner is not None:
            smoke_res = smoke_runner(wt_p)
        else:
            smoke_res = default_import_smoke(wt_p, ("tabularium",))
        gate4_ok = bool(smoke_res.get("ok"))

        end_digest = _wt_digest()
        digest_unchanged = start_digest == end_digest
    finally:
        for rel in sorted(set(_untracked_relpaths()) - pre_untracked, reverse=True):
            scratch = wt_p / rel
            scratch.unlink(missing_ok=True)
            parent = scratch.parent
            while parent != wt_p and parent.is_dir():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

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
    from tabularium.records.background_runtime import TaskStore

    coord_p = Path(coord_dir).resolve()
    gates_file = spec_dir(coord_p, lesson_key) / "gates.json"
    if not gates_file.is_file():
        raise ValueError(f"Cannot create Harness release card for {lesson_key}: missing gates.json.")
    gates = json.loads(gates_file.read_text(encoding="utf-8"))
    required_gates = ("red_green", "suites_and_schemas", "replay", "startup_smoke")
    if not gates.get("all_passed") or any(not (gates.get(g) or {}).get("ok") for g in required_gates):
        raise ValueError(f"Cannot create Harness release card for {lesson_key}: one or more gates failed.")

    diff_preview = ""
    try:
        eng_p = Path(engineer_dir).resolve()
        eng_role = roster.role_of("engineer") or roster.role(eng_p.name)
        wt_info = worktree.load_info(TaskStore(eng_p, eng_role), int(task_id))
        if wt_info and Path(wt_info.get("worktree", "")).is_dir():
            diff_proc = subprocess.run(
                ["git", "-C", str(wt_info["worktree"]), "diff", "--", "src", "tests"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            diff_preview = diff_proc.stdout.strip()[:6000]
    except Exception:
        diff_preview = ""

    def _mark(d):
        p = d.get("proposal") or {}
        p["release_ready"] = True
        p["build_status"] = "ready"
        p["engineer_task_id"] = int(task_id)
        p["engineer_dir"] = str(Path(engineer_dir).resolve())
        p["gates"] = gates
        if diff_preview:
            p["diff_preview"] = diff_preview
        p["rollback_command"] = f"tabularium release rollback {lesson_key}"
        d["proposal"] = p
        d.pop("code_build_failed", None)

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
    """Merge the verified engineer worktree, commit exactly its files as the owner, tag `harness/<key>` and queue the
    release. The supervisor certifies and deploys it and opens the probation when it is live."""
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

    # From here the change is one commit of exactly the merged files, and one queued release. The supervisor tests
    # the commit and deploys it; this process (an agent or the dashboard, running a snapshot) does neither.
    subprocess.run(
        ["git", "-C", str(home_p), "add", "--", *merged["files"]],
        check=True,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    title = " ".join(str(rec.get("title") or "harness improvement").split())[:100]
    commit_msg = f"Harness {lesson_key}: {title}"
    release.commit_as_owner(home_p, commit_msg, *merged["files"])
    subprocess.run(
        ["git", "-C", str(home_p), "tag", "-f", f"harness/{lesson_key}"],
        check=True,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    tested = release.queue(home_p, release.identity(home_p), lesson_key=lesson_key)["target"]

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


def default_replay_gate(home_dir: Path | str, coord_dir: Path | str, lesson_key: str, worktree_dir: Path | str) -> dict:
    """Offline episode & tool-receipt replay comparison between LKG `src` and candidate `worktree_dir / 'src'`."""
    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    wt_p = Path(worktree_dir).resolve()
    episodes = replay.load_episodes(coord_p)
    if not episodes:
        try:
            replay.extract(coord_p, limit=6)
            episodes = replay.load_episodes(coord_p)
        except Exception:
            episodes = []
    unseen = [e for e in episodes if lesson_key not in (e.get("exposed_to") or [])][:4] or episodes[:4]

    probe_script = (
        "import json, os, pathlib, sys, tempfile\n"
        "from tabularium.learning import replay\n"
        "from tabularium.core import roster\n"
        "from tabularium import agents\n"
        "coord_p = pathlib.Path(sys.argv[1])\n"
        "eps = json.loads(sys.argv[2])\n"
        "with tempfile.TemporaryDirectory() as td:\n"
        "    base = pathlib.Path(td)\n"
        "    for spec in roster.current().agents:\n"
        "        pdir = base / ('probe_' + spec.name); (pdir / 'task_state').mkdir(parents=True, exist_ok=True)\n"
        "        os.environ['TABULARIUM_PROBE_DIR'] = str(pdir)\n"
        "        adir = base / spec.name; (adir / 'task_state').mkdir(parents=True, exist_ok=True)\n"
        "        (adir / 'skills' / 'talk-like-a-human-being').mkdir(parents=True, exist_ok=True)\n"
        "        (adir / 'skills' / 'talk-like-a-human-being' / 'runtime-core.md').write_text('Plain.\\n', encoding='utf-8')\n"
        "        (adir / 'SKILL.md').write_text('# Identity\\n', encoding='utf-8')\n"
        "        (adir / 'memory.md').write_text('# Memory\\n', encoding='utf-8')\n"
        "        app = agents.build(adir, spec.name)\n"
        "        replay.verify_tool_classifications(app._all_tools('anthropic'))\n"
        "checked_receipts = 0\n"
        "for ep in eps:\n"
        "    srv = replay.ReplayReceiptServer(coord_p, ep)\n"
        "    for r in (ep.get('receipts') or []):\n"
        "        srv.resolve(r['tool'], r.get('inputs') or {})\n"
        "        checked_receipts += 1\n"
        "print(json.dumps({'ok': True, 'episodes': len(eps), 'receipts': checked_receipts}))\n"
    )

    def _probe(src_path: Path) -> dict:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(src_path), *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
        proc = subprocess.run(
            [_python_exe(), "-B", "-X", "utf8", "-c", probe_script, str(coord_p), json.dumps(unseen)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            cwd=str(home_p),
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stdout + "\n" + proc.stderr).strip()[-800:]}
        for line in reversed(proc.stdout.strip().splitlines()):
            try:
                return json.loads(line)
            except ValueError:
                continue
        return {"ok": False, "error": "No JSON output from replay probe"}

    lkg_src, _ = _lkg_src_dir(home_p)
    lkg_res = _probe(lkg_src)
    cand_res = _probe(wt_p / "src")
    ok = bool(cand_res.get("ok")) and (not lkg_res.get("ok") or int(cand_res.get("receipts", 0)) >= int(lkg_res.get("receipts", 0)))
    if ok and unseen:
        try:
            replay.update_episode_exposure(coord_p, [e["id"] for e in unseen if e.get("id")], lesson_key)
        except Exception:
            pass
    return {
        "ok": ok,
        "episodes_checked": len(unseen),
        "lkg": lkg_res,
        "candidate": cand_res,
        "note": f"Verified tool classifications and {cand_res.get('receipts', 0)} canonical receipts across {len(unseen)} episode(s).",
    }


def start_code_build(home_dir: Path | str, coord_dir: Path | str, chat: int, lesson_key: str) -> dict:
    """Provision an isolated sparse `<home>` worktree on the engineer's TaskStore and start the implementation worker."""
    from tabularium.records.background_runtime import TaskStore

    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    rec = learning.read(coord_p, chat, lesson_key)
    prop = rec.get("proposal") or {}
    if not prop.get("code_spec"):
        raise ValueError(f"Lesson {lesson_key} is not a runtime code change spec.")

    eng_spec = roster.role_of("engineer")
    if eng_spec is None:
        raise ValueError("No engineer role configured in roster.json to build code lesson.")
    eng_dir = (home_p / eng_spec.name).resolve()
    eng_store = TaskStore(eng_dir, eng_spec)
    if prop.get("engineer_task_id") is not None:
        try:
            worktree.discard_task(eng_store, int(prop["engineer_task_id"]))
        except Exception:
            pass
    allowed = list(prop.get("allowed_paths") or [])
    spec_path = Path(prop["spec_path"])
    test_path = Path(prop["test_path"])
    spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    test_text = test_path.read_text(encoding="utf-8") if test_path.is_file() else ""
    rel_test = f"tests/{test_path.name}"

    brief = (
        f"[Harness code build {lesson_key}] Implement the owner-approved runtime code lesson inside your isolated Git worktree.\n\n"
        f"Allowed paths (strictly enforced by worktree & merge boundary; do NOT edit any other file or any layers.PROTECTED file):\n"
        + "\n".join(f"- {p}" for p in allowed)
        + f"\n\n1. Write the regression test below to `{home_p / rel_test}` (remapped automatically into your task worktree).\n"
        f"2. Edit `{prop.get('method_path')}` to satisfy the change spec and make the regression test and existing unit tests pass.\n"
        f"3. Run `run_checks` on `{rel_test}` and related unit tests to prove green.\n"
        f"4. Do not commit or push to remote and do not message {roster.owner()}; the runtime runs all 4 release gates after you finish.\n\n"
        f"--- CHANGE SPEC (`spec.md`) ---\n{spec_text}\n\n"
        f"--- RED REGRESSION TEST (`{test_path.name}`) ---\n```python\n{test_text}\n```\n"
    )
    items = [
        {
            "item": f"Regression test `{rel_test}` written in worktree and passing alongside target fix",
            "check": f"File `{rel_test}` exists in worktree and passes unittest/pytest",
            "critical": True,
        }
    ]
    task = eng_store.start(
        chat,
        brief,
        "",
        extra={
            "notify_telegram": False,
            "meta": True,
            "lesson_origin": lesson_key,
            "contract": {"allowed_paths": allowed},
        },
        completion_items=items,
    )
    tid = int(task["id"])
    wt_info = worktree.ensure_task_worktree(
        eng_store,
        tid,
        allowed_paths=allowed,
        allow_home_sparse=True,
        lesson_origin=lesson_key,
    )

    def _record_build(d):
        p = d.get("proposal") or {}
        p["engineer_task_id"] = tid
        p["engineer_dir"] = str(eng_dir)
        p["worktree"] = wt_info["worktree"] if wt_info else ""
        p["build_status"] = "building"
        d["proposal"] = p
        d.pop("code_build_failed", None)

    learning._update(coord_p, chat, lesson_key, _record_build)
    return {"key": lesson_key, "engineer_task_id": tid, "worktree": wt_info["worktree"] if wt_info else ""}


def gate_and_prepare_release(
    home_dir: Path | str,
    coord_dir: Path | str,
    chat: int,
    lesson_key: str,
    *,
    engineer_task_id: int | None = None,
) -> dict:
    """Run all 4 release gates on the lesson's engineer worktree and promote to `Harness release` on pass."""
    from tabularium.records.background_runtime import TaskStore

    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    rec = learning.read(coord_p, chat, lesson_key)
    prop = rec.get("proposal") or {}
    tid = int(engineer_task_id if engineer_task_id is not None else prop["engineer_task_id"])
    eng_spec = roster.role_of("engineer")
    eng_dir = Path(prop.get("engineer_dir") or (home_p / eng_spec.name)).resolve()
    eng_store = TaskStore(eng_dir, eng_spec)
    wt_info = worktree.load_info(eng_store, tid)
    if not wt_info or not Path(wt_info.get("worktree", "")).is_dir():
        raise ValueError(f"No active worktree found for engineer task {tid} ({lesson_key}).")

    gates = run_code_gates(
        home_p,
        coord_p,
        chat,
        lesson_key,
        worktree_dir=Path(wt_info["worktree"]),
        replay_runner=lambda wt: default_replay_gate(home_p, coord_p, lesson_key, wt),
    )
    if gates.get("all_passed"):
        prepare_release_card(coord_p, chat, lesson_key, task_id=tid, engineer_dir=eng_dir)
        learning._update(coord_p, chat, lesson_key, lambda d: (d.get("proposal") or {}).update(build_status="ready") or d.pop("code_build_failed", None))
    else:
        failed_names = [g for g in ("red_green", "suites_and_schemas", "replay", "startup_smoke") if not (gates.get(g) or {}).get("ok")]
        reason = f"Failed gate(s): {', '.join(failed_names) or 'digest_unchanged'}"
        worktree.discard_task(eng_store, tid)
        learning._update(
            coord_p,
            chat,
            lesson_key,
            lambda d: ((d.get("proposal") or {}).update(build_status="gate_failed", gates=gates), d.update(code_build_failed={"reason": reason, "at": time.time()})),
        )
    return gates


def _queue_code_revision_once(coord_p: Path, chat: int, lesson_key: str, reason: str) -> None:
    """When a draft code spec stops on a scope/gate fault before reaching the owner, let the coordinator revise it at most once."""
    from tabularium.records.background_runtime import TaskStore

    if "worker error:" in reason.lower():
        return  # Provider/transport crash is not a spec defect; do not rewrite the spec automatically.
    coord_role = roster.role_of("coordinator")
    if coord_role is None or not (coord_p / "SKILL.md").is_file():
        return
    rec = learning.read(coord_p, chat, lesson_key)
    rev = rec.get("revision") or {}
    if rev.get("attempted"):
        return
    coord_store = TaskStore(coord_p, coord_role)
    brief = (
        f"[Code spec revision {lesson_key}] Your runtime code lesson `{lesson_key}` did not pass its isolated engineer "
        f"worktree build before reaching {roster.owner()}:\n\n{reason}\n\n"
        f"Read the lesson and target files. If the fix needed an extra non-protected file in `extra_allowed_paths` or a "
        f"corrected `spec_markdown` / `test_code`, submit a revised spec with `lesson(action='propose_code', key='{lesson_key}', ...)`. "
        f"If the root fix actually requires a `layers.PROTECTED` file, record the protected report instead of forcing a narrow patch. "
        f"Do not message {roster.owner()}."
    )
    row = coord_store.start(
        chat,
        brief,
        "",
        extra={"notify_telegram": False, "meta": True, "lesson_origin": lesson_key},
        completion_items=[{"item": f"Revise or close `{lesson_key}` code spec", "check": "Lesson record updated", "critical": True}],
    )
    learning._update(coord_p, chat, lesson_key, lambda d: d.update(revision={"attempted": True, "task": int(row["id"]), "at": time.time()}))


def poll_builds(home_dir: Path | str, coord_dir: Path | str) -> list[dict]:
    """Check in-flight engineer worktree builds for `coord_dir` and run the 4 release gates when finished."""
    from contextlib import closing
    import sqlite3
    from tabularium.records import lifecycle
    from tabularium.records.background_runtime import TaskStore

    home_p = Path(home_dir).resolve()
    coord_p = Path(coord_dir).resolve()
    proj_db = coord_p / "task_state" / "projects.sqlite3"
    if not proj_db.is_file():
        return []
    with closing(sqlite_db.connect(proj_db, readonly=True, row_factory=None)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone():
            return []
        chats = [r[0] for r in db.execute("SELECT DISTINCT chat FROM records WHERE kind='lesson'").fetchall()]

    settled: list[dict] = []
    for raw_chat in chats:
        chat = int(raw_chat) if str(raw_chat).lstrip("-").isdigit() else raw_chat
        for key, d in learning._lessons(coord_p, chat, ("proposed",)):
            prop = d.get("proposal") or {}
            if not prop.get("code_spec") or prop.get("release_ready") or d.get("code_build_failed"):
                continue
            if prop.get("build_status") != "building" or prop.get("engineer_task_id") is None:
                continue
            eng_dir = Path(prop.get("engineer_dir") or (home_p / roster.role_of("engineer").name)).resolve()
            eng_role = roster.role_of("engineer") or roster.role(eng_dir.name)
            eng_store = TaskStore(eng_dir, eng_role)
            tid = int(prop["engineer_task_id"])
            try:
                trow = eng_store.get(tid)
            except Exception:
                continue
            st = trow.get("status")
            if st in lifecycle.IN_FLIGHT or eng_store.lease_busy(tid):
                continue
            if st == "finished":
                gates = gate_and_prepare_release(home_p, coord_p, chat, key, engineer_task_id=tid)
                st_label = "ready" if gates.get("all_passed") else "gate_failed"
                if st_label == "gate_failed":
                    fail_reason = ((learning.read(coord_p, chat, key).get("code_build_failed") or {}).get("reason") or "Gate check failed")
                    _queue_code_revision_once(coord_p, chat, key, fail_reason)
                settled.append({"key": key, "status": st_label, "gates": gates})
            else:
                question = eng_store.open_question(tid) if st == "needs_answer" else ""
                res_file = eng_store.directory(tid) / "result.txt"
                res_excerpt = res_file.read_text(encoding="utf-8", errors="replace").strip()[:400] if res_file.is_file() else ""
                detail = question or res_excerpt or str(trow.get("note") or "").strip()
                reason = f"Engineer build task #{tid} stopped in status '{st}'" + (f": {detail}" if detail else ".")
                worktree.discard_task(eng_store, tid)
                learning._update(
                    coord_p,
                    chat,
                    key,
                    lambda x, r=reason: ((x.get("proposal") or {}).update(build_status="build_failed"), x.update(code_build_failed={"reason": r, "at": time.time()})),
                )
                _queue_code_revision_once(coord_p, chat, key, reason)
                settled.append({"key": key, "status": "build_failed", "reason": reason})
    return settled
