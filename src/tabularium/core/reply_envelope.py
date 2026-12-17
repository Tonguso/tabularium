"""The reply is a declared field, on every model route (2026-10-12).

A turn used to end with "whatever text the model produced last", and that text was sent to the owner. At 19:27 on
2026-10-12 the coordinator's last text was his working notes, in English, and the owner received them. Nothing in the design said
which text was the message; any check added afterwards would have been a guess about the text.

Now every route asks the model for a structured final answer with one field, `reply`, using each provider's native
structured output (Claude subscription: output_format; Anthropic API: output_config; OpenAI Responses: text.format).
Only that field is delivered and saved as the assistant's message. Text outside it is never sent. A turn that ends
without a valid field stops with an error rather than sending something else.

2026-10-15: the answer also declares its `modality`. Until then a voice reply began with a [[VOICE]] tag that the
runtime regex-stripped from the reply, from history and from every outgoing message. The delivered text is a Reply,
a str that carries the modality and whether the turn completed (False when the runtime ended it: step limit, cut-off).

The schema and two of the fixed notes name the owner. They are written with the {owner} token (_SCHEMA, _NOTES) and
read under their public names, SCHEMA, CLAUDE_SDK_OUTPUT_FORMAT, ANTHROPIC_OUTPUT_CONFIG, OPENAI_TEXT,
UNBACKED_PROMISE and DEAD_END, through the module's __getattr__, which fills them from the roster at that moment.
"""
import json

from tabularium.core import roster

_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {
            "type": "string",
            "description": ("The complete message {owner} will read, and nothing else: no notes to yourself, no "
                            "working, no commentary about tools or checks. Follow the conversation's language "
                            "and formatting rules. Only this field is delivered."),
        },
        "modality": {
            "type": "string",
            "enum": ["text", "voice", "silent"],
            "description": ("text, unless this turn answers a voice message with something that works heard aloud (voice), "
                            "or an open-mic voice follow-up is clearly background side-speech addressed to someone else in "
                            "the room rather than to you (silent). Anything better seen than heard (charts, code, tables, "
                            "lists, exact figures, links) is text."),
        },
        "work": {
            "type": "string",
            "enum": ["none", "started", "awaiting_go"],
            "description": ("What this reply does about further work. started: a background task was created in this "
                            "turn. awaiting_go: you propose work and ask {owner} to confirm before starting it. none: "
                            "no work is promised. Never write that you will do something unless this is started or "
                            "awaiting_go."),
        },
    },
    "required": ["reply", "modality", "work", "task_outcome", "question", "decision_task_id", "decision_id", "status_claims", "correction",
                 "answers", "request", "not_correction", "citations"],
    "additionalProperties": False,
}

_SCHEMA["properties"].update({
    "task_outcome": {"type": "string", "enum": ["none", "completed", "waiting", "blocked"],
                     "description": "Background task outcome, not whether this message is finished. waiting means a decision is required to finish this assignment; completed means the entire requested scope succeeded. An optional proposal after completion has task_outcome completed, decision_task_id 0, and its own question. Foreground: none."},
    "decision_id": {"type": "integer", "description": "Exact pending decision this reply asks, from task_decision; 0 creates a new question. Never reuse an unrelated decision. Copy an existing question exactly when repeating it."},
    "decision_task_id": {"type": "integer", "description": "Task blocked by this question; 0 for a conversation question or optional new work. Never infer it from progress claims."},
    "question": {"type": "string", "description": "The exact unresolved decision and options, if any. Empty otherwise. For a foreground question tied to a task, first persist it with task_decision ask."},
    "status_claims": {"type": "array", "items": {"type": "object", "properties": {
        "task_id": {"type": "integer"},
        "state": {"type": "string", "enum": ["running", "queued", "waiting", "finished", "stopped"]}},
        "required": ["task_id", "state"], "additionalProperties": False},
        "description": "EVERY claim in reply about this agent's task progress, including implicit claims such as 'still working'. Identify the task; live evidence will be checked before delivery. Empty only when there are no status claims."},
    "correction": {"type": "array", "items": {"type": "integer"},
                   "description": "IDs from the Incoming messages list that correct you or the system. Empty if none. Runtime warnings are not human feedback. Select each actual correction, including follow-ups; disagreement or a changed preference alone is not a correction."},
    "not_correction": {"type": "array", "items": {"type": "integer"},
                       "description": "IDs from the Incoming messages list that the runtime marked as carrying strong language and that you judged are not a correction of you or the system (venting, a status report, a request). Every such message is listed here or in correction; the judgement is recorded either way. Empty if none."},
    "answers": {"type": "array", "items": {"type": "integer"},
                "description": ("IDs from Incoming messages that this reply answers or acknowledges. One reply can "
                                "cover several messages: when a correction changes an earlier request and you handle "
                                "the revised request, include BOTH IDs. Include unrelated requests only if also "
                                "addressed. Use exact current-turn IDs, never copied text or invented IDs. "
                                "This declares message coverage, not proof that a deliverable passed its checks. "
                                "Empty when there are no incoming message IDs.")},
    "request": {"type": "string", "enum": ["done", "started", "asking", "blocked", "none"],
                "description": ("Where {owner}'s request stands after this reply. done: delivered in this reply. started: "
                                "background work was started this turn. asking: you need his answer to continue, and "
                                "the reply asks it. blocked: not done, nothing running, nothing asked, for example a "
                                "tool refused; say so honestly, and the runtime gives you one more try to take another "
                                "route or ask him. none: he made no request (conversation, opinion).")},
    "citations": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "claim": {"type": "string"},
                "tool": {"type": "string"},
                "quote": {"type": "string"},
            },
            "required": ["claim", "tool", "quote"],
            "additionalProperties": False,
        },
        "description": (
            "Proof-carrying source spans for figures, dates, or source facts stated in `reply` that were read from "
            "files, filings, spreadsheets, or web pages in this turn (`claim`, `tool` name, and an exact verbatim "
            "`quote` substring from that tool's output in this turn). Empty `[]` when no source facts from this turn's "
            "reads are cited."
        ),
    },
})

# Provider-specific request parameters, all built from the one schema.
_NAMED = {
    "SCHEMA": lambda: _SCHEMA,
    "CLAUDE_SDK_OUTPUT_FORMAT": lambda: {"type": "json_schema", "schema": _SCHEMA},
    "ANTHROPIC_OUTPUT_CONFIG": lambda: {"format": {"type": "json_schema", "schema": _SCHEMA}},
    "OPENAI_TEXT": lambda: {"format": {"type": "json_schema", "name": "reply", "schema": _SCHEMA, "strict": True}},
    "UNBACKED_PROMISE": lambda: _NOTES["UNBACKED_PROMISE"],
    "DEAD_END": lambda: _NOTES["DEAD_END"],
}


def __getattr__(name):
    """The schema, the provider parameters built from it and the notes that name the owner, filled when read."""
    if name in _NAMED:
        return roster.fill(_NAMED[name]())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ReplyMissing(RuntimeError):
    """The model ended its turn without a usable reply field. Nothing is sent."""


WORK = ("none", "started", "awaiting_go")


class Reply(str):
    """The delivered message. modality: 'text' or 'voice'. work: what it claims about further work (WORK).
    complete: False when the runtime ended the turn itself."""
    modality = "text"
    work = "none"
    complete = True
    decision_id = 0          # the decision this message asks; send_message records its Telegram id on it (2026-10-21)
    buttons = False          # a parked action's ask: Yes and No buttons that name decision_id go out under it
    answers = ()             # exact current-turn message IDs covered by this reply
    request = "none"         # where his request stands: done, started, asking, blocked, none (2026-10-21)

    def __new__(cls, text, modality="text", complete=True, work="none", task_outcome="none", question="", decision_task_id=0, status_claims=None, correction=(), answers=(), request="none", decision_id=0, not_correction=(), citations=()):
        self = super().__new__(cls, text)
        self.not_correction = tuple(not_correction) if isinstance(not_correction, (list, tuple)) and all(type(i) is int for i in not_correction) else ()
        self.answers = tuple(a for a in answers if type(a) is int and a != 0) if isinstance(answers, (list, tuple)) else ()
        self.request = request if request in ("done", "started", "asking", "blocked", "none") else "none"
        self.correction = tuple(correction) if isinstance(correction, (list, tuple)) and all(type(i) is int for i in correction) else ()
        self.modality = modality if modality in ("text", "voice", "silent") else "text"
        self.work = work if work in WORK else "none"
        self.complete = complete
        self.task_outcome = task_outcome
        self.decision_id = decision_id
        self.decision_task_id = decision_task_id
        self.question = question
        self.status_claims = status_claims or []
        self.citations = tuple(c for c in (citations or ()) if isinstance(c, dict))
        return self


def retry_note(agent, reason, draft, note):
    """Runtime feedback belongs to this exact rejected draft, not to a human message."""
    agent._inbox.record_event('bounce', reason, role='runtime', details={'draft': str(draft), 'warning': note})
    return {'role': 'user', 'content': 'Runtime feedback on your undelivered draft:\n' + str(draft) + '\n' + note}


REPLY_MISSING = ("[System: your session ended without a final answer in the declared reply format, so nothing was "
                 "sent. Give the final answer now as the reply field; a background task's reply is its result.]")

_NOTES = {}
_NOTES["UNBACKED_PROMISE"] = ("[System: your reply declares work=started, but no background task went to work in this turn. A "
                    "promise with nothing behind it is not delivered. Either start the work now with background_task, "
                    "or set work=awaiting_go and ask {owner} to confirm.]")


def answered(reply, turn_messages):
    """Resolve declared coverage against this turn's message identities; never infer it from text."""
    ids = set(getattr(reply, "answers", ()))
    return [(mid, text) for mid, text in turn_messages if mid in ids]


def unanswered(reply, turn_messages):
    """Messages the turn took in that the reply does not cover. Only checked when the turn took in more than one:
    2026-10-21 17:44-17:45 the owner sent three, the coordinator's reply covered the last and dropped two."""
    if not isinstance(turn_messages, list) or len(turn_messages) < 2:
        return []
    covered = {mid for mid, _ in answered(reply, turn_messages)}
    return [(mid, text) for mid, text in turn_messages if mid not in covered]


STRONG = ("fuck", "shit", "wtf", "damn", "crap", "stupid", "idiot", "ashamed", "useless", "傻逼", "他妈", "妈的", "操", "靠",
          "垃圾", "蠢", "白痴", "滚", "废物", "shut up")


def strong_language(text):
    """A deterministic marker for the owner's strong language (2026-11-14): a prompt to consider, never a verdict."""
    low = str(text or "").lower()
    return any(m in low for m in STRONG)


def unconsidered(reply, turn_messages):
    """Strong-language messages the turn took in that the reply has neither called a correction nor said are not one
    (2026-11-14: three of five cursing messages went unmarked and unexamined in one day). The agent decides; the
    runtime only insists that it decides."""
    if not isinstance(turn_messages, list):
        return []
    decided = set(getattr(reply, "correction", ())) | set(getattr(reply, "not_correction", ()))
    return [(mid, text) for mid, text in turn_messages if strong_language(text) and mid not in decided]


def unconsidered_note(missing):
    lines = "\n".join(f"- ID {mid}: {str(text or '')[:80]}" for mid, text in missing)
    return ("[System: these incoming messages carry strong language:\n" + lines +
            "\nDecide for each whether it corrects you or the system. If it does, include its ID in correction, so the "
            "runtime records it and a diagnosis follows; if it does not (venting, a status report, a request), include "
            "its ID in not_correction. Either way the judgement is recorded. Nothing has been sent yet.]")


def unanswered_note(missing):
    lines = "\n".join(f"- ID {mid}: {str(text or '')[:80]}" for mid, text in missing)
    return ("[System: your reply does not cover these incoming message IDs:\n" + lines +
            "\nAddress each, or acknowledge how it is being handled, and include its ID in answers. "
            "One response to a corrected request can cover both the original and correction IDs. "
            "Do not claim coverage of unrelated requests you have not addressed. Nothing has been sent yet.]")


_NOTES["DEAD_END"] = ("[System: your reply says {owner}'s request is blocked: not done, nothing running, nothing asked. That "
            "leaves him waiting for something that is not happening (2026-10-21: a logo request stopped silently after "
            "the image service refused it). Take another route now (the loaded skill's own method, a different tool), "
            "start background work, or ask him the one thing you need. If none is possible, say plainly that you have "
            "stopped and why. Nothing has been sent yet.]")


def dead_end(reply) -> bool:
    """True when the reply declares the request blocked: sent back once for another route or a question."""
    return getattr(reply, "request", "none") == "blocked"


def unbacked(reply, started) -> bool:
    """True when a reply claims work was started and the turn set no task going (2026-10-16: the librarian wrote "I will narrow
    the research to..." at 15:26 and started nothing; the owner waited an hour and three quarters)."""
    return getattr(reply, "work", "none") == "started" and not started


SOURCE_READER_TOOLS = frozenset({"web_fetch", "sec_filing", "read_spreadsheet"})


def _norm_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def _turn_tool_outputs(agent, turn_started: float) -> list[tuple[str, str]]:
    """Return `(tool_name, full_output_text)` for finished tool receipts recorded during this turn."""
    from pathlib import Path
    import re
    roots = []
    for attr in ("RUNTIME_DIR", "AGENT_DIR"):
        val = getattr(agent, attr, None)
        if val and Path(val) not in roots:
            roots.append(Path(val))
    if not roots:
        return []
    outputs = []
    cutoff = float(turn_started or 0) - 0.5
    archive_re = re.compile(r"\[Full output saved to ([^\]]+)\]")
    seen_files = set()
    for rdir in roots:
        actions_dir = rdir / "task_state" / "actions"
        if not actions_dir.is_dir():
            continue
        for p in sorted(actions_dir.glob("*.json")):
            rp = p.resolve()
            if rp in seen_files:
                continue
            seen_files.add(rp)
            try:
                if p.stat().st_mtime < cutoff:
                    continue
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if rec.get("status") != "finished" or float(rec.get("started", rec.get("created", p.stat().st_mtime))) < cutoff:
                continue
            tool = str(rec.get("tool") or "")
            raw = rec.get("result", "")
            body = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            for m in archive_re.finditer(body):
                ap = Path(m.group(1).strip())
                if ap.is_file():
                    try:
                        body += "\n" + ap.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        pass
            if tool:
                outputs.append((tool, body))
    return outputs


def citation_mismatch(agent, final, turn_started: float, turn_messages) -> str:
    """Deterministic byte/whitespace check of declared `citations` against this turn's saved tool receipts."""
    import re
    cited = list(getattr(final, "citations", ()) or ())
    outputs = _turn_tool_outputs(agent, turn_started)
    if cited:
        norm_by_tool: dict[str, list[str]] = {}
        all_norm: list[str] = []
        for tool_name, body in outputs:
            nb = _norm_ws(body)
            norm_by_tool.setdefault(tool_name, []).append(nb)
            all_norm.append(nb)
        bad = []
        for idx, c in enumerate(cited, 1):
            quote = _norm_ws(c.get("quote", ""))
            tool_name = str(c.get("tool") or "").strip()
            claim = str(c.get("claim") or "").strip()[:100]
            if len(quote) < 2:
                bad.append(f"citation #{idx} ({claim or 'unnamed'}): empty quote")
                continue
            pool = norm_by_tool.get(tool_name) or all_norm
            if not any(quote in doc for doc in pool):
                bad.append(f"citation #{idx} ({claim or tool_name}): quote {quote[:120]!r} not found in this turn's {tool_name or 'tool'} output")
        if bad:
            return ("[System: one or more declared `citations` did not match the actual bytes read in this turn:\n- "
                    + "\n- ".join(bad)
                    + "\nCorrect the figure/claim from the opened source and supply the exact verbatim `quote` substring, "
                    "or state plainly that the value is not in the source. Nothing has been sent yet.]")
        return ""
    # When a structured/external source reader ran in this turn and the reply delivers concrete figures not present
    # in the owner's prompt, require at least one verbatim citation span from that turn's tool output.
    if getattr(final, "request", "none") != "done":
        return ""
    source_outputs = [t for t, _ in outputs if t in SOURCE_READER_TOOLS or t.startswith("mcp__")]
    if not source_outputs:
        return ""
    prompt_text = " ".join(str(txt or "") for _, txt in (turn_messages or ()))
    figs = [m.group(0) for m in re.finditer(r"(?:\b\d+(?:\.\d+)?%|[£$€¥]\s?\d[\d,.]*|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b)", str(final))]
    novel_figs = [f for f in figs if f not in prompt_text]
    if novel_figs:
        return ("[System: your reply states source figures (" + ", ".join(novel_figs[:4]) + ") after calling "
                + ", ".join(sorted(set(source_outputs)))
                + " in this turn, with `citations=[]`. Populate `citations` with `{claim, tool, quote}` copying the exact "
                "supporting span from this turn's tool output, or remove any figure not present in the opened source. "
                "Nothing has been sent yet.]")
    return ""


def foreground_bounce(agent, final, chat_id, turn_started, turn_messages, seen: set):
    """One foreground verification chain across API and subscription routes (2026-11-27). Each check fires at most once
    per turn (`seen` records the bounce kinds already sent); returns the wire retry note or None."""
    if getattr(agent, "BACKGROUND_TASK_ID", "") or getattr(agent, "_rehearsing", False):
        return None
    from tabularium.core import policy as _policy
    pol = _policy.current(agent)
    if pol.verify_promises and "unbacked_promise" not in seen and unbacked(final, agent._background.activated_since(chat_id, turn_started)):
        seen.add("unbacked_promise")
        return retry_note(agent, "unbacked_promise", final, roster.fill(_NOTES["UNBACKED_PROMISE"]))
    if pol.verify_dead_end and "dead_end" not in seen and dead_end(final):
        seen.add("dead_end")
        return retry_note(agent, "dead_end", final, roster.fill(_NOTES["DEAD_END"]))
    if pol.verify_coverage and "unanswered_message" not in seen:
        missing = unanswered(final, turn_messages)
        if missing:
            seen.add("unanswered_message")
            return retry_note(agent, "unanswered_message", final, unanswered_note(missing))
    if pol.verify_citations and "citation_mismatch" not in seen:
        cite_err = citation_mismatch(agent, final, turn_started, turn_messages)
        if cite_err:
            seen.add("citation_mismatch")
            return retry_note(agent, "citation_mismatch", final, cite_err)
    if "strong_language_undecided" not in seen:
        undecided = unconsidered(final, turn_messages)
        if undecided:
            seen.add("strong_language_undecided")
            return retry_note(agent, "strong_language_undecided", final, unconsidered_note(undecided))
    if "decision_mismatch" not in seen and (getattr(final, "question", "") or getattr(final, "decision_id", 0)):
        from tabularium.records.task_decisions import DECISION_NOTE, declaration_error
        error = declaration_error(agent._background, chat_id, final, int(getattr(final, "decision_task_id", 0)))
        if error:
            seen.add("decision_mismatch")
            return retry_note(agent, "decision_mismatch", final, DECISION_NOTE.format(error=error))
    return None


def reply(value) -> Reply:
    """The reply from a structured final answer (a dict, or the JSON text of one). Raises ReplyMissing."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ReplyMissing("The model's final answer was not in the declared reply format; nothing was sent.")
    text = value.get("reply") if isinstance(value, dict) else None
    modality = value.get("modality", "text") if isinstance(value, dict) else "text"
    if not isinstance(text, str) or (not text.strip() and modality != "silent"):
        raise ReplyMissing("The model finished without a reply; nothing was sent.")
    return Reply(text.strip() or "(unaddressed side speech)", modality, work=value.get("work", "none"),
                 task_outcome=value.get("task_outcome", "none"), question=value.get("question", ""),
                 decision_id=value.get("decision_id", 0), decision_task_id=value.get("decision_task_id", 0), status_claims=value.get("status_claims", []),
                 correction=value.get("correction", []), answers=value.get("answers") or (),
                 request=value.get("request", "none"), not_correction=value.get("not_correction", []),
                 citations=value.get("citations") or ())


def readable(text: str) -> str:
    """For history only: the reply inside an envelope, or the text unchanged when it is not one."""
    try:
        return reply(text)
    except ReplyMissing:
        return text
