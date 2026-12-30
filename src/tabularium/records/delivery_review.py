"""Independent review of an agent's own background result, before it reaches the owner.

Until 2026-12-30 the worker that made a deliverable also wrote its checks, ran them, and wrote the account the owner
received; only work handed to another agent was read cold by anyone else. On 2026-12-29 and 12-30 that account was
wrong again and again (a chart "drawn by the owner's function" that was not, a figure "written into the deck" that
was on another slide, a study on the wrong members) and each time the first reader was the owner.

Now a result that would finish a task is first read by a reviewer that did not do the work: a fresh process, the
agent's real tools limited to inspection, a model of another provider when the routing has one, and only the brief,
the owner's own recent words, the numbered points and the result. Its verdict per point is a receipt in the task's
verification folder. `task_decisions.completion_evidence` reads that receipt like any other check, so a disproved
point goes back to the worker through the feedback a failed check already has, and one that survives the repair
turns is a reason on the Checks segment and one plain line under the result.

Not reviewed: the runtime's own records and work that reports to a caller (`TaskStore.for_caller`); a delegate's
work is reviewed by the agent that asked for it.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from tabularium.core import roster
from tabularium.core.agent_runtime import atomic_json

TIMEOUT_SECONDS = 900
TOOL_ROUNDS = 40
# Inspection only. A restriction stated in a prompt is a request; this list is enforced by the dispatcher.
TOOLS = ("read_file", "view_image", "execute_command", "verify_artifact", "review_output", "read_memory",
         "search_conversations", "read_conversation_excerpt", "skill", "use_tool")

CLAIMS = "Every statement in the result about what was done is true of the files as they are now."
WORDS = ("The work does what {owner} asked in his own words (the brief's quotations, the later instructions and his "
         "recent messages), follows his standing preferences on record, and changes nothing he did not ask for.")

SYSTEM = """You are an independent reviewer. You did not do this work and you are not the assistant who did.
A background worker has finished a task and its result is about to be sent to {owner}. Before it goes, you check it.

Rules:
- Trust nothing in the result. Open the delivered files yourself: read them, view the images, render the pages,
  recompute the numbers, read the code that produced a chart or a table.
- Where the brief or {owner} names a function, a template, a data source or an earlier result the output must come
  from or agree with, check the calling code and the real output against it.
- The brief was written by the assistant, not by {owner}. Compare it with his own words below; where the brief or
  the result goes beyond or against what he said, that is a finding.
- His standing preferences are in the memory attached to this message. They apply to this work.
- Inspect only. Never change, move or delete a file that is not in your own scratch folder, never send anything,
  never start other work.
- A point is disproved only by something you saw; say exactly what and where. If you could not check a point, say
  that you cannot tell and why. Do not invent objections.

Answer in plain prose, one paragraph per numbered point: what you checked, what you saw, and whether the point is
confirmed, disproved or cannot be told."""

VERDICT_SYSTEM = ("You turn a reviewer's written findings into a verdict per numbered point. Use only what the "
                  "findings say. A point the findings do not settle is cannot_tell. Write each finding as one plain "
                  "sentence a busy reader understands without the task in front of him, in the language of the "
                  "owner's messages in the packet, naming the file, page or number concerned.")
VERDICT = {"type": "object", "additionalProperties": False, "required": ["points"], "properties": {
    "points": {"type": "array", "items": {"type": "object", "additionalProperties": False,
               "required": ["point", "verdict", "finding"], "properties": {
                   "point": {"type": "integer", "minimum": 1},
                   "verdict": {"type": "string", "enum": ["confirmed", "disproved", "cannot_tell"]},
                   "finding": {"type": "string"}}}}}}


def receipt(store, task):
    return store.directory(task) / "verification" / "review.json"


def digest(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def reviewed(store, task, context=None):
    """Whether this task's result is the kind a reviewer reads: finished work that goes to the owner."""
    from tabularium.records.task_decisions import record_only
    context = store.task_context(task) if context is None else context
    return not record_only(store.get(task)["request"], context) and not store.for_caller(task, context)


def points(store, task):
    """The numbered points: the task's declared requirements, then the two every delivery answers for."""
    from tabularium.records import verification
    declared = [f"{it['item']} (how to check: {it['check']})" for it in verification.saved_items(store, task)]
    return declared + [CLAIMS, roster.fill(WORDS)]


def packet(store, task, result):
    """What the reviewer is given. Nothing the worker thought or did on the way: the brief, what was added to it,
    the owner's own recent words, the result, and the points."""
    row = store.get(task)
    lines = ["[Independent delivery review, run by the runtime before a background result reaches "
             f"{roster.owner()}. This is not a message from {roster.owner()}.]",
             "", "BRIEF (written by the assistant for its worker):", row["request"]]
    added = [update["text"] for update in store.scope_updates(task)]
    if added:
        lines += ["", "INSTRUCTIONS ADDED LATER:", *(f"- {text}" for text in added)]
    said = store._recent_owner_chat_block(row["chat"])
    if said:
        lines += ["", said]
    lines += ["", f"RESULT about to be sent to {roster.owner()}:", str(result), "", "POINTS TO CHECK:"]
    lines += [f"{n}. {text}" for n, text in enumerate(points(store, task), 1)]
    return "\n".join(lines)


def current(store, task, result):
    """The receipt of a finished review of exactly this result text, or None."""
    try:
        record = json.loads(receipt(store, task).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if record.get("status") == "finished" and record.get("result") == digest(result) else None


def set_aside(store, task, round_number):
    """Drop a receipt written before repair turn `round_number`: the worker has answered since, so even the same
    words are read again, and the evidence is first judged without the old verdict."""
    try:
        record = json.loads(receipt(store, task).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if record.get("round") != round_number:
        receipt(store, task).unlink(missing_ok=True)


def disproved(record):
    return [p for p in (record or {}).get("points", []) if p.get("verdict") == "disproved"]


def reason(record):
    """The completion reason for a disproved review, or ""."""
    found = disproved(record)
    return ("Independent review did not confirm: " + " ".join(p["finding"].strip() for p in found)) if found else ""


def summary(record):
    """What completion keeps of a review, for the dashboard and for the agent's own status: who read it, how each
    point stood, and the findings the owner is told when a point stays disproved. None when nothing was reviewed."""
    if not record:
        return None
    count = lambda verdict: sum(1 for p in record["points"] if p["verdict"] == verdict)
    return dict(model=record.get("model", ""), cross_provider=bool(record.get("cross_provider")),
                confirmed=count("confirmed"), disproved=count("disproved"), cannot_tell=count("cannot_tell"),
                unconfirmed=" ".join(p["finding"].strip() for p in disproved(record)))


def ensure(agent, task, result, round_number):
    """Have this result reviewed unless the receipt already covers it. `round_number` counts the repair turns already
    given in this run, so a worker that answers a finding with the same words is read again, not excused by the old
    receipt. Returns the receipt, or None when no review could be completed (the delivery then goes out unreviewed and
    the receipt says why)."""
    store = agent._background
    record = current(store, task, result)
    if record and record.get("round") == round_number:
        return record
    from tabularium.records import task_cost
    request = dict(agent_dir=str(store.agent_dir), agent=store.role.name, task=int(task), chat=store.get(task)["chat"],
                   result=digest(result), round=round_number, packet=packet(store, task, result),
                   points=len(points(store, task)), worker_providers=task_cost.providers(store.directory(task)),
                   runtime=str(store.directory(task) / "verification" / "reviewer"), out=str(receipt(store, task)))
    atomic_json(receipt(store, task), dict(status="started", result=request["result"], round=round_number, started=time.time()))
    agent._inbox.progress("review", deadline_seconds=TIMEOUT_SECONDS + 300)
    try:
        agent.review_delivery(request)
    except Exception as exc:                                    # the reviewer is an outside process; its failure is recorded
        atomic_json(receipt(store, task), dict(status="unavailable", result=request["result"], round=round_number,
                                               error=f"{type(exc).__name__}: {exc}"[:500], ended=time.time()))
    record = current(store, task, result)
    agent._inbox.record_event("review", (record or {}).get("model", ""), role="runtime",
                              details=dict(task=int(task), status="finished" if record else "unavailable",
                                           disproved=[p["point"] for p in disproved(record)]))
    return record


def launch(request):
    """Run the reviewer as a process of its own: a fresh agent of the same folder that is no worker of any task."""
    from tabularium.paths import child_env
    path = Path(request["out"]).with_name("review_request.json")
    atomic_json(path, request)
    env = child_env()
    env.pop(roster.role(request["agent"]).env_var, None)
    proc = subprocess.Popen([sys.executable, "-m", "tabularium.records.delivery_review", str(path)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        out, _ = proc.communicate(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise TimeoutError(f"the reviewer did not finish in {TIMEOUT_SECONDS // 60} minutes")
    if proc.returncode:
        raise RuntimeError((out or b"").decode("utf-8", errors="replace")[-400:] or f"reviewer exited {proc.returncode}")


def order(routes, worker_providers):
    """The routes to try: another provider than the worker's first, then the rest, each in its saved order."""
    from tabularium.records.task_cost import family
    used = {family(p) for p in worker_providers or ()}
    return sorted(routes, key=lambda route: family(route["kind"].split("_")[0]) in used)


def review(agent, request):
    """One review on the agent built for it: the inspection turn, then its verdict as structure. Writes the receipt."""
    from tabularium.core.outcome import Refused
    from tabularium.core.side_call import side_call
    from tabularium.models import provider_routing as routing
    from tabularium.records.task_cost import family
    agent.send_message = lambda *args, **kwargs: None
    agent._park = lambda *args, **kwargs: Refused("The reviewer inspects only; this action is not available to it.")
    agent.SYSTEM_PROMPT = roster.fill(SYSTEM)
    agent.MAX_TOOL_ITERATIONS = TOOL_ROUNDS
    chat = int(request["chat"])
    findings, route, errors = "", None, []
    for route in order(routing.effective_routes(agent.AGENT_DIR), request["worker_providers"]):
        messages = agent.load_memory_context() + [{"role": "user", "content": request["packet"]}]
        agent.conversations[chat] = messages
        try:
            with agent.rehearsal(TOOLS):
                findings = str(agent.run_turn(messages, chat, route=route) or "")
        except Exception as exc:
            errors.append(f"{route['kind']}: {type(exc).__name__}")
            continue
        if findings.strip():
            break
    if not findings.strip():
        raise RuntimeError("no route completed the review: " + ", ".join(errors))
    provider = family(route["kind"].split("_")[0])
    prompt = json.dumps(dict(packet=request["packet"], findings=findings), ensure_ascii=False)
    text, _ = side_call(agent, "reviewer", VERDICT_SYSTEM, prompt, VERDICT, timeout=120,
                        avoid=tuple(request["worker_providers"]))
    verdicts = {p["point"]: p for p in json.loads(text)["points"] if 1 <= p["point"] <= request["points"]}
    atomic_json(request["out"], dict(
        status="finished", result=request["result"], round=request["round"], ended=time.time(),
        provider=provider, model=route["model"], worker_providers=request["worker_providers"],
        cross_provider=provider not in {family(p) for p in request["worker_providers"]},
        findings=findings,
        points=[verdicts.get(n) or dict(point=n, verdict="cannot_tell", finding="The reviewer gave no verdict on this point.")
                for n in range(1, request["points"] + 1)]))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    request = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    Path(request["runtime"], "task_state").mkdir(parents=True, exist_ok=True)
    os.environ["TABULARIUM_PROBE_DIR"] = request["runtime"]
    from tabularium import config, paths
    config.load_env(paths.home())
    from tabularium.agents import build
    review(build(Path(request["agent_dir"]), request["agent"]), request)


if __name__ == "__main__":
    main()
