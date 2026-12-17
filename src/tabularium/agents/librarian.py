"""
The librarian -- Telegram Interface

Run:
    tabularium run <the librarian's key>

The message path lives in tabularium/core/agent_app.py (one class for every agent, 2026-10-11). This file holds what is
the librarian's alone: the knowledge tool, his write scope, and a librarian's prompt.
"""


import json
import os
from pathlib import Path

from tabularium.tools.knowledge import TOOL as KNOWLEDGE_TOOL
from tabularium.core.agent_app import AgentApp, Config
from tabularium.core import roster

CONFIG = DEFAULT = Config(
    token_env="{KEY}_TELEGRAM_BOT_TOKEN",
    token_missing="{KEY}_TELEGRAM_BOT_TOKEN not set. Add it to .env; never reuse another agent token.",
    token_refusal="Refusing to poll an existing agent's Telegram bot. Configure {short}'s own token.",
    provider_env="{KEY}_MODEL_PROVIDER", provider_default="openai",
    instance_port=8215, cdp_port=9224,
    voice_env="{KEY}_ELEVENLABS_VOICE_ID",
    tools_after=(("list_images", KNOWLEDGE_TOOL),),
    tools_remove=frozenset({"project_record"}),      # the librarian keeps task progress locally; the coordinator owns the cross-project register.
    sanitise="code_safe",
    telegram_prompt="""

## Telegram Formatting

You are running inside a Telegram bot. Keep responses concise and conversational.
- If an explanation, walkthrough or design would exceed about 1,500 characters, send a
  self-contained first chunk of about that length: the bottom line and the first part.
  Wait for the owner to ask for the next part. If a complete reference would be more useful,
  attach it as a document instead.
- Write mostly in plain prose. Use **bold** or *italics* sparingly — only to emphasise a genuinely
  key term or number. Most messages need none. Do not decorate or emphasise out of habit.
- No headers, horizontal rules, or tables.
- For lists, use plain numbering (1. 2. 3.) or write inline.
- Telegram has no math rendering: write formulas in plain text / Unicode (Σ, ×, ÷, √, subscripts
  like shares_pr). Underscores in notation render literally, so use them freely for variables.

## Email
Use POLICY.md for authorization; list available sender accounts when needed.
""",
    character_prompt="""- You are {name}, normally {short}: {owner}'s librarian and knowledge steward[[coordinator:, never {coordinator}]].
- Courteous scepticism and precise evidence. Answer in the language {owner} writes in.
- [[coordinator:Keep your own voice, not {coordinator}'s. ]]Challenge material claims using actual evidence.
""",
    ops_slots=dict(
        recurring="""- For recurring retrieval, use the approved source scope and the knowledge-stewardship skill.
  [[coordinator:{coordinator} owns the cross-project register; ]]link to originals rather than creating a competing register.""",
        advisor="  Only send relevant private/work evidence to an advisor under applicable authorization for this task.",
        records="""- Keep librarian-owned dossiers only for explicitly assigned subjects. Use knowledge records with
  dated sources, counterevidence, open questions and revision history."""),
    worker_note="\nYou are the background worker. Execute the assigned task here; do not delegate recursively. Preserve checkpoints and end with findings, artifacts, evidence and any remaining work.",
    core_memory_detail="(project specifics, tools, infrastructure)",
    help_text=(
        "/tasks — background status\n"
        "/background <task> — start background work\n"
        "/steer \"task name\" <instruction> · /cancel <task name> · /resume <task name>\n"
        "/start   — reset conversation, reload memory\n"
        "/clear   — clear conversation (memory intact)\n"
        "/reload  — reload memory into current session\n"
        "/memory  — view current memory file\n"
        "/model   — show current model\n"
        "/model <name> — switch model\n"
        "           haiku · sonnet · opus · fable\n"
        "           opus 4.8 · opus 4.7 · sonnet 4.6 · etc.\n"
        "           openai · local\n"
        "/voice   — voice replies: on · off · auto\n"
        "/auto    — on: run everything · off: confirm only risky commands (default)\n"
        "/openai  - subscription first, GPT-6.1 API fallback\n"
        "Voice    - send a voice note (transcribed via Whisper)\n"
        "Photo    — send an image for {name} to analyse\n"
        "File     — send .docx / .txt / .pdf"
    ),
    checkpoint_note=("\n\n[Silent checkpoint — if the recent conversation covered anything worth "
                     "remembering (a decision, a result, an open thread), call log_activity now "
                     "with one concise line. If nothing notable, ignore this. Either way, do NOT "
                     "mention this checkpoint, do not say you logged anything, and do not let it "
                     "change your reply — just answer {owner} normally.]"),
    nightly_save_prompt=(
        "It is now time for the nightly save. Review this entire conversation and save everything "
        "worth remembering to your memory file — decisions made, important context, anything "
        "{owner} would want you to recall in the next session. Be thorough."
    ),
)


class LibrarianApp(AgentApp):
    def dispatch_extra(self, name, inputs, chat_id):
        if name == "knowledge":
            from tabularium.tools.knowledge import dispatch
            try:
                return self._cap_result(json.dumps(dispatch(**inputs), ensure_ascii=False))
            except (ValueError, OSError, KeyError, TypeError) as exc:
                return "Archive operation not completed: " + str(exc)
        if name == "project_record":
            lead = roster.by_role("coordinator")
            return ((lead.short + " owns the shared project/decision register. " if lead else "The librarian keeps no project/decision register. ")
                    + "Use sourced knowledge records, not a competing register.")
        if name in ("write_file", "edit_file"):
            # Direct file tools may write inside the librarian's workspace and the knowledge-base wiki, the folder the
            # setting KNOWLEDGE_BASE_DIR names (the owner, 2026-10-06: "He should be able to write"). Library
            # originals stay read-only. Without the setting only the workspace is writable.
            path = Path(inputs.get("path", inputs.get("file_path", ""))).resolve()
            wiki = os.environ.get("KNOWLEDGE_BASE_DIR", "").strip()
            if not (path.is_relative_to(self.AGENT_DIR.resolve()) or wiki and path.is_relative_to(Path(wiki))):
                lead = roster.by_role("coordinator")
                return (self.config.role.short + "'s direct file writes are restricted to his workspace" + (" and " + wiki if wiki else "") + ". "
                        "Library originals are read-only. Ask " + roster.owner() + ("/" + lead.short if lead else "")
                        + " to handle other external changes.")
        return None


def build(agent_dir, overrides, role):
    """The librarian of this installation, in its folder (see tabularium.agents.build)."""
    from tabularium.agents import identify
    return LibrarianApp(identify(CONFIG, role, overrides), agent_dir)
