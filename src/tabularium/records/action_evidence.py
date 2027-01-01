"""Local evidence receipts. Submitted is not delivery; readable is not correct."""
import hashlib
import json
from pathlib import Path
import time
import uuid
import zipfile
import os
import subprocess
import sys
from tabularium.core.agent_runtime import atomic_json
from tabularium.core import roster
from tabularium.memory.memory_store import memory_lock

CHECKS_ROOT_ENV = "AGENT_SKILL_CHECKS_ROOT"
_CHECK_RUNNER = (
    "import importlib.util, json, pathlib, sys\n"
    "target = pathlib.Path(sys.argv[1])\n"
    "issues = []\n"
    "for raw in sys.argv[2:]:\n"
    "    sp = pathlib.Path(raw)\n"
    "    if not sp.is_file(): continue\n"
    "    spec = importlib.util.spec_from_file_location('skill_chk_' + sp.stem, sp)\n"
    "    mod = importlib.util.module_from_spec(spec)\n"
    "    spec.loader.exec_module(mod)\n"
    "    out = mod.check(target)\n"
    "    if out:\n"
    "        for item in (out if isinstance(out, (list, tuple)) else [out]):\n"
    "            if str(item).strip(): issues.append(f'{sp.parent.parent.name}/{sp.name}: {item}')\n"
    "print(json.dumps(issues, ensure_ascii=False))\n"
)


def run_skill_checks(path, agent_dir=None):
    """Run all deterministic Python check scripts (`skills/*/checks/*.py`) for `agent_dir` in a bounded subprocess."""
    root = Path(agent_dir).resolve() if agent_dir else (Path(os.environ[CHECKS_ROOT_ENV]).resolve() if os.environ.get(CHECKS_ROOT_ENV) else None)
    if not root:
        return []
    try:
        include_shared = roster.role(root.name).learns
    except (KeyError, ValueError):
        include_shared = True
    skill_roots = []
    if include_shared and (root.parent / "skills").is_dir():
        skill_roots.append(root.parent / "skills")
    if (root / "skills").is_dir():
        skill_roots.append(root / "skills")
    if not skill_roots:
        return []
    overrides = json.loads(os.environ.get("AGENT_SKILL_OVERRIDES") or "{}")
    by_rel = {}
    for sroot in skill_roots:
        for sp in sorted(sroot.glob("*/checks/*.py")):
            by_rel[sp.relative_to(sroot).as_posix()] = sp
    scripts, seen = [], set()
    for sp in by_rel.values():
        resolved = str(sp.resolve())
        actual = overrides.get(resolved, resolved)
        if actual and Path(actual).is_file() and Path(actual).stat().st_size > 0:
            scripts.append(actual)
            seen.add(resolved)
    for orig, repl in overrides.items():
        if orig not in seen and "/checks/" in orig.replace("\\", "/") and orig.endswith(".py") and Path(repl).is_file() and Path(repl).stat().st_size > 0:
            scripts.append(repl)
    if not scripts:
        return []
    from tabularium.paths import tool_env
    py = str(Path(sys.executable).with_name("python.exe")) if sys.platform == "win32" else sys.executable
    proc = subprocess.run([py, "-B", "-X", "utf8", "-c", _CHECK_RUNNER, str(Path(path).resolve()), *scripts],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=tool_env(),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        return [f"check runner error: {(proc.stderr or proc.stdout).strip()[:300]}"]
    try:
        return json.loads(proc.stdout or "[]")
    except ValueError:
        return []


def verify_artifact(path, agent_dir=None):
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"status": "missing", "path": str(p)}
    with p.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    result = {"status": "saved", "path": str(p), "bytes": p.stat().st_size, "sha256": digest}
    try:
        if p.suffix.lower() in (".xlsx", ".pptx", ".docx", ".zip"):
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
                if bad:
                    raise ValueError("Corrupt archive member: " + bad)
            result["container_check"] = "passed"
        if p.suffix.lower() == ".xlsx":
            from openpyxl import load_workbook
            book = load_workbook(p, read_only=True, data_only=False)
            errors, formulas = [], 0
            try:
                for sheet in book:
                    for row in sheet:
                        for cell in row:
                            if cell.data_type == "e":
                                errors.append(f"{sheet.title}!{cell.coordinate}: {cell.value}")
                            formulas += cell.data_type == "f"
                result.update(sheets=book.sheetnames, error_cells=errors, formulas=formulas,
                              calculation_check="not recalculated; formula correctness is unverified")
            finally:
                book.close()
        elif p.suffix.lower() == ".pdf":
            import fitz
            with fitz.open(p) as document:
                result["pages"] = len(document)
        elif p.suffix.lower() == ".pptx":
            from pptx import Presentation
            result["slides"] = len(Presentation(p).slides)
            result["visual_check"] = "not rendered; visual layout remains unverified"
        issues = run_skill_checks(p, agent_dir=agent_dir)
        if issues:
            result.update(status="validation_failed", skill_check_issues=issues, error="; ".join(issues))
            return result
        result["status"] = "structure_checked"
        result["meaning_check"] = "Contents have not been checked against the user's requirements."
    except Exception as exc:
        result.update(status="validation_failed", error=str(exc))
    return result

class EmailReceipts:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def identity(payload):
        """What makes two sends the same email. With files: the same files to the same people, whatever the covering
        words, because the conversation and a worker word the same delivery differently (2026-12-17). Without files
        the words are the email, so the whole payload counts."""
        if not payload.get("attachment_hashes"):
            return payload
        from tabularium.tools.agentmail import addresses
        people = {field: sorted(a.lower() for a in addresses(payload.get(field))) for field in ("to", "cc")}
        return dict(people, from_address=payload["from_address"], attachment_hashes=sorted(payload["attachment_hashes"]))

    def claim(self, payload, resend=False):
        fingerprint = hashlib.sha256(json.dumps(self.identity(payload), sort_keys=True).encode()).hexdigest()
        index = self.directory / (fingerprint + ".json")
        with memory_lock(index):
            if index.exists() and not resend and json.loads(index.read_text(encoding="utf-8")).get("status") != "rejected":
                return json.loads(index.read_text(encoding="utf-8")), False
            receipt = {"id": uuid.uuid4().hex, "status": "prepared", "created": time.time(),
                       "fingerprint": fingerprint, "to": payload["to"], "subject": payload["subject"],
                       "from": payload["from_address"]}
            atomic_json(index, receipt)
            atomic_json(self.directory / (receipt["id"] + ".json"), receipt)
            return receipt, True

    def save(self, receipt, **updates):
        index = self.directory / (receipt["fingerprint"] + ".json")
        path = self.directory / (receipt["id"] + ".json")
        with memory_lock(index):
            current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else dict(receipt)
            ranks = {"prepared": 0, "send_outcome_unknown": 1, "rejected": 2, "confirmed_sent": 3}
            if ranks.get(updates.get("status"), -1) < ranks.get(current.get("status"), -1):
                updates.pop("status", None)
                updates.pop("evidence", None)
            current.update(updates, updated=time.time())
            receipt.update(current)
            atomic_json(path, receipt)
            indexed = json.loads(index.read_text(encoding="utf-8")) if index.exists() else receipt
            if indexed["id"] == receipt["id"]:
                atomic_json(index, receipt)
        return receipt

    def get(self, ident):
        if not ident or any(c not in "0123456789abcdef" for c in ident):
            raise ValueError("Invalid receipt ID.")
        return json.loads((self.directory / (ident + ".json")).read_text(encoding="utf-8"))

    def send(self, mail, payload, resend=False):
        """Claim a receipt for this email (identity), then send once through `mail` (tabularium.tools.agentmail.AgentMail).
        The same email again returns the first receipt unsent, unless the service rejected that attempt."""
        paths = [Path(p).resolve() for p in payload["attachments"]]
        if any(not p.is_file() for p in paths):
            return {"status": "not_sent", "error": "An attachment is missing."}
        # Different attachment contents are a different action.
        payload = dict(payload, attachment_hashes=[hashlib.sha256(p.read_bytes()).hexdigest() for p in paths])
        receipt, fresh = self.claim(payload, resend)
        if not fresh:
            return dict(receipt, replay="Not sent again. An intentional duplicate requires resend=true and " + roster.owner() + "'s explicit request.")
        # Persist uncertainty before crossing the external-effect boundary.
        self.save(receipt, status="send_outcome_unknown")
        try:
            from tabularium.tools.agentmail import addresses
            result = mail.send(addresses(payload["to"]), payload["subject"], payload["body"], addresses(payload.get("cc")),
                               [str(p) for p in paths], payload.get("reply_to_id", ""))
        except RuntimeError as exc:            # the service answered, and the answer was no: nothing went out
            return self.save(receipt, status="rejected", error=str(exc)[:600])
        except Exception as exc:               # no answer: never label a timeout as proof that nothing was sent
            return self.save(receipt, error=type(exc).__name__,
                             warning="The service did not answer; check the mailbox before any retry.")
        return self.save(receipt, status="confirmed_sent", message_id=result.get("message_id"), thread_id=result.get("thread_id"),
                         evidence="AgentMail accepted the message. Recipient delivery unverified.")
