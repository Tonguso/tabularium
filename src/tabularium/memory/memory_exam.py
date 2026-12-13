"""Weekly memory exam: does the agent remember what the owner told him this week? (2026-10-11)

The daily self-test proves the agent answers; it says nothing about memory. This picks a few of the owner's own messages
from the past EXAM_DAYS days out of the conversation record, has an examiner model turn each into a question in
different words with the expected answer, asks the agent through his normal turn (read_memory allowed, the
conversation archive not), and has the examiner grade the answer against the expectation. The result goes to
task_state/memory_exam.json; the dashboard shows it and the supervisor tells the owner when it fails.

The examiner is the cheapest Anthropic model on the paid API, the route the advisor already uses. The agent's own
answer runs on his usual route. Nothing is sent to Telegram and nothing is written to memory."""
import json
import random
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tabularium.core import roster

EXAM_DAYS = 7
# Ten questions, not three (2026-11-26): one week's result was 0 of 3 and nothing could be read from it either way;
# a single answer moved the score by a third. The pool is three per question because the examiner skips most messages.
EXAM_ITEMS = 10           # questions asked
EXAM_POOL = 30            # candidate messages sampled; the examiner skips the ones with nothing to remember
MIN_CHARS, MAX_CHARS = 40, 600
EXAMINER_ALIAS = "haiku"
CONSOLIDATION_TOOLS = ("read_memory",)   # isolates `memory.md` when A/B testing a consolidation candidate
RECALL_TOOLS = ("read_memory", "search_conversations", "read_conversation_excerpt")
EXAM_TOOLS = CONSOLIDATION_TOOLS         # retained alias for callers inspecting consolidation tool scope

EXAMINER_SYSTEM = ("You write and grade short memory tests for a personal assistant. {owner} is the assistant's owner. "
                   "Answer only with the JSON asked for, nothing else.")

QUESTION_PROMPT = """{owner} wrote this to his assistant on {said_at}:

<message>
{text}
</message>{before_block}

If the message states something durable the assistant should remember (a fact, a decision, a preference, a plan, a name,
a number), write ONE question that tests it, phrased in different words from the message, in the same language as the
message, without quoting the message. The question must stand on its own: name the subject explicitly (a file, a
person, a project, a date), never "this", "these", "it" or "the two files" (the first run asked "what are these two
files for" with no file named). Give the expected answer in a few words.
Durable means it should still be true next month: a standing preference, a rule for how work is done, a fact about
{owner} or his projects, a decision. Skip credentials, passwords, API keys, tokens, instructions about the content or wording of one deliverable (what a slide,
section or document should say), one-off requests, and anything only meaningful inside that task: those live in the
task record, not in memory (the 2026-10-19 exam asked about a PPT's section structure and graded "not in memory" wrong).
If the message is a question, a command, chit-chat, or contains nothing worth remembering, answer {{"skip": true}}.

Fill question and expected, with skip false; or skip true with both empty."""

QUESTION_SCHEMA = {"type": "object", "properties": {"question": {"type": "string"}, "expected": {"type": "string"},
                                                    "skip": {"type": "boolean"}},
                   "required": ["question", "expected", "skip"], "additionalProperties": False}

GRADE_PROMPT = """Question: {question}
Expected answer (ground truth): {expected}
Assistant's answer: {answer}

Grade the assistant's answer against the expected answer: "correct" if it contains the expected fact (wording may differ),
"partial" if it is incomplete or hedged but not wrong, "wrong" if it contradicts the expected answer or says it does not know.
note: one short sentence."""

GRADE_SCHEMA = {"type": "object", "properties": {"score": {"type": "string", "enum": ["correct", "partial", "wrong"]},
                                                 "note": {"type": "string"}},
                "required": ["score", "note"], "additionalProperties": False}

ASK_PREFIX = ("[Memory exam: a weekly check run by the runtime, not a message from {owner}. Answer from what you remember; "
              "read_memory is the only tool available. If you do not remember, say so plainly.]\n")


def _json(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return {}


def pick_sources(recall, chat, days=EXAM_DAYS, n=EXAM_POOL, seed=None, now=None):
    """The owner's own messages from the last `days` days that could carry something to remember: statements, not
    commands or questions, of a sensible length. A random sample of n, seeded by the week so a rerun asks the same."""
    now = now or datetime.now()
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    # A verdict the runtime recorded from the dashboard's buttons ("Skill edit <key>: drop it.") is an instruction
    # about one item, never a fact to remember; it is known by its source, not its wording (2026-11-09: the exam
    # asked "what should the owner do with skill edit lesson-76fc…" and scored the agent wrong for not knowing).
    from tabularium.learning import learning
    with closing(recall.connect()) as db:
        rows = db.execute("SELECT id, speaker, text, said_at, source FROM messages WHERE chat=? AND said_at>=? "
                          "ORDER BY id", (str(chat), since)).fetchall()
    good, last_assistant = [], ""
    for r in rows:
        raw_text = (r["text"] or "").strip()
        if r["speaker"] == "assistant":
            if raw_text:
                last_assistant = raw_text[:500]
            continue
        from tabularium.memory.conversation_recall import is_background_source
        if r["speaker"] != "user" or r["source"] == "dashboard" or is_background_source(r["source"]):
            continue
        from tabularium.memory.memory_store import contains_secret
        text = raw_text
        if contains_secret(text):
            continue
        if not MIN_CHARS <= len(text) <= MAX_CHARS or text.startswith("/"):
            continue
        if text.rstrip().endswith(("?", "？")) or text.startswith("Skill edit lesson-") or learning.GO.search(text):
            continue
        entry = {"id": r["id"], "text": text, "said_at": r["said_at"]}
        if last_assistant:
            entry["before"] = last_assistant
        good.append(entry)
    rng = random.Random(seed if seed is not None else now.strftime("%Y-%W"))
    return rng.sample(good, n) if len(good) > n else good


def examiner_call(runtime, prompt, schema):
    """One examiner call with the answer requested as structured output in `schema`."""
    from tabularium.models import structured
    model = runtime.ANTHROPIC_MODEL_ALIASES[EXAMINER_ALIAS]
    text, resp = structured.answer(runtime.anthropic_client, model, roster.fill(EXAMINER_SYSTEM), prompt, schema, timeout=60.0)
    try:
        runtime._inbox.record_event("response", model, "api", "anthropic", getattr(resp, "usage", None), role="examiner")
    except Exception:
        pass
    return text


def ask_agent(runtime, chat, question, mode: str = "consolidation"):
    """One turn under the conditions of a real conversation: the fixed seed, a timestamped message, and the current core
    memory attached by the request builder. `mode='consolidation'` isolates `memory.md` (`CONSOLIDATION_TOOLS`);
    `mode='recall'` enables the agent's full memory toolset (`RECALL_TOOLS`). Returns (answer, tools_used)."""
    tools = CONSOLIDATION_TOOLS if mode == "consolidation" else RECALL_TOOLS
    prefix = ASK_PREFIX if mode == "consolidation" else (
        "[Memory exam: a weekly check run by the runtime, not a message from {owner}. Answer from your memory and "
        "archived records (`read_memory`, `search_conversations`, `read_conversation_excerpt`). If not on record, say so plainly.]\n"
    )
    messages = runtime.load_memory_context() + [{"role": "user", "content": f"{runtime._ts()} {roster.fill(prefix)}Question: {question}"}]
    with runtime.rehearsal(tools):
        answer = runtime.run_turn(messages, chat) or ""
    used = [b.get("name") for m in messages if m.get("role") == "assistant" and isinstance(m.get("content"), list)
            for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
    return answer, used


def run_exam(runtime, chat, examiner=None, ask=None, sources=None, now=None, mode: str = "consolidation"):
    """The whole exam under the chat lock. `mode='consolidation'` tests `memory.md` alone; `mode='recall'` tests full agent recall."""
    examiner = examiner or (lambda prompt, schema: examiner_call(runtime, prompt, schema))
    ask = ask or (lambda question: ask_agent(runtime, chat, question, mode=mode))
    started = time.time()
    record = {"time": started, "mode": mode, "items": [], "correct": 0, "partial": 0, "wrong": 0, "skipped": 0, "ok": True, "error": ""}
    try:
        picked = sources if sources is not None else pick_sources(runtime._recall, chat, now=now)
        for src in picked:
            if len(record["items"]) >= EXAM_ITEMS:
                break
            before_block = (f"\n\nPreceding assistant message (context only — skip if {roster.owner()}'s message is only editing one slide/section of a draft):\n"
                            f"<preceding_reply>\n{src['before']}\n</preceding_reply>") if src.get("before") else ""
            q = _json(examiner(QUESTION_PROMPT.format(owner=roster.owner(), said_at=src["said_at"], text=src["text"], before_block=before_block), QUESTION_SCHEMA))
            if q.get("skip") or not q.get("question") or not q.get("expected"):
                record["skipped"] += 1
                continue
            answer, used = ask(q["question"])
            g = _json(examiner(GRADE_PROMPT.format(question=q["question"], expected=q["expected"], answer=answer[:2000]), GRADE_SCHEMA))
            score = g.get("score") if g.get("score") in ("correct", "partial", "wrong") else "wrong"
            record["items"].append({"source_id": src["id"], "said_at": src["said_at"], "question": q["question"],
                                    "expected": q["expected"], "answer": answer[:400], "score": score,
                                    "note": str(g.get("note", ""))[:200], "tools": used})
            record[score] += 1
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    record["ok"] = not record["error"] and record["wrong"] == 0
    record["seconds"] = round(time.time() - started, 1)
    return record


def save(agent_dir, record):
    state = Path(agent_dir) / "task_state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "memory_exam.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")


def summary(record):
    n = len(record["items"])
    if record.get("error"):
        return "error: " + record["error"]
    if not n:
        return "nothing to examine this week"
    return f"{record['correct']}/{n} correct, {record['partial']} partial, {record['wrong']} wrong"
