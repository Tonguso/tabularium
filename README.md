# Tabularium

**An owner-judged agent framework: the records decide, not anyone's word.**

[![tests](https://github.com/Tonguso/tabularium/actions/workflows/tests.yml/badge.svg)](https://github.com/Tonguso/tabularium/actions/workflows/tests.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)
[![White paper](https://img.shields.io/badge/docs-white%20paper-informational.svg)](docs/WHITEPAPER.md)

Tabularium runs a small cast of AI agents for one person—in your local browser (`<http://127.0.0.1:8220>`) out of the
box, and optionally over Telegram. Each agent is a process with its own memory, skills, tools and optional Telegram bot;
a supervisor keeps them up; a local dashboard shows what they are doing and what they are waiting for. The framework's
one rule: no part of the system believes what another part says about its own work. A claim of work started, a question
asked, a file delivered or a check passed is a record the runtime wrote and can read back, or it did not happen.

It is the code behind a working system: four agents, six weeks of daily use, over 1,000 offline and stateful invariant
tests. The design and the failures that produced it are in the white paper: [docs/WHITEPAPER.md](docs/WHITEPAPER.md).

![One agent process and what surrounds it](docs/figures/fig1-machine.svg)

**Contents:** [Quickstart](#quickstart) · [What you get](#what-you-get) · [Add the rest of the cast](#add-the-rest-of-the-cast) ·
[Configuration](#configuration) · [How it works](#how-it-works) · [Layout](#layout) · [Status](#status) ·
[Contributing](#contributing) · [Citation](#citation) · [Licence](#licence)

## Quickstart

One agent, talking to you in your local browser in about a minute (Telegram optional). Windows, Linux or macOS, Python 3.12 or newer.

```bat
git clone https://github.com/Tonguso/tabularium.git
cd tabularium
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt && pip install -e . --no-deps
mkdir %USERPROFILE%\agents && cd %USERPROFILE%\agents
tabularium init coordinator --name Portia --owner Sam
```

*(On Linux or macOS, activate with `source .venv/bin/activate` and create `~/agents` with `mkdir -p ~/agents && cd ~/agents`.)*

`init` asks for anything you leave out. It adds the agent to the home's `roster.json` (who your agents are: each one's
key, role, name, title and picture, and what they call you), writes the agent's folder (`coordinator\SKILL.md`,
`memory.md`, `agent.toml`, `routing.json`; `--key portia` names the folder) and the installation's `.env` and
`POLICY.md` into the current folder, the *home* of this installation. Unedited `<placeholder>` lines in `.env` are
ignored automatically, so you can start immediately with one model route:

1. Open `.env` and set **one way to reach a model**: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, or a
   Claude subscription (`CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`), or start first and send `/openai connect`
   in the chat to sign in with a ChatGPT Plus/Pro browser session (stored encrypted with Windows DPAPI or POSIX `0600`
   permissions on Linux/macOS). Each turn takes the first route in `routing.json` that answers. *(Optional: to also talk
   on Telegram, create a bot with [@BotFather](https://t.me/BotFather), get your id from
   [@userinfobot](https://t.me/userinfobot), and set `OWNER_TELEGRAM_USER_ID` and `TELEGRAM_BOT_TOKEN` in `.env`.)*
2. Open `coordinator\SKILL.md` and write who the agent is and who you are. The template is a plain assistant; everything
   from the tone to what it must ask before doing is yours to change. `agent.toml` holds the settings that are the
   agent's own (its voice lines, its ports, its background worker pool `workers`, `work_roots` for external folders its
   file tools may read and write, and optional `[mcp_servers.<name>]` stdio or HTTP Model Context Protocol servers).
3. Start the agent and dashboard:

```bat
tabularium run coordinator
```

4. In a second terminal in the same folder, run `tabularium dashboard` and open <http://127.0.0.1:8220> to chat with
   your agent directly in the browser (and on Telegram if configured), switch model routes in one click, and review
   tasks and anything waiting on you.

Every `tabularium` command works on the home folder: the current directory, or `--home PATH`, or `TABULARIUM_HOME`.
`coordinator` is the coordinator slot of the roster: the agent that can learn from your corrections and, once the other
agents exist, delegate to them. On its own it is a complete single agent. What the folder holds and how to shape the
agent is in [examples/minimal](examples/minimal/README.md).

## What you get

- **One turn, one record, proof-carrying citations.** Every message becomes a turn whose reply is a declared envelope,
  and its claims ("I started the job", "I answered your three messages", `citations: [{claim, tool, quote}]`) are checked
  in Python against the task, inbox and `actions/*.json` tool receipts before anything is sent. A promise with no job
  behind it or a novel source figure with an unbacked quote goes back to the model with zero extra LLM judge calls.
- **Durable everything.** Questions to you, confirmations of risky actions, outgoing messages, task state, tool
  receipts and requirements live in SQLite (`WAL` + `BEGIN IMMEDIATE` write transactions) and files. A crash, a restart
  or an answer that arrives hours later loses nothing.
- **Background work with proof, provenance egress gating and OS sandboxing.** Long jobs run in isolated worker pools
  (bounded by OS leases and heartbeats rather than arbitrary wall-clock deadlines, with detached Git worktrees for
  engineering edits, Linux `bwrap` / macOS `sandbox-exec` kernel write sandboxing, and Windows kernel Job Object
  clipboard/UI & 64-process caps plus `writable_roots()` write screening), while foreground and background shell calls
  after untrusted external reads (`web_fetch`, `web_search`, `browser_navigate`, `read_email`, untrusted MCP tools) hold
  outbound network exfiltration for your yes without nagging on routine local reads. Checkpoints, numbered requirements
  and declared checks run on the delivered bytes and reject vacuous `exit 0` scripts against a zero-byte shadow file.
  "Finished" is derived from the records, never declared.
- **Delegation by contract.** A coordinator briefs another agent in-process with numbered obligations, steers or stages
  multi-step pipelines (`steer`, `resume`, `inputs_from`) without rework penalties, and accepts delivery from the checks
  rather than the report (with a cross-provider adversarial disprover check when reviewing work from its own model
  family); what no check could confirm reaches you named as unproven. The reviewer is examined too: each week it reviews
  staged deliveries with one planted defect each, and the catches are counted.
- **Owner-judged harness-wide learning.** Agents turn your corrections into exact skill edits, delegation-contract updates,
  AST-screened Python validator (`checks/*.py`) and helper (`scripts/*.py`) modules, or red-tested runtime code specs—and
  change nothing until you say so. A single layer registry (`learning/layers.py`) governs every target and enforces a
  three-seam immutable `PROTECTED` boundary over evaluation, approval, safety rails, release machinery and storage schemas.
  Proposals are screened by an origin-token specificity critic, trialled against frozen benchmark cases plus stratified
  unseen historical episodes (`tabularium replay`, with strict canonicalised receipt divergence and step-prefix evaluation),
  and—for code changes—built in fail-closed isolated Git worktrees, checked across four pre-release gates, released one
  commit at a time on your `Harness release` verdict, and guarded for 24 hours by a local-fault LKG rollback watchdog.
- **Memory that is tested.** One readable memory file per agent (pinned to the conversation seed so multi-turn prompt
  caches stay warm), writes that must quote you (`preference`, `decision`, `domain_fact`) and reject credentials, hybrid
  `FTS5` BM25 + bilingual concept + `float32` vector RRF search, bi-temporal shared work facts across non-private roles,
  `consolidation` (`read_memory` only) and `recall` memory exams, a weekly review that reads every sourced fact against
  what you said later, and tidy-ups applied only after the consolidation exam passes on both versions.
- **Operations like software.** A supervisor, isolated self-tests, per-task traces, the 50-case `Tabularium-Bench`
  (`--bench`, 148 objective checks) with per-rail causal ablation (`--ablate <rail>`), `--matrix` Markdown ablation
  scoreboards, and paired bootstrap 95% confidence intervals, isolated correction replays over historical `actions/*.json`
  receipts, live SSE dashboard updates (`/api/stream`), a rolling 7-day owner-correction & rail-catch trend, and a weekly
  scorecard of the numbers a change is judged by: how often you corrected an agent, tokens per turn, how often you were
  asked, and what delegation cost. Releases go only onto tested, committed code on which each agent has answered one real
  turn; a release pauses running workers at their next safe point and resumes them on the new build. The dashboard
  switches an agent's model in one click.

- **A request carries what it needs (including MCP servers).** Tools used often are sent in full and run concurrently
  when side-effect-free; the rest—including external `[mcp_servers.<name>]` stdio and HTTP JSON-RPC 2.0 tools—are one
  line each inside `use_tool` (with `.env` secrets stripped unless listed in `env_passthrough`, `actions/*.json`
  receipts, approval gates on mutating calls, and `private`-role exclusion) and arrive with their full instructions the
  first time an agent reaches for one, alongside AST `code_outline` / `code_references` symbol tools and `@eN` browser
  element refs. A rule about one tool lives with that tool, not in the prompt every call reads.

## Add the rest of the cast

Roles live in `src/tabularium/core/roster.py`, while `roster.json` in your home folder names your cast:

| Role | Default folder | Role module | Does | Needs |
|---|---|---|---|---|
| `coordinator` | `coordinator/` | `agents/coordinator.py` | Singleton: talks to you, researches, delegates, learns | `TELEGRAM_BOT_TOKEN` *(optional in browser mode)* |
| `librarian` | `librarian/` | `agents/librarian.py` | Evidence gathering and knowledge records for the coordinator (one or several specialists; configurable `workers`) | `<KEY>_TELEGRAM_BOT_TOKEN` *(optional in browser mode)* |
| `engineer` | `engineer/` | `agents/engineer.py` | Builds and tests artifacts in isolated worktrees for the coordinator (one or several specialists; configurable `workers`) | `<KEY>_TELEGRAM_BOT_TOKEN` *(optional in browser mode)* |
| `private` | `private/` | `agents/private.py` | Singleton: personal matters in confidence—no shell, no delegation, no learning loop, no shared facts, no MCP | `<KEY>_TELEGRAM_BOT_TOKEN` *(optional in browser mode)* |

`tabularium init <role> --name <name>` (optionally `--key <folder>`) adds each agent to `roster.json` and writes its folder; for Telegram, each agent uses its own bot token (`<KEY>_TELEGRAM_BOT_TOKEN`, where KEY is its key in `roster.json`; the coordinator uses `TELEGRAM_BOT_TOKEN`), or runs on the local dashboard without one. `coordinator` and `private` are singletons, while you may initialise multiple `librarian` or `engineer` specialists and set `workers = N` in any agent's `agent.toml`. With more than one agent, run them under
the supervisor instead of by hand: `tabularium supervisor` starts every configured agent and the dashboard, restarts
a crashed one, and runs the test gate before a release (`tabularium restart`). On Windows, register it to start at
logon with Task Scheduler, task name `AgentsSupervisor`, action `pythonw -m tabularium supervisor` in the home
folder; `tabularium start` then starts or restarts everything, and `tabularium status` reports it.

## Configuration

Everything is an environment variable, set in the home folder's `.env` (git-ignored), which `tabularium init`
writes from the template. Unedited `<placeholder>` lines are skipped automatically, and a variable already set in the
environment wins over the file. For local browser mode (`127.0.0.1:8220`), only one model credential (or `/openai connect`)
is needed; add `OWNER_TELEGRAM_USER_ID` and bot tokens when you want Telegram too.

| Variable | Required | What it is |
|---|---|---|
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` | one model route (or `/openai connect` / `CLAUDE_CODE_OAUTH_TOKEN`) | Model access. Any may be set; routing prefers the configured subscription route and falls back to the API routes |
| `OWNER_TELEGRAM_USER_ID` | for Telegram | Your Telegram user id; the only user the agents answer on Telegram |
| `TELEGRAM_BOT_TOKEN` | for Telegram | The coordinator's bot token; if omitted, the agent runs in local browser mode on the dashboard |
| `CLAUDE_CODE_OAUTH_TOKEN` | no | Claude subscription route through the Claude Code CLI |
| `TABULARIUM_HOME` | no | The home folder, when the command is not run inside it (`--home PATH` does the same) |
| `LIBRARIAN_…`, `ENGINEER_…`, `PRIVATE_TELEGRAM_BOT_TOKEN` | per agent | Tokens for the other slots |
| `TAVILY_API_KEY`, `ANYSEARCH_API_KEY` | no | Web search providers, tried in the order set on the dashboard |
| `ELEVENLABS_API_KEY` | no | Spoken replies to voice notes |
| `COORDINATOR_AGENTMAIL_API_KEY` (one per agent, by slot name) | no | The agent's own mailbox: an AgentMail inbox key bound to one inbox, made in the AgentMail console. Without it the agent has no email tools |
| `EDGAR_IDENTITY` | no | Name and e-mail that SEC EDGAR requires of every client |
| `KNOWLEDGE_BASE_DIR` | no | The librarian's writable knowledge-base folder |

Subscription routes use the vendors' own clients and are the operator's responsibility under the vendors' terms.

### Connecting MCP tool servers (optional)

Any non-`private` agent can connect to standard Model Context Protocol (MCP) JSON-RPC 2.0 servers over **stdio** or
**HTTP/HTTPS** by adding `[mcp_servers.<name>]` tables to its `agent.toml`:

```toml
[mcp_servers.github]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env_passthrough = ["GITHUB_PERSONAL_ACCESS_TOKEN"]
confirm = true   # park mutating calls for your Yes/No approval

[mcp_servers.internal_docs]
url = "http://127.0.0.1:8090/mcp"
headers_env = { Authorization = "INTERNAL_DOCS_BEARER" }
read_only = true
trusted = true
```

Discovered tools fold into `use_tool` as one-line `mcp__<server>__<tool>` entries (adding zero schema bloat to ordinary
turns), strip `.env` keys unless explicitly listed in `env_passthrough`, write `actions/*.json` SHA-256 receipts, mark
`_external_taint` on untrusted reads, park mutating calls under `confirm = true` or external taint, and are disabled
structurally on the `private` role.

### Talking to the coordinator out loud (optional)

`tabularium.channels.voice` is a local microphone and speaker for the coordinator. It is a separate process on the
same inbox, tasks and conversation as Telegram and the dashboard; starting or stopping it does not restart an agent.

1. Install the audio packages, best in their own virtual environment: `pip install "tabularium[voice]"`.
2. Set `OPENAI_API_KEY`: speech recognition and the spoken voice use your own OpenAI key. Nothing is sent anywhere
   until the wake word is heard; the wake word is recognised on your machine.
3. Download a Sherpa ONNX keyword-spotting model (the code expects `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`)
   into `<home>/<agent folder>/voice/models/`, and write your wake word in that folder as `<agent key>-keywords.txt`
   in the model's keyword format. `--wake-model PATH` or `<AGENT KEY>_VOICE_WAKE_MODEL` names another folder.
4. Start it with the dashboard running: `python -m tabularium.channels.voice --home <home>`. `--devices` lists the
   microphones and speakers; `--input-device ID` and `--output-device ID` choose them for this process only.

## How it works

The white paper is the full account. The short version, with the figures from it:

- [One message, start to finish](docs/WHITEPAPER.md#33-one-message-start-to-finish): message, request built from
  the records, model and tools with receipts, a declared reply, claims checked, outbox.
- [Records](docs/WHITEPAPER.md#4-records): the task lifecycle table, decisions, requirements and proof, completion,
  receipts, the outbox.
- [Working together](docs/WHITEPAPER.md#5-working-together): delegation by contract, waiting without a slot,
  acceptance and the owner's view, privacy by role.
- [Learning](docs/WHITEPAPER.md#8-learning): an observation becomes a lesson when the agent names the decision in
  the method that allowed it; dockets and method reviews, the owner's verdict, trial, applied, measured.
- [Safety rails](docs/WHITEPAPER.md#9-safety-rails): what each one stops and how.

The larger mechanisms each have a design note with the failure that motivated it and the measurement before and
after: [verification](docs/verification.md), [requirements](docs/requirements.md), [completion](docs/completion.md),
[context loading](docs/context-loading.md), [evaluation](docs/evaluation.md),
[provider routing](docs/provider-routing.txt).

## Layout

The code is one package, `src/tabularium/`; an installation's agents and records live in a separate home folder.

| Path | What it is |
|---|---|
| `core/` | The runtime: engine, `agent_app`, proof-carrying reply envelope, cross-platform `execution_host`, causal ablation `policy`, `@eN` browser tools, roster |
| `records/` | The task store (`background_runtime`), unified WAL `sqlite_db`, lifecycle table, decisions, requirements and proof, isolated worktrees, outbox, receipts |
| `channels/` | Telegram with the owner gate; the dashboard's message channel; the local wake-word voice bridge |
| `models/` | Provider routing, prompt-cached Anthropic/OpenAI/Gemini API & subscription routes, usage accounting |
| `tools/` | First-class `mcp_client` (`[mcp_servers.<name>]`), web search, page reading, AST `code_intel` (`code_outline`, `code_references`), SEC filings, desktop, spreadsheets, video, knowledge archive |
| `memory/` | The memory file, hybrid `FTS5` + bilingual + `float32` RRF recall (`semantic_index`), bi-temporal `work_facts`, weekly exam, consolidation |
| `learning/` | Layer registry (`layers`), lessons, `checks/*.py` & `scripts/*.py`, offline episode & step-prefix `replay`, specificity-screened `trials`, gated self-code specs (`code_changes`), weekly `pruning`, benchmarks, corrections |
| `delegation/` | Briefs as contracts, gated brief observations vs approved lessons, in-process & CLI audited delegation (`steer`, `resume`, `inputs_from`), research and work clients |
| `ops/` | Supervisor, release gate with preserved LKG snapshots & `tabularium release rollback`, 24h local-fault probation `watchdog`, retention, scorecards, control commands |
| `dashboard/` | The local web server with SSE `/api/stream`, its static page and the Android wrapper; it never commands an agent |
| `agents/` | `build()` and the four role modules: coordinator, librarian, engineer, private |
| `templates/` | What `tabularium init` writes: `SKILL.md`, `memory.md`, `agent.toml`, `routing.json`, `.env`, `POLICY.md` |
| `cli.py`, `paths.py`, `config.py` | The `tabularium` command, the home folder, the `.env` loader |

Outside the package: `coordinator/`, `librarian/`, `engineer/`, `private/` are the reference cast's folders (skills and
routing; no memory or records), so the repository root is itself a valid home for development. `tests/` is the
offline suite that a release runs, `docs/` the white paper, its figures and the design notes.

A home folder holds, per agent, `<slot>/SKILL.md`, `memory.md`, `agent.toml`, `skills/`, `routing.json` and the
agent's records under `task_state/`; and for the installation `.env`, `POLICY.md`, `logs/` and the dashboard's state
under `dashboard/`.

## Reproducing the evaluation

The baseline benchmark is the versioned 6-case set in `src/tabularium/learning/benchmark_cases.json`, and
`Tabularium-Bench` is the 50-case multi-category objective suite in `src/tabularium/learning/tabularium_bench.json` (148
objective checks; 56 cases total with baseline; see `docs/evaluation.md`). To run them:

```
tabularium eval coordinator --k 1                                  # one pass on baseline cases
tabularium eval coordinator --k 3                                  # three passes, for reliability
tabularium eval coordinator --bench --k 3                          # 56-case full benchmark (50 Tabularium-Bench + 6 baseline)
tabularium eval coordinator --bench --k 3 --ablate no-citation-gate # controlled causal ablation arm
tabularium eval coordinator --matrix                               # Markdown ablation scoreboard with 95% bootstrap CIs
tabularium replay extract coordinator                              # extract historical episodes into content-addressed store
tabularium replay report coordinator                               # latest offline replay & divergence summary
```

Results are written to `<home>/<agent>/evals/<timestamp>.json`, one file per run, with every requirement's verdict,
the artifact bytes checked (path and SHA-256), the active `RuntimePolicy` ablation flags, the release the agent ran,
the model routes and the token accounting. `regression.compare()` reports paired bootstrap 95% confidence intervals
(`paired_bootstrap_ci`) across matched cases. Two runs are comparable only when they share the case set, the oracle, the
evaluator version and `--k`; the comparison code refuses anything else.

`requirements.lock` is the exact environment of the runs reported in `docs/`, frozen with `pip freeze`
(`pyproject.toml` states minimums; the lock reproduces a run). Model outputs are not deterministic and the
subscription routes need a signed-in client, so a reproduction is a fresh run on the same cases and evaluator, not
a byte-for-byte replay. The measured evaluator comparison in `docs/evaluation.md` was made on the author's
installation; the cases and the evaluator it used are in this repository.

To cite the software, see `CITATION.cff`.

## Status

Version 0.9.16. It runs daily, and it is not yet a drop-in product:

- Cross-platform core, Windows desktop optional. The engine, supervisor, local browser mode (`127.0.0.1:8220`),
  `/openai connect` ChatGPT Plus/Pro OAuth sign-in (`POSIX0600:` on Linux/macOS, DPAPI on Windows), MCP client bridge,
  SQLite WAL stores, OS file leases and `ExecutionHost` run across Windows, Linux and macOS (with Linux `bwrap`, macOS
  `sandbox-exec`, and Windows Job Object UI/clipboard & process-cap worker sandboxing); GUI desktop automation
  (`tools/desktop.py`) and Windows ChatGPT desktop-app cookie reading remain Windows-specific optional features.
- Subscription model routes (Claude Code, the ChatGPT desktop app, Gemini CLI) depend on those clients being installed
  and signed in; the paid APIs are the fallback.
- The package names nobody: `roster.json` and `agent.toml` define your owner name, agent names, personas and specialist
  worker pools, while the four reference folders (`coordinator/`, `librarian/`, `engineer/`, `private/`) ship generic
  starter examples without the author's skills, memory or operational data.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md): a failing test first, records over guesses, a concept budget, releases only
through the gate. Security concerns: [SECURITY.md](SECURITY.md).

## Citation

```bibtex
@misc{tabularium2026,
  title  = {Tabularium: An Owner-Judged Agent Framework},
  author = {Tong, Hogan},
  year   = {2026},
  url    = {https://github.com/Tonguso/tabularium}
}
```

## Licence

Apache License 2.0. See `LICENSE` and `NOTICE.md`.

## Disclaimer

Tabularium is a personal project extracted from one person's running system. It is not a product, carries no
warranty, and gives the agents real rights on the machine it runs on: a shell, the file system, email and a messaging
bot. Read [SECURITY.md](SECURITY.md) before running it.
