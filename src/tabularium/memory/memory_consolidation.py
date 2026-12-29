"""A cleanup is an ordered list of exact edits to one version of memory.

Only the owner's parked action can commit that tested proposal. The two exam
copies are private to the trial and are never a second editable source of truth.
"""
import difflib
import hashlib
import json
from copy import copy
import time
from functools import wraps
from pathlib import Path

from tabularium.core import roster
from tabularium.memory import memory_exam
from tabularium.memory.memory_store import atomic_text, backup, memory_lock


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _meta(root):
    return Path(root) / "task_state" / "memory_candidate.json"


def status(root):
    try:
        return json.loads(_meta(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(root, record):
    atomic_text(_meta(root), json.dumps(record, ensure_ascii=False, indent=1))


def _locked(fn):
    """Share the memory writer's lock for short transactions, never across model calls."""
    @wraps(fn)
    def run(root, *args, **kwargs):
        root = Path(root)
        return memory_lock(root / "memory.md")(fn)(root, *args, **kwargs)
    return run


def _versions(root, record, rebase=False):
    original = (Path(root) / "memory.md").read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"

    def matching_lines(value):
        return value.replace("\r\n", "\n").replace("\n", newline)

    if record and not rebase and record.get("base") != _digest(original):
        raise ValueError("memory.md changed after this candidate was made. Use state=rebase and trial again.")
    text = original
    for number, edit in enumerate(record.get("edits", []), 1):
        old = matching_lines(edit["old"])
        count = text.count(old)
        if not edit["old"] or count != 1:
            raise ValueError(f"Edit {number} no longer applies. Its text occurs {count} times.")
        text = text.replace(old, matching_lines(edit["new"]), 1)
    return original, text


@_locked
def propose(root, old, new, reason="", *, evidence=None):
    record = status(root)
    if evidence:
        if record:
            return 0
        record["taste"] = evidence
    if record.get("taste") and not evidence:
        raise ValueError("Review or discard the pending rule proposal before other edits.")
    if record.get("trial"):
        raise ValueError("Already trialled. Rebase or discard before changing the edits.")
    if not old.strip() or old == new:
        raise ValueError("Specify the exact current text and a change.")
    record.setdefault("edits", []).append(dict(old=old, new=new, reason=reason[:200], at=time.time()))
    record.setdefault("created", time.time())
    original, candidate = _versions(root, record, rebase="base" not in record and len(record["edits"]) == 1)
    if candidate == original:
        raise ValueError("The edits cancel each other. Discard instead.")
    record.update(base=_digest(original), trial=None)
    _save(root, record)
    return len(record["edits"])


@_locked
def rebase(root):
    record = status(root)
    if not record.get("edits"):
        raise ValueError("No candidate to rebase.")
    original, _ = _versions(root, record, rebase=True)
    record.update(base=_digest(original), trial=None)
    _save(root, record)
    return len(record["edits"])


def _diff(original, candidate):
    return "\n".join(difflib.unified_diff(original.splitlines(), candidate.splitlines(),
                                          "memory.md", "candidate", lineterm="", n=1))


def diff(root, limit=4000):
    out = _diff(*_versions(root, status(root)))
    return out[:limit] + ("\n…" if len(out) > limit else "")


@_locked
def _begin(root):
    record = status(root)
    if not record.get("edits"):
        raise ValueError("No candidate. Propose at least one edit first.")
    original, candidate = _versions(root, record)
    # Starting a new comparison invalidates any previous approval, even if this run fails.
    record.update(trial=None, started=time.time_ns())
    _save(root, record)
    return record, original, candidate


@_locked
def _finish(root, record, result):
    if status(root) != record:
        raise ValueError("Candidate changed during the trial. Run the trial again.")
    _versions(root, record)
    if record.get("taste") and result.get("error"):
        report = _meta(root).with_name("memory_review.json")
        if report.exists():
            review = json.loads(report.read_text(encoding="utf-8"))
            review["discarded_trial"] = result
            atomic_text(report, json.dumps(review, ensure_ascii=False, indent=1))
        discard(root)
    else:
        record["trial"] = result
        _save(root, record)
    return result


def _score(rec):
    return {k: rec[k] for k in ("correct", "partial", "wrong", "error")}


def _compare(readers, chat, cases):
    from tabularium.core.side_call import ready, side_call
    from tabularium.learning import correction_eval as evaluation
    if not cases or not ready(readers["before"], "correction_judge"):
        raise ValueError("A paired replay needs recent corrections and a judge.")
    def run(reader):
        def judge(prompt):
            return side_call(reader, "correction_judge", evaluation.JUDGE_SYSTEM, prompt, evaluation.JUDGE_SCHEMA)[0]
        result = evaluation.run(reader, chat, cases=cases, judge=judge)
        rows = result["items"]
        if (result["error"] or len(rows) != len(cases) or
                any(row["case_sha"] != evaluation._case_sha(case) for row, case in zip(rows, cases))):
            raise ValueError("Incomplete or mismatched correction replay.")
        return dict(items=[{k: r[k] for k in ("id", "case_sha", "verdict")} for r in rows],
                    avoided=result["avoided"], repeated=result["repeated"])
    return {side: run(reader) for side, reader in readers.items()}


def _no_replay_regression(before, after):
    from tabularium.learning import correction_eval
    if any(r.get("error") or r.get("stopped") for r in (before, after)):
        return False
    def index(r):
        return {(row["id"], row["case_sha"]): row["verdict"] for row in r["items"]}
    a, b = index(before), index(after)
    if not a or a.keys() != b.keys() or len(a) != len(before["items"]) or len(b) != len(after["items"]):
        return False
    return all(
        old in correction_eval.VERDICTS and b[k] in correction_eval.VERDICTS
        and not (old != b[k] and (old == "avoided" or b[k] == "repeated"))
        for k, old in a.items()
    )


def _passes(t, *, auto_taste=False):
    from tabularium.learning import correction_eval
    scores = {"wrong": 0, "partial": 1, "correct": 2}
    if not all(scores[r["after"]] >= scores[r["before"]] for r in t["items"]):
        return False
    replay = t.get("replay")
    if not replay:
        return True
    if not _no_replay_regression(replay["before"], replay["after"]):
        return False
    if auto_taste and int(replay["before"].get("repeated") or 0) > 0:
        return correction_eval.improved(replay["before"], replay["after"])
    return True


def _conditional(record, original, candidate):
    from tabularium.memory.taste import RULE_SECTION
    def section(text):
        return RULE_SECTION.findall(text.replace("\r\n", "\n"))
    return bool(record.get("taste")) or section(original) != section(candidate)


def _affected(cases, original, candidate):
    from tabularium.memory import taste
    result = []
    for case in cases:
        messages = [dict(role=r.get("role", "user"), content=r["text"]) for r in case["context"] + case["prompt"]]
        query = taste.task_query(messages)
        if taste.selected_rules(original, query) != taste.selected_rules(candidate, query):
            result.append(case)
    return result


def trial(runtime, chat):
    root = Path(runtime.AGENT_DIR)
    record, original, candidate = _begin(root)
    result = dict(time=time.time(), items=[], error="", candidate=_digest(candidate))
    try:
        sources = memory_exam.pick_sources(runtime._recall, chat, seed=str(record["created"]), edits=record["edits"])
        prepared = memory_exam.prepare(sources, lambda prompt, schema: memory_exam.examiner_call(runtime, prompt, schema))
        questions, _ = prepared
        if not questions:
            raise ValueError("No questions to compare.")
        keys = {q["source_id"]: q for q in questions}
        if len(keys) != len(questions):
            raise ValueError("Duplicate question ID.")
        # Tool calls can fan out to other threads. Give each exam its own reader,
        # so both core context and parallel read_memory calls use the same bytes.
        from tabularium.memory import taste
        readers = {}
        for side, text in (("before", original), ("after", candidate)):
            reader = readers[side] = copy(runtime)
            reader._exam_memory = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
            reader._turn_notes = {}
            reader._repeat_calls = {}
            reader._window_anchor = {}
            if side == "before" or not record.get("taste"):
                exam = memory_exam.run_exam(reader, chat, prepared=prepared)
                baseline = exam
            else:
                # A rule-only edit cannot change an unrelated answer. Reuse it rather than scoring noise.
                changed = [q for q in questions if taste.selected_rules(readers["before"]._exam_memory, q["question"])
                           != taste.selected_rules(reader._exam_memory, q["question"])]
                exam = memory_exam.run_exam(reader, chat, prepared=(changed, 0)) if changed else dict(items=[], error="")
                reused = [r for r in baseline["items"] if keys[r["source_id"]] not in changed]
                exam["items"].extend(reused)
                result["unchanged_questions"] = len(reused)
                for score in ("correct", "partial", "wrong"):
                    exam[score] = sum(r["score"] == score for r in exam["items"])
            if exam["error"]:
                raise ValueError(exam["error"])
            indexed = {row["source_id"]: row for row in exam["items"]}
            if (len(exam["items"]) != len(keys) or indexed.keys() != keys.keys()
                    or any(indexed[i][f] != q[f] for i, q in keys.items() for f in ("question", "expected"))):
                raise ValueError("Incomplete or mismatched exam.")
            result[side] = _score(exam)
            if side == "before":
                result["items"] = [dict(source_id=i, question=q["question"], before=indexed[i]["score"])
                                   for i, q in keys.items()]
            else:
                for item in result["items"]:
                    item["after"] = indexed[item["source_id"]]["score"]
        if _conditional(record, original, candidate):
            from tabularium.core.side_call import ready
            from tabularium.learning import correction_eval
            cases = correction_eval.build_cases(root, chat, days=14, limit=None, receipts=False)
            affected = _affected(cases, readers["before"]._exam_memory, readers["after"]._exam_memory)
            result["total_cases"] = len(cases)
            result["replay"] = _compare(readers, chat, affected) if (affected and ready(readers["before"], "correction_judge")) else None
            if not _passes(result, auto_taste=bool(record.get("taste"))):
                result["error"] = "No demonstrated gain without regressions. " + _scores(result)
    except Exception as exc:
        result["error"] = str(exc)[:300] or type(exc).__name__
    return _finish(root, record, result)


def _scores(trial):
    def score(row):
        return f"{row['correct']}/{row['partial']}/{row['wrong']}"
    replay = trial.get("replay")
    detail = (f" Corrections avoided {replay['before']['avoided']} → {replay['after']['avoided']} "
              f"of {len(replay['before']['items'])}." if replay else "")
    return (f"Memory exam on the same questions (correct/partial/wrong), live {score(trial['before'])} "
            f"→ candidate {score(trial['after'])}." + detail)


@_locked
def _review(root, runtime):
    record = status(root)
    original, candidate = _versions(root, record)
    t = record.get("trial") or {}
    if (not t.get("items") or t.get("error") or t.get("candidate") != _digest(candidate)
            or not all(t.get(side) and not t[side].get("error") for side in ("before", "after"))):
        raise ValueError("A complete, nonempty trial of these exact edits is required before approval.")
    if _conditional(record, original, candidate) and not _passes(t, auto_taste=bool(record.get("taste"))):
        raise ValueError("No paired improvement. This proposal cannot be applied.")
    # Bind the owner's action to both versions, the comparison and this proposal, including a re-trial.
    revision = _digest(json.dumps(record, sort_keys=True, ensure_ascii=False))
    action = dict(kind="consolidate", state="apply", reason=revision)
    if not runtime._approved("remember", **action):
        if runtime._approving:
            raise ValueError("The reviewed cleanup has changed. Request a fresh approval.")
        changes = _diff(original, candidate)
        ask = f"Apply this memory cleanup?\n{_scores(t)}\n\n{changes}"
        if not changes or len(ask.encode("utf-16-le")) // 2 > 3800:
            raise ValueError("The full change must fit in the approval message. Propose a smaller edit.")
        return action, ask
    live = root / "memory.md"
    backup(live, original)
    atomic_text(live, candidate)
    applied = dict(applied=time.time(), edits=len(record["edits"]), trial=t, revision=revision)
    atomic_text(_meta(root).with_name("memory_consolidated.json"), json.dumps(applied, ensure_ascii=False, indent=1))
    discard(root)
    return None, f"Applied {applied['edits']} edit(s) to memory.md. The old text is backed up."


def apply(runtime, chat):
    action, message = _review(runtime.AGENT_DIR, runtime)
    return runtime._park(chat, "remember", action, message) if action else message


@_locked
def discard(root):
    meta = _meta(root)
    meta.unlink(missing_ok=True)
    meta.with_suffix(".md").unlink(missing_ok=True)  # legacy materialized copy
    meta.with_name("memory_trial_requested").unlink(missing_ok=True)


def summary(root, include_diff=False):
    record = status(root)
    if not record:
        return "No memory candidate."
    lines = [f"Memory candidate with {len(record['edits'])} edit(s)."]
    try:
        original, candidate = _versions(root, record)
    except ValueError as exc:
        return str(exc)
    t = record.get("trial")
    if not t:
        lines.append("Run state=trial before requesting approval.")
    elif t.get("error") or not t.get("candidate"):
        lines.append("No valid comparison. " + (t.get("error") or "Run a new trial."))
    else:
        lines.extend([_scores(t), f"Use state=apply to request {roster.owner()}'s approval."])
    if include_diff:
        lines.append(_diff(original, candidate)[:4000])
    return "\n".join(lines)
