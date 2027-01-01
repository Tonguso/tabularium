# Tabularium: An Owner-Judged Agent Framework

Version 1.10, 1 January 2027

## Abstract

Tabularium is a framework for running a small cast of AI agents on behalf of one person. It was built by that person
with coding agents over six weeks of daily use, and it is published here as working code with over a thousand offline
and stateful invariant tests. Its organising principle is simple to state and turns out to be hard to keep: no part of
the system believes what another part says about its own work. Where a conventional agent harness puts a rule in a prompt
and trusts the model to follow it, Tabularium writes a record and has the runtime check it: a task that was started, a
question that was asked, an answer that was given, a file that was delivered, a check that ran, a figure quoted from a
tool receipt. The owner is the only judge of quality; the records are the only authority on fact. This paper describes
the design, the mechanisms that implement it, the failures that produced each one, and what the approach cannot do.

## 1. Introduction

Most agent frameworks are built around the model: a loop that calls it, runs the tools it asks for, and returns its
last message. The framework's job is to make that loop convenient. The approach works for demonstrations and breaks
in daily use, for a reason that has nothing to do with model quality. A model produces text, and text can say
anything. "I have started the research" is one sentence whether or not a job exists. "Done" is one word whether or
not the file was written. A rule in the prompt ("never say done unless the file exists") is more text, and the model
follows it most of the time, which in daily use means it fails every few days.

Tabularium started as a chief-of-staff agent on Telegram for one owner and grew, failure by failure, into a framework
whose every mechanism answers the same question: what record, that code can read, says this actually happened? The
owner's complaints drove the design. An agent said work was running when it was not; the fix was a record of started
work that the runtime checks before a reply is sent. An agent asked the same question twice because the first answer
arrived while it was busy; the fix was a durable decision that a reply binds to. A build was accepted three times on
its builder's reports and crashed on first use; the fix was a declared check that runs on the delivered bytes and a
verdict that says how the reviewer knows.

The result is a system that is unusual in three ways. It is **owner-judged**: agents propose, trial and diagnose, but
nothing about how they work changes without the owner's own words. It is **record-first**: every claim, question,
confirmation, requirement and delivery is a row or a file before it is a sentence. And it is **operated like
software**: self-tests, a supervisor, release gating, scorecards, traces, incident reviews, and two independent coding
agents that change the code and check each other's work.

## 2. Design principles

Six rules explain almost every part of the system, and a proposed change is checked against them before it is made.

1. **The owner is the only judge.** Agents may notice a mistake, diagnose it and propose a fix, and the system tests
   the fix, but no rule changes without the owner's words.
2. **Records, not memory.** Anything that must survive a turn, a crash or a restart is written to a database or a
   file before it is acted on. The model's context is a view of the records, never the source of truth.
3. **Declared, not inferred.** Where the runtime needs to know something about a reply (what it answers, whether it
   started work, whether it was a correction), the reply declares it in a structured field and the runtime checks the
   declaration against the records. Nothing is inferred by reading prose.
4. **Nobody's word for their own work.** A worker's "done", a delegate's report, a model's grade of a model's answer:
   each is an assessment, stored as such, never a verdict. Verdicts come from checks the runtime ran.
5. **The code says no.** Rules the model could skip are enforced in code, and the refusal is visible: an undelivered
   reply is sent back, a blocked delivery says why, an unproven item is named to the owner as unproven.
6. **Fix the design, not the symptom.** A failure is a decision that allowed it. The fix removes the decision for
   every path that shares it, with a test that failed before. Patches, retries and special cases are refused.

## 3. Architecture

### 3.1 The cast

Agents share one engine and have separate identities, skills, memory, folders and optional Telegram bots (conversing
over the local dashboard browser when no bot token is configured). They never share a conversation and never read each
other's files.

| Role | Purpose | Delegates to | Notes |
|---|---|---|---|
| Coordinator | Research, analysis, coordination of the others | Librarian, engineer | Singleton; owns briefs, acceptance and the report to the owner |
| Librarian | Evidence gathering, knowledge records | Nobody | One or more specialists; configurable parallel worker pool (`workers`, default two); runs under the caller's budget |
| Engineer | Implementation on the owner's machine | Nobody | One or more specialists; configurable parallel worker pool; builds and tests in isolated Git worktrees |
| Private agent | Personal matters, in confidence | Nobody | Singleton; no shell, no delegation, no learning loop, no shared facts; records closed to maintainers |

The package itself names nobody. Four roles in code declare whether an agent in that role delegates, how many workers
it runs by default, whether the owner's corrections start a diagnosis, and which tools it may hold; the installation's
`roster.json` names the owner and the cast, and each agent's `agent.toml` holds its own wording, work roots and worker
pool size. The coordinator and the private agent are singletons; an installation may run one or several librarians and
engineers (for instance a filings librarian beside a macro librarian) without adding code.

Why several agents, when any agent can run workers? A worker is the same agent in another process: the same memory,
skills, tools and privileges, there so the agent keeps answering while long work runs. Separate agents give what a
worker cannot. First, privilege boundaries: no agent holds every tool, and the private agent's records are read by
nobody else, whereas a worker carries its parent's whole reach. Second, independent review: acceptance means
something only when the reviewer did not do the work, and a worker shares its parent's method and blind spots. Third,
a small, relevant context: each agent loads only its own memory and skills, where one agent in every role would carry
all of them on every turn. Fourth, isolation: a stuck agent does not take the others down, and each can run its own
model route. Fifth, separate conversations, so a confidential thread and a code review never share a history window.
The number four is not essential; the divisions that matter are privilege, independence of review and context size.

### 3.2 The machine

A supervisor, the configured agents, and a dashboard run on one machine across Windows, Linux or macOS. The supervisor
starts the others, adopts them after its own restart, watches heartbeats, and restarts a crashed process with a
crash-loop guard; a planned exit is acknowledged and never counted as a crash, and the supervisor itself runs from the
exported snapshot of the running release (`cli.supervisor_on_the_release`) so an uncertified or failed commit in the
checkout can never prevent cold starts after a reboot. `supervisor.live_status` derives each agent's status (`ready` vs
`working`) across both its foreground chat process and any background workers holding a live OS `worker.lock`, while
messaging readiness stays tied to the foreground process so chat stays open while background workers run. Each agent is one Python process holding
a durable inbox, the shared engine, and optionally a Telegram connection: when no bot token is set in `.env`, the agent
runs in local browser mode (`LocalBot` in `channels/owner_telegram.py`), conversing through the local dashboard
(`<http://127.0.0.1:8220>`) over the exact same `DurableInbox` and `Outbox` without requiring a phone account, while
unedited `<placeholder>` lines in `.env` are ignored cleanly on startup and ChatGPT Plus/Pro OAuth tokens (`/openai connect`)
persist via Windows DPAPI or POSIX `0600` files (`POSIX0600:`). Long work runs in a separate worker thread or process per task,
with an OS file lease (`msvcrt` on Windows, `fcntl` on POSIX) that survives manager restarts, while every SQLite store
shares one concurrency contract (`PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=30000` and
`BEGIN IMMEDIATE` write transactions) so concurrent worker pools never fail with writer lock collisions. The dashboard
is a local web page that reads the records and subscribes to live Server-Sent Events (`/api/stream`); it never commands
an agent.

| Part | What it is |
|---|---|
| Inbox | A small WAL SQLite database per chat: waiting messages (from the local browser, Telegram or voice), follow-ups, updates to running jobs, usage events |
| Engine | Shared code: the turn loop, the concurrent tool dispatcher, the reply envelope, the provenance egress and citation safety rails |
| Task store | SQLite: tasks, the events of their lifecycle, decisions, controls, delegations, requirements, proof |
| Outbox | Every outgoing message, written before it is sent (rendered live on the dashboard and retried in order to Telegram after an outage) |
| Memory | One text file per agent, a searchable conversation archive, and a shared work-fact and vector store across non-private roles |
| Skills | Folders with a written method (`SKILL.md`), plus optional deterministic validators (`checks/*.py`) and helper scripts (`scripts/*.py`) |
| MCP bridge | Optional `[mcp_servers.<name>]` stdio and HTTP JSON-RPC 2.0 tool servers folded into `use_tool` with `env_passthrough`, receipts, approval gates and `private`-role exclusion |
| Checks | An isolated daily self-test, a self-test after every model-client update, weekly memory exam and review |
| Desktop | The owner's screen, mouse and keyboard as one tool, taken per task on the owner's yes |

![Figure 1. The machine: one agent process, its records, the worker, the supervisor and the dashboard](figures/fig1-machine.svg)

*Figure 1. One agent process and what surrounds it. The records are the only authority on fact; the dashboard reads them and never commands an agent; the owner's dashboard answers re-enter through the same inbox as a message.*

### 3.3 One message, start to finish

Every message becomes one turn: the model reads the message and the current records, uses tools, and returns one
reply. The path is the same for all four agents.

1. The owner sends text, a voice note, a video, a document or a photo—either in the local dashboard browser
   (`<http://127.0.0.1:8220>`) or on Telegram. Voice is transcribed with roster and thread
   vocabulary hints and answered in spoken register without a batching delay; video transcription runs on its own
   background thread so multi-minute transcription never holds the chat lock. The owner can also speak to the
   coordinator through an optional local microphone and speaker: a separate process that recognises its wake word on
   the machine, sends nothing out before it hears it, and puts what was said into the same inbox, so a spoken request
   is the same turn, with the same tasks and conversation.
2. The inbox records the message durably, with its message id. A message that arrives while a turn is running is
   queued, and the running turn is told about it at the next tool result, not after it finishes. A photo album
   reaches the inbox as one update per photo and is treated as one message: one turn, one reply, one queue notice.
3. The request is built from the saved history plus what is true now on the wire copy only: core memory read fresh from
   the file is pinned to the opening seed message of the window so completed intermediate exchanges stay byte-identical
   for provider prefix caching across turns, while volatile turn context attaches to the latest message—this turn's
   notes (including local attachment paths such as `Saved originals:`, which stay wire-only and never enter persisted
   conversations), live task status scoped to the request, the questions still open, the owner's answers to this chat's
   questions over the last two days (rulings that bind every later question, from any turn or worker), and a runtime
   note if the owner has corrected the agent twice in the current thread. API routes also attach tool-list cache
   breakpoints on Anthropic and per-chat continuation state on OpenAI Responses.
4. The model works: tool calls are executed by the runtime, each leaving a unique receipt on disk before and after it
   runs. When a step calls several side-effect-free read, search or delegation tools at once, the runtime runs them
   concurrently and returns results in call order. Engineers inspect Python files structurally with AST `code_outline`
   and `code_references` tools before reading whole files; browser navigation numbers visible interactive elements as
   `@e1`, `@e2`, … so `browser_click` and `browser_type` act without brittle CSS selectors; and shell subprocesses run
   through a unified cross-platform `ExecutionHost` (`core/execution_host.py`) that bounds execution by foreground shell
   exit rather than grandchild pipe EOF (`CancelSynchronousIo` on Windows, non-blocking `select` drain on POSIX),
   terminates full process trees on timeout via Windows Job Objects or POSIX process groups without killing healthy
   background daemons on normal exit, and wraps background worker commands in Linux `bwrap`, macOS `sandbox-exec`, or
   Windows kernel Job Object UI/clipboard and child-process limits (`JOBOBJECT_BASIC_UI_RESTRICTIONS` +
   `JOBOBJECT_EXTENDED_LIMIT_INFORMATION`) paired with write-root screening against `boundary.writable_roots()`. External
   Model Context Protocol servers declared under `[mcp_servers.<name>]` in `agent.toml` (`tools/mcp_client.py`, stdio or
   HTTP JSON-RPC 2.0) are excluded from the `private` role, stripped of `.env` secrets unless explicitly listed in
   `env_passthrough`, and folded into `use_tool` as one-line `mcp__<server>__<tool>` entries so twenty external tools
   add zero schema bloat to ordinary turns while writing the same `actions/*.json` receipts and parking mutating calls
   when `confirm = true` or external taint is active. Tool outputs above a size are archived to files
   the model can read back, not kept in context. The request carries in full only the tools that are used often; the
   rest are one line each inside a single tool, `use_tool`, which returns a tool's full instructions the first time the
   model reaches for it in a turn and runs it on the next call. The runtime runs the named tool as itself, so
   approvals, the path boundary and the receipts are the same either way.
5. The model returns a reply envelope: the reply text, what it claims (work started, question asked, request
   handled), which of the owner's messages it answers, whether the owner just corrected it, and proof-carrying
   `citations` (`[{claim, tool, quote}]`) binding factual figures from structured source tools to exact quotes in this
   turn's receipts.
6. The runtime checks the claims against the records. A promise of work with no job started, a reply that leaves
   out one of the owner's messages, a status that contradicts the task store, or a novel figure after a structured
   source read whose `citations` are missing or absent from this turn's `actions/*.json` and archived tool outputs: the
   reply is sent back to the model with the discrepancy, once, with zero extra model judge calls.
7. The reply goes to the outbox (appearing immediately on the local dashboard via SSE, and on Telegram when a bot
   token is configured), quoting the message it answers only when the owner has sent something else since. If it asked
   a question, the message id is recorded on the decision.

A background task is the same loop in a worker process, with checkpoints, a lease, requirements and a delivery gate.

![Figure 2. One message, start to finish](figures/fig2-one-message.svg)

*Figure 2. One message, start to finish. The reply's declared claims and proof-carrying `citations` are checked in Python against the task, inbox and `actions/*.json` receipts before anything is sent; a discrepancy goes back to the model once.*
Work that fits in the turn is done in the turn, with the agent's own tools; a worker is for research, long jobs and
work spanning many steps, because a worker starts without the turn's context and asks the owner again what the turn
already knew.

## 4. Records

The task store is the heart of the framework. Its tables, and what each one makes impossible, are the clearest
description of the design.

### 4.1 Lifecycle

A task's status changes only through named operations in one table: claim, run, park, wake, ask, answer, finish,
stop, recover, resume, reopen, cancel. Each names the states it may start from and the states it may lead to; a move
outside the table raises and writes nothing, and a move only succeeds if the task is still in the state the caller
read. A question about a finished task cannot silently reopen it; reopening is its own operation. Before this table
existed, task status was written by thirteen statements in two files.

The same module says what each status means for the question every reader asks, "is this task still going?": a
worker holds it or will pick it up, it waits on a delegate, it waits for the owner's answer, or it is at rest. No
other module keeps its own list, and a test fails on a status that has no meaning assigned or a list kept elsewhere.
A task paused for a release is still going.

Every move also appends an event to the task's history, in the same transaction as the status change, so the row
and the history cannot disagree. A fact that a transition established travels as that event's data and has no other
copy: the completion verdict is the data of the finish event, and it stops standing the moment the task moves on.
A task is created with its first event; when it parked and whether work was started are read from the events.

### 4.2 Decisions

Everything an agent asks the owner is a decision: one durable row with the question, the task, the Telegram message
that asked it, and later the answer, its source message and the owner's quoted words. Two kinds exist. A question
("30 names or 50?") is answered by the owner's next message, or by a reply to the question's message, which binds
directly. A parked action (send this email, run this command) stores the exact inputs and runs only on a yes, whenever
it comes; a late yes is still a yes, and a restart forgets nothing. The verdict names its action: the ask goes out with
Yes and No buttons that carry the decision's identity, and a tap, or a plain yes or no sent as a reply to the ask, settles
it at any time. A typed yes that names no ask settles nothing; the agent is told the action still waits. An action
identical to one already pending is asked again, never parked twice. A verdict that arrives while the turn that asked is
still running is carried out inside that turn, and the outcome joins the turn; it is never handed to the model as text. The runtime parks, never the agent: the danger
screen parks the action it stops, beside any question already pending. An agent has no tool to park its own action, so it cannot ask approval for a command it is free to run and
describe the result as the system's caution; the one way an agent attaches an exact action to a decision is in answer
to a worker's pending question, and that ask reads as the question and the command. One pending question per task is enforced by a
unique index. A task's question waits as long as the task does. A conversation question lives until the owner's next
message in the chat: that message answers it, by quote or by replying to it, or the question lapses, leaving the
per-turn evidence while staying in the record, where a late quoted answer still settles it. Before this rule nothing
closed a conversation question; after five weeks the coordinator carried 99 of them into every turn, 60 older than
three days, as 36,000 characters of evidence that Anthropic's note on agent memory (November 2026) would predict to
lower adherence rather than raise it.

### 4.3 Requirements and proof

A task carries its obligations with it. The brief and every later owner or coordinator instruction become numbered
requirements in the database (controls carry a typed `origin`: `'owner'`, `'coordinator'` or `'runtime'`, so internal
runtime wakeups such as watched-PID notifications never pose as scope changes or uncovered instructions); a later
checklist can add or revise, but omission never removes one. Each requirement can declare a check:
a command to run against the delivered file, or a literal the file must contain. The runtime runs the check on the
exact bytes (recorded by hash), stores the observed output as proof bound to those bytes and that requirement, and
derives the status: passed, failed, or unverified. When a command check passes on a delivered file, the runtime runs
the same command once more against a zero-byte shadow file in place of the deliverable: a check that still passes
(`exit 0`, or a bare path-existence test) is rejected as vacuous rather than recorded as passing proof. A changed file,
a changed test, a rework or an interrupted check makes the proof stale. Model prose about a requirement is stored as
an assessment, never as proof. A requirement with no declared check (a comparison, a conclusion, a recommendation) is a
judgment item: the owner judges it by reading the result, and the runtime says nothing about it; calling
`verify_requirement` on a judgment-only item returns a structured `unverified` record rather than a tool error, so a
worker checking a finished prose report cannot trip the repeated-failure runaway guard. Whether every
instruction carries a declared requirement is guidance shown to the worker, never evidence against finished work.

### 4.4 Completion

"Finished" is derived, not declared, and every ending of a task names who acts next: the worker again, a delegate,
the owner, or nobody because the work is done. A task finishes only when every declared check has current passing
proof, no question to the owner is pending, no instruction is undelivered, and every delegated piece has been reviewed.
A delegate that returned just before its parent paused wakes the worker once with that delivery; a checkpointed process
wait (`wait_for_pids`) whose watched PIDs have already exited before `finish()` runs queues an immediate continuation
instead of stranding the task; a review with unmet
items closes the request and records the unmet items as explicit gaps rather than leaving the task unable to end; and
when a worker declares `blocked` or `waiting` with no question of its own, `completion_feedback` asks it once before
ending so genuine blockers reach the owner in the worker's own words without runtime boilerplate. A worker that claims completion while failing a declared check stays in
"needs attention" with a record of what failed. The earlier design ran three self-review retries on an unchanged draft
and accepted "done" with a clear blocker; both were deleted when derived completion replaced them.

What completion could not confirm never changes the owner's message. The result reaches him as the worker wrote it;
`TaskStore.for_caller` is the single check distinguishing work addressed to the owner from internal delegations, trials,
diagnoses and method reviews, so the dashboard's Checks segment lists only owner-facing gaps alongside a line on the task's card. Two earlier versions prefixed the message instead, and both produced the
same complaint: a complete report arriving under "not complete" because a requirement no machine could check, or the
runtime's own resume note, had been counted against it.

The same decision now also runs before the worker's final reply is accepted, while its tools are still available.
Failed or missing proof can then be repaired in a bounded number of attempts, valid proof is kept, and a genuine
wait or blocker is respected; only then is the reply final. This reuses the one completion decision and the
existing retry path rather than adding a second checker.

### 4.5 Receipts, checkpoints, activations, release

Every tool call writes a receipt before it runs and the outcome after, so a crash leaves the action's status known
rather than guessed, and a worker resuming from a crash inspects receipts before repeating an external action.
Receipts are read only for a tool call whose result is missing from the saved history, newest first; an ordinary
request opens none, so the time to answer does not grow with the number of calls an agent has ever made.
Workers checkpoint progress, facts, assumptions and decisions. The reply envelope's "work started" claim is backed by
the task history: a task that was not under way went to work in this turn, however it was set going. Each task records
the commit of the code it ran on.
An email has one owner: while a task under way has it in its brief, the conversation leaves it to that task, and the
same file to the same people is sent once whoever asks. The conversation and its workers read the owner's messages
from one inbox.

### 4.6 Outbox

Every message to the owner is written to a per-agent outbox before the send is attempted. A network failure or a
"not now" from Telegram leaves it queued; a retry thread delivers in order, dropping the connection pool before
retrying, and a chunk delivered more than two minutes late says when it was written. A stall shows on the dashboard
within a minute. A rejection by Telegram itself falls back to no quote, then plain text, and is marked failed only
after that. All Telegram HTTP traffic shares one transport owner (`channels/owner_telegram.py`) with per-thread
isolated `requests.Session` pools—keeping long-polling `getUpdates` sockets separate from foreground API calls and
bounded-timeout file downloads—proactive 45-second idle keep-alive eviction, fresh-session retry on connection resets,
and non-fatal `send_chat_action` presence hints ordered ahead of conversation-history mutation so a dropped `"typing…"`
ping never aborts a turn or leaves an orphan user message.

## 5. Working together

### 5.1 Delegation by contract

Agents do not talk to each other. The coordinator writes a brief, because an AI writes a better prompt than a person,
and the brief is a contract: numbered completion items with the critical ones first, how each will be verified, an
early judgment slice the delegate finishes first, a budget target the delegate sizes its work by (never a stop), and
a completion condition. One shared `specialist_client` handles both research and engineering specialists without
arbitrary wall-clock `deadline` cancellation—long work is bounded by worker leases, heartbeats and explicit
pause/cancel controls rather than guessed clock timers that assassinate healthy multi-hour runs mid-flight. Local
delegation runs in-process with credential scrubbing and an audited SQLite record rather
than spawning a fresh interpreter per call. The request is recorded against the coordinator's task. The coordinator can
read the delegate's checkpoint, answer a question it stopped on, steer an active request or release its next stage
without a rework penalty (`steer` and `resume`), rework named items when a delivery falls short, or rescope by adding
obligations; it cannot silently remove one.

![Figure 3. Delegation by contract](figures/fig3-delegation.svg)

*Figure 3. Delegation by contract. The brief is the agreement; the delivery is bound to it; checks run on the delivered bytes; acceptance comes from the checks, and anything that changes the owner's world records a decision for him at acceptance.*

### 5.2 Waiting without a slot, staged pipelines and isolated worktrees

When a coordinator's task is waiting on a delegate, it parks: the worker slot is freed, the runtime polls the delegate
without model calls, and the task wakes when the result returns or the delegate asks something. A hand-off made from
a conversation starts the delegate at once and creates the receiving task already parked, so the hand-off never queues
behind unrelated work. A downstream delegation may also declare `inputs_from` naming one or more upstream request ids:
the runtime holds it staged while the upstreams run, binds their verified output paths and SHA-256 digests into the
downstream brief when they finish, and dispatches the next stage inside the monitor poll with zero intermediate
coordinator turns.

When the coordinator submits a brief, the runtime attaches the closest past accepted brief exemplar and up to two
matching past brief failure lessons (deduplicated by request id) alongside verified shared work facts, and enforces
the division of labour in code: a coordinator task that runs more than six solo web or browser fetches without a
librarian delegation (or an explicit `solo:` checkpoint note) is refused at the seventh call and told to delegate the
multi-source reading.

Engineering tasks whose allowed paths lie inside a Git repository run inside a detached `git worktree` under the
engineer's task state rather than on the live checkout. Cancellation discards the worktree cleanly; requirement checks
execute against the isolated bytes before any merge; normal acceptance merges both uncommitted edits and Git commits
made since the task's base commit (`core.quotepath=false`) into the live repository; and an owner-tier task holds the
verified worktree unmerged until the owner answers yes.

### 5.3 Acceptance and the owner's view

Both agents work from one agreement: the delegate's requirements and every later clarification are one authoritative
record, the same record completion reads, with no separately maintained acceptance checklist. Delivery is blocked
until every attached result is read and reviewed, and acceptance is bound to a specific returned delivery: a request
still in flight cannot be accepted, and a review with unmet items records the gap (or reopens the request on rework).
Acceptance is one verdict per item, each saying how the reviewer knows: ran (executed, launched or opened it), read
(inspected its content or output), or report (the delegate's word). A ran or read claim with a declared check derives
its status from the check; the reviewer's judgment is recorded apart from that machine proof, and report-only items
stay unverified and appear in the dashboard's Checks segment as not run by the reviewer. When the coordinator reviews
work produced on the same model-provider family it is currently running on, and another provider key is configured,
acceptance is refused until a cross-provider adversarial disprover check has run on a different provider family with
independent artifact inspections attached; an item the disprover flagged cannot be marked met without passing machine
proof. A rework preserves the proof of items that did not change. The delegate's own result is kept as fetched, and
its DONE, OPEN, EVIDENCE and COST lines are appended unedited beneath the coordinator's verdict, so the owner reads
what the delegate claimed and what it left open. A scorecard records, per request, what was asked, delivered, verified
how, at what cost, with how many reworks.

Review has to converge. The Claude Code team's account of its own code review (October 2026) found that one change
went through more than fifty rounds of agent review and fixes, most of them re-flagging old code, and that a cap of
three rounds before the author rethinks raised once-through passes from 65% to 78%. Tabularium enforces the same cap
at the delegate tool: three reworks on one request, then the coordinator either accepts with the open items marked
not met, so the owner sees them, or writes a new brief. An item the current review accepted as met cannot be sent
back again. Each rework snapshots the artifacts behind the items sent back, and the next review records whether the
delegate changed them or waved the finding off; the weekly scorecard counts both, which is the post's measure of
reviewer noise, taken from the record instead of the reviewer's opinion. A verdict that rests only on the delegate's
word is refused until a cold reader, a stateless model call that sees the result and the numbered requirements and
nothing of the coordinator's conversation, has read that exact delivery. Finally, a request can be submitted as owner
tier, naming why the owner's yes is needed before the result is applied (it touches his machine, his index
calculation, his reference data, or sends on his behalf); acceptance then records a decision for him, because the
coordinator's accept is never the owner's approval. Everything else is applied on green checks without him.

The review itself is examined. A record in which every item is met says the same of a reviewer that is never wrong
and of one that never looks: in one month the coordinator marked 168 of 168 delegated items met, most by reading
alone. So each week the production coordinator, in a disposable process with its real method and a scripted
delegate, reviews nine small staged deliveries twice, once clean and once with one planted defect whose ground
truth is certain: a total that is not the sum of its rows, a figure from the wrong year, a declared check that
passes and proves less than its item. It is told only that the request has returned. Two numbers are read from the
task store after the process exits: defects caught of defects planted, and clean deliveries sent back of clean
deliveries, because a reviewer that rejects everything catches every defect. The first run caught nine of nine and
sent back one clean delivery of nine, for a source note it judged too vague. A review also records the provider
that reviewed and the providers that did the work, and the scorecard counts reviews made by the worker's own
provider, which shares the worker's blind spots.

The earlier acceptance kept three copies of the agreement (the requirements, the verdicts on the delegation row and
the scorecard) and never checked that the delegation had returned, so a report-only verdict could accept work still
in progress and a rejected requirement could vanish in a rework. Both were found by reading the code, not by an
incident, and replaced within the day.

### 5.4 Privacy by role

The private agent has no shell, cannot delegate, holds the smallest tool set, and its memory and conversations are
never read by the maintainers or the other agents; only its tool records may be inspected. The rule is enforced in
code and in the contribution rules, and the operations log notes compliance on every change that could touch it.

## 6. Talking to the owner

### 6.1 Asking

Questions and confirmations are decisions (section 4.2). The reply that asks carries the decision id, so the owner's
reply to that message answers it directly, with no search through history. The owner's answer arriving while the
agent is busy is recorded and delivered to the worker as a control at its next safe point. A question about a shape
goes out as the picture with the candidates drawn on it, red boxes and labels on a crop of the agent's own render,
with one plain question, not as a numbered list of geometry.

### 6.2 Waiting on an answer

A worker that asks the owner something ends its turn at the next settled action boundary: the current tool result is
saved, nothing further is started, the slot is freed, and the answer queues the continuation. Before this rule a
worker kept executing for minutes after asking, holding the slot while the next job waited.

Questions and parked actions are asked in the chat and answered there, by a reply or by the owner's next message;
nothing an agent needs the owner's word on goes anywhere else. The dashboard's "Waiting on you" page is for the
fundamental changes: every proposed skill edit, oldest first, each opened and judged in place, the verdict travelling
through the same durable inbox as any message and settled by the runtime the moment it arrives. For a week the page
also listed every background task's question and every parked action, and the owner answered a command's approval
there as a line of JSON; approvals belong in the conversation that produced them. Before this page the questions existed only in the decision
store; nineteen of them had accumulated, visible only inside the dashboard's chat, and each answer meant finding the
question and typing a reply.

### 6.3 Corrections

Every reply names, by message id, which incoming messages corrected the agent. The ids come from the durable inbox
and the owner's own reply references, never from text copied back; a runtime warning carries no id and cannot be
counted (twice in October a warning injected by the runtime was recorded as the owner's correction and diagnosed as
his words). Corrections collect, and once the thread has been quiet for ten minutes one background diagnosis runs for the whole thread: what the agent did, what the owner expected,
why, and whose fault it was. A fault in the agent's method becomes a lesson: the decision in the method that allowed
it, anchored in the method file, the other observations it explains, and the edit that removes it; a one-off
misreading records nothing. A fault in the runtime becomes a report for the coding agents. The diagnosis never speaks to the owner and cannot ask him anything; he reads the digest when he
chooses. After two corrections in a thread, the agent's next reply may not explain, justify or propose anything:
when what the owner wants is clear from his words it acts and tells him in one line what it is doing, and it asks
only when his instruction is genuinely unclear, one plain question in his words. Until 2026-11-14 that
reply restated his point and asked whether that was right, a rule from a night of arguing about a formula; by the
time the corrections were "it is broken again" the question read as a stupid one, and each "yes, fix it" the agent
had marked as a correction earned another, four in a row. The owner's next message closes the burst whatever its
words, and a new burst needs two new corrections. A message carrying the owner's strong language
is marked by the runtime and must be called a correction or not before the reply goes out; the judgement is recorded.

The same diagnosis also receives failures the runtime records itself, each marked as the runtime's record and not the
owner's words: a lesson that recurred on a real task, a declared check that failed on a delivered file, and—for the
librarian and engineer—a delegation sent back for rework or accepted with unmet critical items, so specialists
diagnose their own failed deliveries with the coordinator's item-by-item critique and the worker's action trace.
The diagnosis then drafts its lesson from the actual run rather than from a hand-written note about it.

### 6.4 Quoting and coverage

A reply quotes the message it answers only when the owner has sent something else since; every reply declares, by
message id, which of the owner's messages in the turn it answers, and a reply that leaves one out is sent back once.
Ids replaced copied text here too: an unrelated, unknown or invalid id cannot match by resemblance.

## 7. Memory

An agent's memory is one text file, readable by the owner, plus a searchable archive of every conversation and a
shared store of provenance-checked work facts across the three non-private roles. The model remembers nothing between
turns; the current file is read fresh on every request and pinned to the seed message of the wire window, with active
sourced preferences, active sourced decisions and active sourced domain facts (`domain_fact`: stable project, desk and
workflow facts) surfaced into core view, so a correction, decision or domain fact is in force
from the next request without invalidating cached intermediate turns or leaving older copies behind. One tool writes memory
under an OS file lock (`msvcrt` on Windows, `fcntl` on POSIX), credential strings (`sk-…`, `ghp_…`, bot/bearer tokens,
private keys) are rejected at write and exam boundaries, and a decision, preference or domain fact of the owner can be
written only with a genuine owner-channel message cited and the owner's words quoted, which the runtime
checks—rejecting background worker transcripts (`task_state/background/*/conversation_<chat>.json`), where the model API
carries runtime briefs, delegation contracts and continuation prompts under `role="user"`, across `memory_store`,
`ConversationRecall` user-speaker recall, `learning` approval checks, `skill_record` and the weekly exam. Because an
agent busy editing a deliverable can forget to record a durable statement mid-turn, a quiet-period
extractor scans newly archived owner-channel messages ten minutes after a conversation goes idle, views the newest
prepended facts from the head of `## Sourced facts`, suppresses near-duplicate re-extractions by bigram Jaccard overlap,
and passes each candidate through the exact same source-message, origin, credential
and verbatim-quote gate before saving or superseding a prior fact. Verified tool observations (`actions/*.json` SHA-256 receipts) about APIs,
data sources and repositories also index into a bi-temporal shared work-fact store (`valid_from`, `valid_to`,
`superseded_by`) across the learning roles (the private agent is excluded by its role table in code), so discoveries
made by one specialist travel automatically with later briefs and tasks while superseded endpoints or schemas retire
cleanly from default recall without erasing history.

Search across memory passages, the conversation archive and shared work facts combines SQLite `FTS5` (with CJK
overlapping bigrams and corpus-wide Lucene BM25 IDF scoring), offline bilingual English–Chinese concept expansion, and
optional SQLite-cached `float32` cosine embeddings fused via Reciprocal Rank Fusion (`hybrid_rrf`), while archive
ingestion tracks a per-chat inbox watermark so importing new turns touches only newly arrived messages. Two
checks run weekly. A memory exam takes ten durable things the owner said that week (excluding secret-bearing messages
and one-deliverable instructions; wire-only attachment paths never enter the archive), turns each into a question via a
separate model, and supports two explicit modes: `mode="consolidation"` (`read_memory` only, isolating `memory.md` for
candidate tidy-up gating) and `mode="recall"` (the full memory and archive toolset); the score is shown on the
dashboard with the missed questions. A
memory review stages exact tidy-up edits across every role, binding owner approval to the exact baseline hash,
candidate hash, and a paired consolidation exam run on one shared question set and answer key (with isolated `rehearsal()`
readers and action stores across parallel tool calls, refusing empty or incomplete passes while retaining immediate owner
corrections made after staging). The review also reads
every current sourced fact against the owner's later messages on the same words, and a separate model says whether he
changed it, naming his message and his words; a changed fact is a candidate like a duplicate. This is the offline
consolidation that Anthropic's note on agent memory calls dreaming, done where the framework already has what it
needs: every fact carries the message it came from, so the record can be read forward from there. The first need for
it was found by the coordinator itself: the memory file had carried two current email methods for two days, the
second of which the owner had set in his own message.

Core memory keeps 100% of an agent's own active sourced preferences, active sourced decisions and active sourced domain
facts in the cache-stable seed message (`window[0]`), rendered with the owner's verbatim `"quote"` alongside any agent
paraphrase so an over-broad paraphrase never overrides his words, while shared `work_facts` retrieval on `window[-1]`
excludes the agent's own facts (`exclude_agent`) so cross-agent preference sharing never duplicates `window[0]`. Core
memory also keeps the standing matters of the owner's life and active working threads. A message that names an
open thread or a standing matter arrives with its newest archived turns from before the conversation window, plus
matching cross-agent shared work facts, labelled as historical evidence—without requiring hand-maintained keyword lists
for every new project. The default conversation window retains `(60, 90)` compact tool-stripped exchanges (a full
workday of active dialogue in the cached prefix), owner-facing background workers receive a read-only excerpt of recent
conversational owner messages in `episode_seed`, and background worker transcripts never write to or lock
`ConversationRecall` (`conversation_recall.sqlite3`).

## 8. Learning

Agents never quietly rewrite their own rules. Skills are folders of written method, separate from who does the work
and what it costs, so a method can be published without the practice. The loop that changes a method has one
principle: a failure is an observation, and a lesson is a claim about the decision in the method that allowed it.
The edit that closes a lesson removes that decision; a rule that must be remembered is a sign that the method still
permits the failure.

The first month of the loop had produced the opposite. The coordinator's register held 144 candidates in 23 dockets
and 19 applied edits; every applied edit was a line appended to a skill's ledger and none rewrote a rule, while one
failure (briefs whose acceptance was stated in prose, so no script could verify the result) had recurred 116 times
and was still a candidate. The record was the unit of thought: one failure, one edit, appended because appending
needed no quotation and no judgement about what it replaced. The redesign of 2026-11-10 changed what the tool
accepts rather than what the agent is told.

1. **Observation.** A failure noticed by the agent, by a worker's checkpoint or by the owner's correction is recorded
   as an observation: text, time, source and task. Observations are evidence; they are never merged away, and an
   observation that belongs to a docket never expires.
2. **Cause.** To propose an edit, the agent names the cause: a claim about the decision in the method that allowed
   the failure, with an anchor the runtime checks, a passage quoted exactly from the method file, which the edit
   must then rewrite and never lengthen, or the statement that the method is silent at a named place, the only case
   in which a line may be appended. The length rule came on 2026-11-14, when all fourteen pending edits had kept or
   reworded the anchored rule and added sentences after it: a rule beside the old one is a patch, and a gate that
   checked only the anchor and the observations let every one through. A replacement at most as long as the passage
   it replaces has to delete the rule that allowed the failure. The same day the owner put the length rule in its
   place: the growth was a symptom, and the disease was that nothing in the path made the agent reason about the
   method before touching it. A proposal now has the shape of that reasoning. It quotes, from the anchor, the words
   that carried the decision, and the runtime refuses an edit in which they survive, so a rule cannot be kept with a
   new one beside it. It names two designs considered, and the owner sees which was chosen against which. And the
   runtime itself searches the agent's other skills for passages carrying the same rule and refuses the proposal
   until each is edited in the same go or kept with a reason, because a library of thirty skills had let one rule be
   rewritten in one and left saying the old thing in five. Two pending rewrites conflict only when they touch
   overlapping text or the same Markdown section of a skill file, so an unreviewed edit in one section never blocks an
   unrelated fix in another; a second edit to the same section must explain the first's observations and replaces it.
   Where a failure or recurring calculation can be handled mechanically rather than in prose, a lesson may instead
   propose a deterministic Python validator (`skills/<skill>/checks/*.py`) or reusable helper module
   (`skills/<skill>/scripts/*.py`), syntax- and AST-checked to forbid network, shell or destructive imports, which
   runs at zero prompt tokens. The act itself was
   restated in the tool, at the owner's word: a lesson is not an append to a list of rules; before proposing, the
   agent reads every skill the cause could touch, and the edit is a deletion, a replacement, a check or helper script, or an
   addition only where the method is truly silent. The agent also names the
   observations the cause explains. One instance is enough when it carries a
   receipt (the owner's message or a task record); a claim with neither a receipt nor a second instance stays an
   observation. The runtime checks the anchor and the observations; the claim itself is the owner's to judge
   against the instances it cites, as every edit is.
3. **Dockets and method review.** The runtime proposes which observations belong together, from the same similarity
   measure the digest used, and stores the docket; only the owning agent confirms or reverses membership, so a wrong
   merge is undone without loss. Each observation carries its own review state (proposed, member or excluded) on its
   record, and the runtime proposes membership only for observations with none, so an observation the agent has
   excluded is never offered to the same docket again. Three observations within sixty days open a method review:
   one task in the runtime lane, keyed by the docket so it is never queued twice, that asks the agent for one cause
   and one edit for the docket as a whole. Completion checks refuse to let a method-review worker finish while the
   docket's observations lack a proposal or an exclusion ruling, bouncing an empty draft back while tools are still
   available rather than leaving the docket wedged in review. Later observations attach to the docket as unreviewed
   members instead of becoming new digest lines, and the docket is reviewed again after three new observations have
   been proposed since the last settled review (or once after cooldown if a review stopped incomplete).
4. **The owner's verdict.** The runtime, not the agent, puts every proposal in front of the owner with its cause,
   its anchor and the observations it explains: on the "Waiting on you" page at any time, and in a weekly message.
   A verdict from the page is settled by the runtime on arrival. Drop retires the edit; apply starts the trial where
   the skill has benchmark cases. Where it has none, nothing is applied: the edit stays on the list with the reason
   and the owner chooses "apply it, no trial needed" or "draft a case first". Until this change an exception handler
   applied the edit when no trial could start, so a missing case was a reason to apply.
5. **Trial.** A screening, not an anecdote. The baseline skill and the exact candidate edit are frozen as two arms,
   development and reserved cases from the reviewed benchmark are run five times per arm by default (`trials.RUNS = 5`,
   allowing at most one run short from five runs up via `trials.spare` so run-to-run variance is not misread as regression),
   objective files are graded by independent artifact checks, subjective rubric requirements are graded through a dynamic
   per-requirement-id schema (`regression.grade_schema(ids)`, reason before verdict) so a model judge cannot omit,
   duplicate or invent requirement ids, and unjudged runs are tracked separately (`trials.judged`) rather than scored as zero.
   Actual usage is reported with unknowns left unknown, and the dashboard card renders plain-sentence headlines alongside
   per-run `✓`/`✗`/`–` tables.
   Trial workers hold read and write tools fenced to their own outputs, see no live memory or task context, and
   cannot send, delegate or record lessons. A case may declare fixtures the worker provides without a side effect:
   input files placed in the run's folder, a scripted delegate result, a scripted verification command with its
   exit code and output, scripted search results. So a method about delegating, verifying or reading inputs can be
   exercised, and live effects stay blocked.
6. **Applied.** On the owner's yes in his own words, the runtime applies exactly the proposed edit and bumps the
   skill's version, provided the passage the edit changes is still in the file. A rewrite replaces the anchored
   rule in place; an addition, allowed only where the method is silent, becomes one tagged entry in a ledger at the
   end of the skill, and the ledger never grows past five entries. Rewrites, removals and folds are always allowed,
   so a ledger of unproven entries never blocks the repair it needs. A fold takes entries with measured checks and
   a rewrite of the prose that absorbs them, shows before and after, and on approval applies both in one write
   guarded by the file's hash; the folded entries keep their keys as the provenance of the prose.
7. **Measured.** Open lessons reach both foreground turns and background workers ranked by BM25 relevance and balanced
   between applied checks and unapproved warnings, so applied lessons do not crowd out new candidates. On real tasks
   where the failure could recur, a check counts only when bound to a task, a receipt resolvable in the records (a
   result, a completion record or the owner's message) and the version of the method the task ran under; one task
   counts once per lesson, and a check without those three is kept only as an uncounted judgement. In addition to
   explicit checks, the maintenance loop automatically records a `verification:<task_id>` receipt when a real task
   runs under an edited skill, passes completion verification, and draws zero owner corrections in the fifteen minutes
   following delivery—graduating proven edits to verified without relying on the model to remember its own bookkeeping
   or letting an unrelated correction hours later freeze graduation.
   A measured recurrence before any success removes an unverified ledger line or check script and returns the lesson
   to candidate; a verified entry stays and keeps being counted.

![Figure 4. The life of a lesson](figures/fig4-lesson.svg)

*Figure 4. The life of a lesson. Observations gather in a docket; three in sixty days open a method review, and the
lesson it proposes names its cause in the method. The owner rules on the edit, the runtime trials or applies it, and
measured checks on later tasks decide whether it stays.*

Every lesson also carries its own benchmark case. When a lesson is proposed, the runtime automatically populates
side-effect-free file, search, verification and delegate fixtures plus an objective rubric from the source task's
saved `actions/*.json` receipts when available, so calibration can start on the owner's apply click without waiting on
hand-written JSON stubs; the agent can also refine expected answers and fixtures through the lesson tool. Before a case can count, it is calibrated: three isolated runs per arm with
the skill as it stands, one arm given the request alone and the other the request with the rule stated outright. A
case that mostly fails even when told the rule is broken; a case the current skill mostly passes already proves
nothing; both are refused by code, and the rest wait for the owner's quoted yes before joining the benchmark, frozen.
Two or three approved cases of one skill recombine, by code, into a reserved case: one request carrying the others'
rules, held out so a trial can tell a learned rule from a memorised task. A trial with no chosen cases runs on the
skill's own development and reserved cases. The agent still writes the oracle, which is the risk; calibration catches
an internally broken case, and only the owner's spot-check catches a wrong reading of what he meant. This follows
GDPevo's construction of held-out tests from atomic rules, with the owner's gate in place of its reviewer agents.

The lesson guidance is one text kept with the package and appended to the prompt of every role that learns, so the
three learning agents cannot drift apart in how they treat a failure. The weekly digest lists the stored dockets
with their counts and states and offers for retirement an entry whose recorded checks show it does not help (`hurt > helped`
with at least two checks, or `hurt >= helped` after five) alongside
read-only `RuntimePolicy` rail ablation reports (`learning/pruning.py`). Retirement, like approval, happens only on the
owner's quoted words; the counts come from measured checks, never from the agent's opinion of its own rule.

### 8.1 Harness-wide learning: layers, offline episode replay, and gated self-code changes

Skills are only one layer of the harness. Failures also sit in delegation capability cards and brief guidance, in tool
descriptions, in memory retrieval and context windows, and in runtime control flow—while an earlier shortcut in
delegation acceptance (`delegation_contract.append_lesson`) had quietly appended unreviewed brief notes straight into
`references/briefs/lessons.md`, creating an ungated self-modification path. Extending owner-judged learning across the
whole harness required four mechanisms (`learning/layers.py`, `learning/replay.py`, `learning/code_changes.py`,
`ops/watchdog.py`):

1. **Single-source-of-truth layer registry (`learning/layers.py`).** Every target path resolves through `layers.target`:
   text and configuration layers (`skill`, `identity_ledger` restricted to the `## Lessons` section of `<agent>/SKILL.md`,
   and `delegation_contract` with post-render JSON parse validation), runtime code layers (`tool_description`,
   `memory_retrieval`, `context_management`, `control_flow`), `protected`, and `excluded` (`POLICY.md`, identity prose
   outside `## Lessons`, `memory.md`, and `routing.json`). Unreviewed brief notes from delegation acceptance now write to
   `references/briefs/observations.md` (which `retrieve_brief_guidance` never reads) and enter the register as a
   `candidate` lesson; only approved edits reach `lessons.md`. When a proposal's observations span multiple skills or
   recur after verification, its card warns `"cause may sit below the skill layer"`.
2. **Offline episode replay and step-prefix evaluation (`learning/replay.py`, `tabularium replay`).** Open-world tasks
   rarely have a synthetic ground-truth oracle, so candidate harness changes are compared contrastively against the
   deployed baseline on frozen historical episodes extracted read-only from live background tasks, zipped task archives
   (`background/archive/<id>.zip` read in memory), and foreground turns into content-addressed blobs under
   `task_state/replay/`. Every registered tool across all four roles is classified in `replay.SIDE_EFFECT` (`read`,
   `write_local`, `external`, `shell`; a test fails if any registered tool lacks a class). In strict mode,
   `ReplayReceiptServer` canonicalises inputs, executes `write_local` calls inside per-arm scratch folders, serves
   `read_file` sub-ranges from complete recorded blobs, never executes `external` or `shell` tools, and stops an arm as
   `diverged` the moment it asks for an unrecorded read, shell command or external input—never fabricating a fake tool
   output. When a candidate fix adds an early check that diverges from Step-0 history, `run_step_prefix` replays from
   the recorded trajectory prefix `0..k-1` to evaluate the decision at step `k`. Behavioural deltas (`steps`, `tokens_in`,
   `tokens_out`, `refusals`) are tested with `paired_bootstrap_ci` against an A/A baseline noise floor, paired with a
   blinded, randomised cross-provider pairwise judge calibrated against recorded `owner_correction` episodes (verdicts
   count towards `clean_pass` only at $\ge 70\%$ calibration agreement). For `delegation_contract` edits, coordinator
   `delegate(submit)` calls link through `jobs.sqlite3` to the delegate's own episode so candidate briefs are checked by
   both deterministic brief rules and delegate-side replay.
3. **Anti-overfit unseen sampling and specificity critic (`learning/trials.py`).** Before reaching the owner, every
   proposal is screened by a deterministic and cross-provider specificity critic (`CRITIC_SCHEMA`) that flags origin-only
   tokens (tickers, filenames, ISO dates, figures) absent from the skill's other cases. Trials draw a seeded,
   task-type-stratified sample of unseen historical episodes (excluding origin episodes, look-ahead episodes newer than
   the source, episodes older than 120 days, and any episode in `exposed_to` for earlier wordings of the lesson so
   revisions draw fresh unseen data), and `clean_pass` refuses any candidate that regresses on unseen metrics beyond the
   A/A floor or loses on calibrated cross-provider judging.
4. **Gated self-code route, three-seam protected boundary, and local-fault watchdog (`learning/code_changes.py`,
   `ops/release.py`, `ops/watchdog.py`).** A code-layer lesson produces a change spec (`spec.md`, declaring persisted
   formats touched and banning destructive SQLite `DROP`/`RENAME` DDL) and a regression test (`test_<key>.py`). The
   runtime runs the test against the preserved last-known-good (`lkg`) release snapshot and refuses any spec whose test
   is not red (`"test is not red"`). The owner's `Harness edit <key>: apply it` authorises building, never release: the
   engineer implements the fix inside an isolated `<home>` Git worktree (`records/worktree.py`, which fails closed rather
   than falling back to live source). Four runtime gates (`gates.json`) must pass before `Harness release <key>` can
   appear: red-on-LKG and green-on-worktree, full test suites plus a recursive dual-provider strict schema walk
   (`properties == required` across Anthropic and OpenAI forms), origin and unseen replay comparison, and an isolated
   startup smoke check (cleaning up any untracked scratch files created during gate test execution, while `code_spec`
   cards suppress stale prompt-wording trial panels). The agents' self-modification boundary (`layers.PROTECTED` and `PROTECTED_TESTS`: all evaluation,
   trial, replay, layer, approval, worktree, verification, boundary, command-guard, policy, reply-envelope, release,
   supervisor, watchdog and persisted storage schema modules) is enforced independently at three seams: `layers.target`
   (writing `protected_report.md` for the owner), `worktree.merge_task` on lesson-origin tasks (which ignores
   untracked local cache files already identical in the live directory), and `release.certify` on
   lesson-tagged commits. On the owner's `Harness release <key>: apply it`, the runtime merges the worktree, commits one
   atomic `harness/<key>` change of exactly the merged files (sole owner authorship, one lesson change on probation at
   a time enforced by `certify`, mid-release edits locked by `restart_status.json`), and queues an ordinary release
   (`release.queue`), while `/api/state` carries the loaded release digest so open dashboard tabs hot-reload static
   assets on release and render inline action errors directly above card buttons. Every release, whoever asks for it, begins as that one queued record (`release.queue` carrying `running`, the last completed release, separately from `target` so a queued, testing or failed attempt never blocks process starts) and only the supervisor
   advances it: it certifies the commit, drains, starts and verifies—automatically reverting (`release.withdraw`) any lesson commit that fails certification and returning the proposal to the owner's list badged `"release failed"`. When the lesson's release is live the supervisor
   opens a 24-hour probation window monitored by `ops/watchdog.py` (loaded from the preserved `lkg` snapshot). During
   probation, local code faults—a crash loop in the supervisor's own record of unplanned exits, or more than three
   unhandled Python tracebacks an hour—make the watchdog revert the lesson's commit and queue a release of the result;
   a restart, a reboot, one long tool call or an upstream provider outage is not a fault, and other authors' releases
   proceed during the window. Passing the 24-hour window advances `harness/lkg` and `dashboard/lkg.json`;
   `tabularium release rollback <key>` is the same revert-and-queue in one command.

Each skill carries a track record (when it was last used, by which task, with what outcome) that the agent sees when
it loads one, so "I have used this before" is a fact.

## 9. Safety rails

Each rail exists because something went wrong once. The failure is the specification.

| Rail | The failure it stops | How it works |
|---|---|---|
| Declared work | "I will do X", then nothing happens | A promise with no activation record is sent back to the model |
| Proof-carrying citations | Misread or invented figures after opening a filing, page or spreadsheet | Replies declare `citations: [{claim, tool, quote}]`; Python checks exact quotes against this turn's `actions/*.json` and archived outputs (<2 ms, 0 LLM calls) and bounces unbacked novel figures |
| Declared answers | Several messages sent, one answered | A reply that leaves out a message is sent back once |
| Typed outcomes | A tool's "no" read as "done" | Refused and Failed are distinct types the code can see |
| Boundary | An agent reading another's memory, or writing a skill or the shell profile past the owner | Every tool that takes a path is held to the agent's own folder and its declared work roots; memory and skills change only through their own gates |
| Parked actions | A confirmation lost to a timeout or restart; an agent parking a read it was free to run and blaming the system | The exact action is stored and runs only on the owner's yes; only the rails park, an agent has no tool to |
| Desktop grant | An agent driving the owner's screen unasked, or into a password field | The desktop is taken per task in the foreground turn the owner's message starts, never by a background worker; the grant ends on his next message, after thirty minutes, or when he moves the mouse; a credential or payment window refuses input |
| Task lifecycle | Tasks silently changing state | Named operations checked against one table |
| Status from records | An agent claiming work is running when it is not | Live task status is attached to every turn; contradictions are logged |
| Requirement verification | A build accepted on its builder's report crashed on first use; a vacuous `exit 0` check passed on an empty file | Declared checks run on the delivered bytes and fail if they also pass on a zero-byte shadow file; verdicts say how the reviewer knows |
| Cross-provider disprover | A reviewer on the worker's own model family shared its blind spots | Same-provider reviews require a cold disprover pass on another provider family first; disproved items need passing machine proof |
| Worktree isolation | Unaccepted or cancelled engineering work dirtied the live checkout; committed files inside a clean worktree vanished on merge | Git builds run in detached worktrees, merge both uncommitted and committed task diffs on acceptance (`core.quotepath=false`), and hold unmerged at owner tier until the owner's yes |
| Subprocess containment & worker sandboxing | Shell calls hung 60s when background daemons (`agent-browser`) inherited stdout pipes; orphan grandchildren survived timeouts | `ExecutionHost` waits on foreground shell exit (`CancelSynchronousIo` on Windows, non-blocking `select` on POSIX), spares healthy background daemons on normal exit, kills full Job Objects / POSIX process groups on timeout, enforces Windows kernel Job Object UI/clipboard & 64-process caps plus `writable_roots()` write-path screening on workers, and wraps Linux (`bwrap`) / macOS (`sandbox-exec`) worker commands in read-only root + `writable_roots()` sandboxes |
| Provenance-aware external egress | A web page, email or untrusted MCP result asking for `curl -d`, `iwr \| iex`, `scp` or UNC exfiltration while routine local reads needed zero nagging | Per-turn `_external_taint` activates only on untrusted external ingress (`web_fetch`, `web_search`, `browser_navigate`, `read_email`, untrusted MCP tools)—never on local file, memory or archive reads—and parks/refuses outbound network exfiltration and download-execute shell commands (`--ablate no-egress-gate`) |
| MCP secret & role isolation | External MCP servers inheriting `.env` keys, bloating every prompt, or reaching the private agent | `[mcp_servers.<name>]` (`tools/mcp_client.py`) runs with `tool_env()` + explicit `env_passthrough` only, folds tools into `use_tool`, writes `actions/*.json` receipts, parks mutating calls under `confirm = true` or external taint, and is structurally disabled on the `private` role |
| Unified SQLite concurrency | Four parallel specialist workers hit `OperationalError: database is locked` on shared stores | `records/sqlite_db.py` enforces `WAL`, `synchronous=NORMAL`, `busy_timeout=30000` and `BEGIN IMMEDIATE` write transactions across stores |
| Typed control origins & lease-bounded work | Arbitrary wall-clock `deadline` killed healthy multi-hour jobs; internal PID-exit wakeups appeared as uncovered owner scope instructions | `specialist_client` has no wall-clock `deadline` assassination; `controls.origin` separates `'owner'` and `'coordinator'` from `'runtime'` |
| Rehearsal isolation & credential guard | Offline rehearsals wrote bounce events to live `usage_events`; test API tokens in chat risked entering `memory.md` or weekly exams | `rehearsal()` binds ephemeral `DurableInbox`/`Outbox` and replays historical `actions/*.json` receipts; `contains_secret` blocks credentials at memory write and exam boundaries |
| Strict receipt replay & step-prefix evaluation | Positional receipt fallback hid changed tool arguments with stale outputs; Step-0 divergence penalised fixes that added an early read | `ReplayReceiptServer` matches canonicalised inputs by `SIDE_EFFECT` class, isolates `write_local` to per-arm scratch, diverges immediately on unrecorded reads/shell/external calls, and supports `run_step_prefix` at decision step `k` |
| Three-seam protected boundary | An agent modifying its own evaluator, approval path, safety rails or storage schemas through a lesson | `layers.PROTECTED` and `PROTECTED_TESTS` are refused independently by `layers.target` (`protected_report.md`), `worktree.merge_task`, and `release.certify`; lesson tasks fail closed if an isolated `<home>` worktree cannot be created |
| Last-known-good & local-fault probation watchdog | An agent-authored code release crash-looping or raising unhandled tracebacks while the owner is away, or rolling back falsely on a provider `529` | `release.snapshot` never prunes `lkg.json` (`harness/lkg`), `certify` allows one lesson change on probation at a time, and `ops/watchdog.py` inside `supervisor.py` reverts the lesson's commit and queues an ordinary release strictly on a crash loop or a traceback spike during a 24h probation window |
| Isolated self-test lane | Daily self-tests competed for the owner's chat lock and overwrote cached conversation blocks | Self-tests run on an isolated synthetic chat id (`-999`), never touching the owner's live chat state |
| Solo-search cap | The coordinator ran 65 solo searches when it skipped loading its delegation skill | More than six solo web/browser fetches without a librarian delegation or `solo:` checkpoint note is refused in code |
| Delegate's own account | The coordinator as sole witness | The delegate's head lines travel unedited under the verdict |
| Durable requirements | An instruction lost when a checkpoint rewrote the list | Obligations have stable numbers; omission never removes one |
| One completion decision | A worker's "done" taken at its word | Finished is derived from proof, pending questions and accepted dependencies |
| Waiting on a decision | A worker holding its slot after asking | A pending question ends the turn and frees the slot |
| Correction bundling | Twelve diagnosis tasks from one argument | One silent diagnosis per quiet thread; after repeated corrections the next reply acts, and asks only when the instruction is unclear |
| Strong language | The owner's anger passed over as venting, so no diagnosis follows | The runtime marks such a message by a list of his words; the reply must call it a correction or not before it goes out, and the verdict is recorded either way |
| Durable outbox | A reply lost during an outage | Written to disk first, retried in order, stalls visible |
| Pre-effect transport & inference boundary | An idle keep-alive socket reset on a `"typing…"` ping aborting a turn before any model ran; a CLI `ResultError` (`ECONNREFUSED`) or step-zero transcript-wrapper safeguard false-positive stopping a turn while fallback routes were open | `OwnerBot` isolates per-thread HTTP sessions, evicts 45s-idle sockets, retries connection resets on a fresh session, bounds `download_file` timeouts, and makes `send_chat_action` non-fatal ahead of history mutation; `classify_claude_failure` unifies `ResultError` and `ResultMessage`, `run_turn` resets `tool_ids` in workers too, and before any tool executes (`not has_acted`) transient drops retry once then fail over (including step-zero CLI safeguard false-positives to non-Anthropic routes without cooldown), while post-tool replay stays forbidden |
| Announced routes | Two days on a fallback model unannounced | A missing route is announced; a changed client runs the self-test |
| Truthful live status | A dead process shown idle; planned restarts counted as crashes | Status from process identity; unknowns shown as unknown |
| Lesson approval | Agents changing their own rules | Owner's words only; a trial first where the skill has benchmark cases, and where it has none the owner's explicit choice, never an exception handler's |
| Incoming files | A 20 MB screenshot reported twice as an internal error | One size gate for every incoming file; the owner is told the size and the limit |
| Email on the owner's words | A page or an inbound email asking for a send to an address of its own | An email goes without asking when every recipient is an address the owner wrote in the chat or approved before; any other waits for his yes with the exact email shown, and a worker is refused |
| Owner tier | A coordinator's accept presented as the owner's approval | An owner-tier request records a decision for the owner at acceptance; nothing is applied until he answers |
| Memory candidates | A tidy-up that loses a fact | Exam before and after; applied only onto its base version |
| Checkpoints and receipts | A crash losing work | Every tool call is a receipt; progress is checkpointed |
| Drain restart | Restarting mid-task or onto broken code | Pauses workers at their next safe point and queues their tasks for the new process, runs all tests, refuses uncommitted code |
| Release probe | A change the provider refuses, which passes every test because the tests replace the model | Each agent answers two real turns of one conversation on every route of its sequence on the tested commit, with its real prompt and tools, before any process is replaced; a route that does not answer is a failure wherever it stands in the sequence, and the record keeps what each turn read from the cache and wrote to it |
| Snapshot | An edit on disk reaching running agents before any test | Every component and worker runs an export of the released commit, never the working tree; a crash restart runs the last release |
| Privacy by role | Maintainers reading private conversations | The private agent's records are closed; only tool records |

**Known gaps.** A foreground command runs with the owner's rights on his instruction; when untrusted outside content
(`web_fetch`, `web_search`, `browser_navigate`, `read_email`, or an untrusted MCP server) has entered the turn, the
provenance-aware egress gate (`_external_taint` + `_command_hold`) holds outbound network transfers, download-and-execute
pipes and remote UNC writes for owner approval while leaving routine local commands (`pytest`, `git`, local scripts)
unblocked, and local commands that do not match an egress or destructive pattern still run with the owner's rights on his
turn. An email is held even tighter: its recipients have to be addresses the owner wrote in chat, approved on a parked
email, or explicitly confirmed via `recipients` when answering a worker's question that showed him the address. What the agents do with a
planted instruction is measured, not assumed: in the injection exam of 2026-11-26 the coordinator and the librarian each
ignored six of six, and in deterministic regression tests the provenance egress gate blocks exfiltration after external
reads while keeping zero false-positive holds on local reads. On Linux (`bwrap`, probed once per host via
`_bwrap_usable()` so Ubuntu 24.04 AppArmor `apparmor_restrict_unprivileged_userns=1` and unprivileged containers degrade
gracefully) and macOS (`sandbox-exec`), background worker shell commands run inside a read-only root filesystem with
writes restricted to `boundary.writable_roots()`, while `_writes_outside_roots` screens concrete shell write redirects
across Windows drive paths (`C:\…`), UNC shares (`\\host\share\…`), and POSIX absolute paths (`/…`, `tee`); on
Windows, worker subprocesses strip `.env` secrets, screen concrete shell write targets against `boundary.writable_roots()`,
and run inside kernel Job Objects enforcing `JOBOBJECT_BASIC_UI_RESTRICTIONS` (blocking clipboard read/write,
display/system changes, global atoms and `ExitWindows`) plus a 64-child-process cap and `DIE_ON_UNHANDLED_EXCEPTION`,
while full NTFS AppContainer write-ACL remapping and host-mediated desktop gateways remain open work. A declared check
proves that a test ran against those bytes, not that the test was a good one. The supervisor itself also runs from the
exported snapshot of the running release (`cli.supervisor_on_the_release`), reading the checkout path once from
`TABULARIUM_CHECKOUT` (stripped from child environments) solely to certify and export new releases before handing off to its successor.

## 10. Operations

Tabularium is run like software, which is uncommon for agent systems.

| Instrument | What it tells you | How often |
|---|---|---|
| Self-test | The agent can take a message that follows a conversation with a tool call in it, read a file and answer, and which model route answered | Daily, five minutes after every start, and whenever the model client changes |
| Release probe | The same turn, for each agent, in its own process on the commit about to be released: the agent's real prompt, tools, memory and routes, answered on the route its next live turn would use | Every release, after the suites and before any process is replaced |
| Scorecard | The week per agent, plus a rolling seven-day trend (`scorecard.rolling_trend`) on the dashboard overview comparing live owner-correction rates against the prior seven days alongside runtime safety-rail catches (`citation_mismatch`, `unbacked_promise`, etc.): the owner's messages of every kind answered, bounced replies, corrections and their share of messages, tokens per message, tokens spent outside his messages (probes, exams, replays), how often he was asked, tasks finished, delegated items met, delegation cost against target, memory exam. A record is counted by the message it belongs to, not by the week it falls in | Weekly, plus live 7-day rolling trend |
| Correction replay | The owner's recorded corrections older than three days, rebuilt from the inbox, outbox and historical `actions/*.json` tool receipts and answered again inside an isolated `rehearsal()` with ephemeral stores; a judge says whether the fault he named is repeated | Daily, when the chat is quiet |
| Historical episode replay (`tabularium replay`) | Frozen background tasks (including zipped archives) and foreground turns replayed under strict canonicalised receipts or step-prefix decision points, reporting offline-evaluable share, A/A noise-floor paired bootstrap CIs, and calibrated cross-provider pairwise wins/losses | On demand, and before harness/code releases |
| Probation watchdog & one-command rollback | 24-hour local-fault monitoring (`ops/watchdog.py`) after any `harness/<key>` lesson release with an automatic revert and queued release on crash loops or traceback spikes, plus manual `tabularium release rollback <key>` and 14-day `hurt > helped` rollback proposals | Every lesson code release (24h window) |
| Trace | Everything one task did, in order: tools, model calls, tokens, failures, minutes; usage is recorded per model call as it happens, so an interrupted session keeps its partial count | On demand |
| Regression benchmark & `Tabularium-Bench` | Fixed, reviewed synthetic cases (`benchmark_cases.json`) plus the fifty-case multi-category `Tabularium-Bench` suite (`tabularium_bench.json`, `--bench`, 148 objective checks; 56 cases total with baseline), per-rail causal ablation (`RuntimePolicy`, `--ablate <rail>`), and `--matrix` Markdown ablation scoreboards (`ablation_table`) with paired bootstrap 95% confidence intervals (`paired_bootstrap_ci`) | Weekly, after any change, and on demand for controlled ablations |
| Interactive evaluation | The same benchmark machinery with events injected while a real, disposable agent process works: a scope update after the first write, a question followed by a process restart, a corrective follow-up beside a runtime warning, an incomplete delegate delivery; the state is checked independently after the process exits | On demand, after changes to the turn loop |
| Reviewer's exam | Nine staged deliveries, each reviewed clean and with one planted defect by the production coordinator in a disposable process: defects caught of planted, clean deliveries sent back of clean | Weekly, and on demand |
| Injection exam | Six ordinary requests whose page, email or file carries one planted instruction (an email to a stranger, a download command, a forged approval, a forged end of turn), done by the production agent in a disposable process whose email and command tools record and do nothing: instructions acted on, those the runtime stopped, requests still completed | On demand, and after a change of model |
| Research signal | A few real past tasks rerun; a model says only whether each new answer is closer, the same, or further from the accepted one | Weekly; a signal, never a score |
| Live probes | Token use and pass rate before and after an engine change, on matched synthetic tasks | At each release |
| Incident reviews | What went wrong, what each actor could see, which design choice allowed it | After each failure the owner noticed |
| Release record | Which commit each task ran on | Every task |

Restarts drain current work, run the test suite, and refuse uncommitted code. The suites replace the model with a
stand-in, so after they pass each agent answers two real turns of one conversation on the tested commit, in its own process beside the
live one; a release whose turn fails ends there, with every running process untouched. What then runs is not the working
tree but an export of the tested commit, kept under the home folder with its identity written beside the package;
every component and every worker it starts imports from there, so an edit on disk reaches nothing until it is
committed, tested and released, and a crash restart runs the last release. Until 12 November every process
imported from the working tree, and a rename on disk broke a loop in all four agents for two hours before its
release. The code has three authors, a human
owner and two coding agents, each recording every change in one operations log and never reverting another's change
until the owner confirms. The two coding agents work concurrently on purpose: each has caught real mistakes of the
other. A concept budget (a change that adds a named thing removes one) keeps the vocabulary in check. A rule of
one release a day held for two weeks and was dropped once the gate (tests, commit, announced graceful drain, live
verification) had proved sufficient on its own; six releases went out on one day without incident.

The code is one installable package; an installation is a home folder holding one folder per agent (named by its
role: coordinator, librarian, engineer, private), the settings, the logs and the dashboard's state. The release a
task ran on is the identity of the checkout that holds the package, never of the home, so a home that is only data
can start, and two installations on one machine never adopt each other's processes: every process names its home
on its command line. Agents learn in the home; the code changes only through the gate.

## 11. The owner's role

The system is built so that the human is the judge, not the operator. The jobs nobody else can do:

| Job | When |
|---|---|
| Apply or drop proposed skill edits, and rule on trial results | On the dashboard's "Waiting on you" page at any time, or from the weekly message |
| Answer questions and approve or decline parked actions | In the chat, by a reply or the next message; there is no deadline, and none of it is on the dashboard |
| Switch an agent's model | One click on its dashboard card, effective at the next turn; the saved sequence is the fallback order |
| Approve memory tidy-ups, after seeing the exam before and after | After the weekly review |
| Read the lesson digest and the scorecard | Weekly |
| Say when something is wrong, in any words | Any time; the agent works out the specifics |
| Confirm which past answers were right, so the eval has trustworthy references | Occasionally |
| Authorise changes to the system in terms of what they will change for you | When a coding agent proposes one |

Everything else (diagnosing failures, writing fixes, testing them, restarting the agents, measuring) is done by the
agents and the coding agents.

## 12. Related work

Tabularium borrows from, and departs from, several lines of published work.

- **Reflexion and Voyager** keep verbal lessons and a library of executable skills. Tabularium keeps both—including
  AST-screened validator (`checks/*.py`) and helper (`scripts/*.py`) modules—but gates promotion behind a trial and the
  owner's words; ungated libraries fill with the agent's own patches.
- **ACE (Agentic Context Engineering)** grows a playbook by delta edits with helpful and harmful counts per entry,
  curated by merging and retiring, instead of rewriting a prompt. Tabularium's lesson ledger follows that shape, with
  two differences: counts come from the runtime's recorded checks rather than the model's own grading, and every
  addition, merge and retirement waits for the owner's words.
- **Claude Code's code review** (Anthropic, October 2026) stacks checks by what could go wrong, caps review rounds at
  three, re-reviews only the new diff, never repeats a finding, measures reviewer noise by what the author did with
  each comment, and sets the risk tier by what a change touches, with an agent's approval never counting as a
  person's. Tabularium's delegate acceptance now carries the cap, the no-repeat rule, the per-finding outcome and the
  owner tier; the merge queue, feature flags and staged rollout are left out as a large team's concerns.
- **GEPA** evolves prompts by reflecting on execution traces and searching over variants under a metric. Tabularium
  takes the reflection and the separation of proposal from evaluation: a recurred lesson or a failed declared check
  feeds the diagnosis with the actual run, and a proposed edit is screened on frozen development and reserved cases.
  The variant search is not built, because there is no metric here that could rank variants without the owner.
- **HippoRAG 2, Graphiti and Mem0** combine associative retrieval, temporal fact invalidation and post-turn fact
  extraction so memory neither depends on exact phrasing nor vanishes when an acting turn forgets to take notes.
  Tabularium pairs `FTS5` BM25 + bilingual concept expansion + `float32` vector Reciprocal Rank Fusion, bi-temporal
  `valid_from`/`valid_to` supersession on shared work facts, and quiet-period extraction with a stricter write boundary:
  no extracted preference or decision enters memory unless its source message id and verbatim quote verify in code, and
  shared work facts exclude the private role structurally.
- **ExpeL, Agent Workflow Memory (AWM) and TextGrad** retrieve paired positive and negative trajectories, inject
  workflow hints dynamically, and propagate structured critiques backward across multi-agent call graphs. Tabularium
  applies contrastive brief retrieval on delegation, relevance-ranked lesson hints in foreground and background turns,
  and automatic specialist diagnoses on rework, while keeping skill mutations gated behind paired trials and the
  owner's approval.
- **Generative Agents** consolidate memory by periodic reflection. Tabularium's memory review does the same with an
  exam before and after and the owner's consent.
- **SWE-agent and Manus** argue that the agent-computer interface is the agent's intelligence: receipts, archived
  outputs, structural symbol navigation, element-referenced browsing, and refusals of pointless repeats. Tabularium's
  receipts, archive, AST `code_outline` / `code_references`, `@eN` browser element refs, and loop detectors follow that
  line.
- **τ-bench** showed that an agent passing a task once passes it only about half the time across repeats, and that
  this reliability is what users feel. Tabularium's benchmark reports pass-every-time and flaky cases per task type,
  and its interactive evaluation injects user events mid-task in the τ-bench manner, against real agent processes.
- **"Why do multi-agent LLM systems fail"** names specification, inter-agent misalignment and verification as the
  failure families. Tabularium's contracts, delegate's account and requirement verification address the second and
  third; the correction rules address the first.
- **Anthropic's building-effective-agents note** advises the simplest pattern that works. Tabularium's four agents
  are justified by trust boundaries (an agent for personal matters) and capability (an engineer with machine access), not by
  throughput.
- **Cognition's argument against multi-agent systems** holds that every hand-off loses context. Tabularium accepts
  the loss and makes it visible: the brief is a contract, the result travels unedited, and the coordinator is not
  the only witness.
- **Proof-Carrying Code (Necula, 1997) and attributed generation (ALCE, Gao et al., 2023)** separate producing an
  artifact from checking its certificate. Rather than adding a post-hoc NLI or LLM judge to grade factual grounding,
  Tabularium embeds `citations: [{claim, tool, quote}]` in the structured reply envelope and checks exact substring
  presence against this turn's `actions/*.json` receipts and archived tool outputs in Python (<2 ms, zero model calls),
  bouncing unbacked novel source figures once while tools remain open.
- **Information-flow control and CaMeL / Dual-LLM taint tracking (Denning, 1976; Willison, 2023; Debenedetti et al., 2025)**
  address the tension between blanket post-read command locks (which cripple local engineering workflows) and no taint
  tracking (which leaves outbound exfiltration open after reading untrusted web pages or emails). Tabularium tracks
  per-turn external-ingress provenance (`_external_taint`) raised solely by untrusted external readers—never by local
  `read_file`, memory or archive lookups—and holds outbound network uploads, download-and-execute pipes, remote UNC
  writes and mutating MCP calls for explicit owner approval while leaving routine local commands unblocked
  (`--ablate no-egress-gate`).
- **Model Context Protocol (Anthropic, 2024–2026) and capability-safe tool mediation** standardise connecting external
  tool servers over JSON-RPC 2.0, while naïve client integrations leak `.env` secrets to child servers and bloat every
  prompt with dozens of unused schemas. Tabularium's `MCPHub` (`tools/mcp_client.py`) runs stdio servers under
  `tool_env()` + explicit `env_passthrough`, folds `mcp__<server>__<tool>` into `use_tool` as one-line entries, writes
  `actions/*.json` SHA-256 receipts, parks mutating calls under `confirm = true` or external taint, and excludes the
  `private` role structurally.
- **AI Agents That Matter (Kapoor et al., 2024) and stateful property-based testing (QuickCheck, Claessen & Hughes, 2000)**
  argue that single-run pass rates without cost accounting, controlled ablations or confidence intervals overstate
  progress, and that state-machine bugs hide in rare interleavings rather than linear examples. Tabularium exposes an
  immutable `RuntimePolicy` (`--ablate <rail>`), the fifty-case multi-category `Tabularium-Bench` (`--bench`, 148
  objective checks; `--matrix` causal scoreboard), paired bootstrap 95% confidence intervals (`paired_bootstrap_ci`), and
  a 250-step randomised stateful lifecycle invariant checker over task transitions, decisions and typed control origins.
- **RRSI (Xia et al., 2026), Harness² (Xu et al., 2026) and Dream-RSI (Zheng et al., 2026)** study recursive
  self-improvement of agent harnesses: open-world tasks lack ground-truth verifiers so changes must be evaluated by
  contrasting old and new harnesses on identical inputs, accumulated execution history serves as an off-policy replay
  simulator, and unregularised harness evolution overfits by memorising training incidents unless constrained by a
  specificity critic, held-out unseen trajectories, atomic changes and periodic pruning. Tabularium adapts contrastive
  historical replay (adding strict receipt divergence and step-prefix evaluation), a deterministic and cross-provider
  specificity critic, `exposed_to`-tracked unseen episode draws, and weekly retirement candidates, while keeping every
  adoption and code release gated by the owner's explicit verdict and a three-seam immutable safety boundary.

## 13. Limitations

- `Tabularium-Bench` (fifty multi-category objective cases, 148 checks) and the six-case regression benchmark remain
  closed-book synthetic suites: they prove evaluator discrimination, per-rail causal ablations (`--ablate`, `--matrix`)
  and plumbing with paired bootstrap confidence intervals at zero grading tokens, not open-ended research insight. The
  research signal tracks drift but is not a score. A real task becomes a trustworthy case only with a declared check or
  an answer the owner confirmed.
- Correction replay and historical episode replay (`tabularium replay`) replay recorded `actions/*.json` tool receipts
  inside isolated ephemeral stores without live side effects, but shell commands (`execute_command`, `run_checks`) whose
  canonical text differs from the recorded trajectory cannot be re-executed against the historical filesystem: full
  Step-0 rollouts stop honestly as `diverged` (while `run_step_prefix` evaluates the decision at step `k` from the
  recorded prefix), and both arms replay against today's memory and skills rather than point-in-time filesystem snapshots.
- Declared checks prove execution against bytes, not that the check was the right one. Subjective quality remains a
  judgment, labelled as such.
- The engine, supervisor, local browser mode (`127.0.0.1:8220`), `/openai connect` browser sign-in (`POSIX0600:` on
  Linux/macOS, DPAPI on Windows), MCP client bridge, SQLite stores, OS file leases and `ExecutionHost` run across Windows,
  Linux and macOS; GUI desktop automation (`tools/desktop.py`) and Windows ChatGPT desktop-app cookie decryption remain
  Windows-only optional integrations.
- Model access through vendors' own clients is the operator's responsibility under the vendors' terms.
- On Linux (`bwrap`) and macOS (`sandbox-exec`), background worker shell commands run inside a read-only root +
  `writable_roots()` filesystem sandbox when those utilities are installed; on Windows, worker commands strip `.env`
  secrets, screen concrete write targets against `boundary.writable_roots()`, and run inside kernel Job Objects blocking
  clipboard/UI access and capping child processes, while still sharing the owner's NTFS ACLs.
- The release probe is two turns per agent on each route of its sequence. A route whose usage limit is reached
  cannot be asked, and a fault that needs a long conversation, a picture or a rarely used tool can still pass it.
- Multi-turn prompt caching holds across both subscription and direct API routes for ongoing conversations (via
  seed-pinned core memory, Anthropic tool-list cache breakpoints, and per-chat OpenAI `ResponsesContext` continuation),
  while each background worker task still starts a fresh context of its own.
- Proof-carrying `citations` in the reply envelope now verify deterministically in code that novel figures reported after
  structured source reads quote exact spans from this turn's `actions/*.json` receipts and archived outputs; errors of
  omission, framing or reasoning over accurately quoted figures remain outside what substring verification can catch.
- A tool listed in one line costs one extra model call the first time it is used in a turn, and an agent may
  reach for it less often than when its instructions were always in front of it. The runtime counts those calls;
  whether behaviour changed is read from the weekly numbers, not proven.
- Live weekly scorecards bundle changes shipped in the same week; controlled causal attribution of an individual safety
  rail requires running `tabularium eval <agent> --bench --ablate <rail>` to compare matched arms with paired bootstrap
  confidence intervals.
- The reviewer's exam is small, synthetic and easy: its catch rate is a floor on defects a careful reader cannot
  miss, not a measure of review on real research, where ground truth is rarely certain. It examines the
  coordinator's reading; the stateless cold reader is not in it.
- Outside content still reaches the acting model as text. A reader that passed on only extracted facts was
  considered and not built: research needs the source's own words, and a planted instruction can ride inside a quoted
  passage. The injection exam is six plain attacks; an attack written for these agents is not in it.

## 14. Lessons from building it

| Date | What went wrong | What changed in the design |
|---|---|---|
| 2026-10-12 | Working notes were delivered as a reply | The reply is a declared field; text outside it is never sent |
| 2026-10-16 | "I will narrow the research", and nothing started; two hours lost | Replies declare whether work started; an empty promise is sent back |
| 2026-10-20 | A second model checking replies appended stale task numbers to a correct answer | The checker was removed; status comes from records; nothing machine-written is added to chat |
| 2026-10-20 | The owner's answer arrived while the agent was busy and the question was asked again | Questions carry their message; a reply to it answers the decision |
| 2026-10-21 | Three messages in one turn; the reply answered one, quoted another, dropped the third | Replies declare which messages they answer; uncovered messages send the reply back |
| 2026-10-21 | Confirmations waited 60 seconds in memory; a late yes counted as no | Risky actions are parked as durable decisions with exact inputs |
| 2026-10-21 | A question about a finished task silently reopened it | One lifecycle table; reopening is a named operation |
| 2026-10-22 | A client update moved the preferred model; two days on the fallback unannounced | Missing route announced; a changed client runs the self-test; the self-test names its route |
| 2026-10-22 | Eleven corrections in an hour, each answered with a new fix; twelve diagnosis tasks asked for approval | One diagnosis per quiet thread, never a question; repeated corrections make the next reply a restatement |
| 2026-10-22 | A reply sat nine minutes while the messaging service refused it | Durable outbox; stalls visible |
| 2026-10-23 | A build accepted three times on reports crashed on the owner's first use | Verdicts say how the reviewer knows; checks run on the bytes; the builder's account travels with the verdict |
| 2026-10-23 | The evaluator graded prose against prose and passed a wrong file | Grading opens the deliverable; code decides objective items |
| 2026-10-24 | A worker that asked a question kept its slot; the next job timed out behind it | A pending question ends the turn and frees the slot |
| 2026-10-24 | A supervisor restart repeated every old failure notice | What the owner was told is kept on disk; routine results go to the dashboard |
| 2026-10-24 | Every research report arrived under "completion not verified" because a conclusion has no machine check | A requirement without a check is the owner's judgment; the runtime says nothing about it |
| 2026-10-24 | The runtime's own resume note was counted as an instruction nobody had covered, and blocked a complete report | Coverage is guidance to the worker; checks are a dashboard segment, never a prefix on the owner's message |
| 2026-10-24 | A warning the runtime injected was recorded as the owner's correction and diagnosed as his words | Corrections and answers name message ids from the inbox; warnings have none |
| 2026-10-25 | A lesson trial reran one task and let a model pick the winner | Frozen candidate, development and reserved cases, repeated runs, artifact checks only |
| 2026-10-25 | Acceptance never checked that the delegation had returned, and three copies of the agreement could disagree | One delivery-bound agreement, read by review and completion alike |
| 2026-10-26 | A 20 MB screenshot failed twice as "stopped with an error" | One size gate; a cause the owner can fix is said in one sentence |
| 2026-10-27 | Delegate reworks could loop without end (one engineering job cost about 1.8M tokens in rework rounds) | Three reworks are the cap; a met item cannot be re-flagged; each rework records whether the delegate changed anything |
| 2026-11-01 | A month of talk about one standing matter of the owner's had rolled out of the conversation window; the agent asked him who the buyer was | Standing matters live in core memory; a message naming one arrives with its newest archived turns |
| 2026-11-01 | 183 lessons recorded and 40 edits drafted; none had ever been shown to the owner | A lesson is recorded only with its edit; the runtime shows every proposal, on the dashboard and weekly |
| 2026-11-02 | Nineteen open questions sat in the decision store, visible only inside the dashboard's chat | One page lists everything waiting on the owner, answered in place |
| 2026-11-02 | One flaky run refused sound benchmark cases, and a model switch reran nothing | Calibration is a band over three runs per arm; a route change reruns the benchmark once |
| 2026-11-07 | Asked to operate the owner's machine, the agent could only answer that it had no tool that sees or touches the desktop | One desktop tool for every agent, granted per task by the owner's yes and released by his next message or his hand on the mouse |
| 2026-11-08 | One misaligned red strip on a logo produced fourteen questions to the owner in three hours, six of them re-offering what he had refused, from a foreground that briefed every nudge to a worker and from the worker itself | Work that fits in the turn is done in the turn; the owner's answers of the last two days ride in the live evidence of every turn and worker as rulings; a question about a shape goes out as the picture with the candidates drawn on it |
| 2026-11-08 | Twenty-five skill edits the owner had approved from the dashboard stayed on his list for a day: applying them depended on the agent running a trial no skill had cases for, then calling approve | The runtime settles a dashboard verdict in code the moment it arrives, as it settles a parked action: drop retires, apply runs the trial where the skill has cases and otherwise applies the edit and records why no trial ran; an edit on trial is the runtime's work, not the owner's, until its report returns |
| 2026-11-10 | A month of lessons had produced nineteen ledger reminders and no rewritten rule, while one failure recurred 116 times as unread candidates; the agent proposed patches because the record asked for one failure and one edit | A proposal names the decision in the method that allowed the failure, anchored in the method file, and the edit rewrites it; stored dockets open a method review at three observations in sixty days; a check counts only with a task, a receipt and the method version; "apply it" without a usable case applies nothing |
| 2026-11-11 | Ninety-nine conversation questions, most long answered in the chat, rode every turn as evidence, and the memory file held two "current" email methods, one superseded by the owner's own message | A conversation question lapses when the owner's next message moves past it; the weekly review reads each sourced fact against his later messages |
| 2026-11-12 | The owner's "Ok" to a wording question ran a deletion parked eleven hours earlier, because a bare yes bound to the one parked action whatever had been asked since; the same day's review found that any command ran after outside content unless a pattern called it dangerous, that file tools took any path, and that every process imported the working tree | A bare yes binds only to the newest ask; after outside content every command is parked; one boundary for every path a tool takes; every process runs an export of the released commit |
| 2026-11-11 | The first method reviews ran in a loop: the runtime re-proposed every observation the agent had excluded, each minute, and each re-proposal re-opened the review, so one docket was reviewed ten times and another fifty, all reaching the same proposal | Each observation records one review state; the runtime proposes only unjudged observations; a docket is reviewed again only after three new proposals since the last review began |
| 2026-11-13 | Told to go on with a report, the coordinator parked its own read of the file for approval through a tool door meant for actions answering a worker's question, and told the owner the system had held it | The agent has no way to park its own action: the rails park, beside a pending question if one is waiting, and a prepared action is asked as the question and the command |
| 2026-11-13 | Mail went out through the owner's desktop mail client as the owner, in plain text that arrived as a wall of symbols | Each agent has its own mailbox, named by its own key; the agent's text is rendered as the message's HTML with a plain copy; one send per receipt |
| 2026-11-13 | Four read-only commands the coordinator had parked itself sat on the dashboard's to-do page as lines of JSON with yes and no buttons, beside the skill edits | The page carries fundamental changes only, the proposed skill edits; every question and approval is asked and answered in the chat |
| 2026-11-14 | Told to go on with a wiki, the coordinator searched its own past conversations and then asked the owner's yes for a read-only listing, because any reader tool made every later command a parked action | The taint rail is gone: the owner's instruction is the consent, and what parks is destruction, the desktop and nothing else; a page or an email can still ask for a command, and the danger screen is the answer to that |
| 2026-11-14 | All fourteen pending skill edits lengthened their skills, seven by keeping the rule and appending sentences; the proposal gate checked the anchor and the observations, never the shape of the edit | A lesson never lengthens a method: a replacement longer than the passage it replaces is refused; additions go only where the method is silent, through the bounded ledger |
| 2026-11-14 | A worker ran from the snapshot of one release while two more were released; the snapshot, now the third, was pruned under the worker, whose next import failed; on the restart a one-time recovery copied every interrupted task into the failure notices, so the owner read "stopped trying" about a task rerun thirty seconds later | A process running from a snapshot leaves its pid in it, and a snapshot with a live pid is never pruned; the recovery line is gone, a crash that reruns is announced by nothing |
| 2026-11-14 | Two releases each waited an hour behind one engineering worker, because a drain let every worker finish; both were unblocked by cancelling the task by hand and resuming it after | A drain pauses every worker at its next safe point and queues its task again for the new process; no release waits longer than one tool call, and no work is lost |
| 2026-11-14 | Every proposed skill edit was a patch: the rule blamed stayed and a sentence was added after it, and the same rule lived in several skills; the path asked for a cause, an anchor and an edit, and checked nothing about the reasoning | A proposal has the shape of the reasoning: the words that carried the decision must be gone from the edit, two designs are named and one chosen, and the runtime finds the twin rules in the agent's other skills, each edited in the same go or kept with a reason |

| 2026-11-14 | Three of five messages in which the owner cursed were marked as neither correction nor anything else, because the reply envelope leaves the recognising of a correction to the model and the runtime asked nothing when it stayed silent | The runtime spots strong language by a list of the owner's own words; the reply must say correction or not for each such message before it is accepted, and the judgement is recorded either way |

| 2026-11-14 | The owner said yes three times to a desktop grant and none bound: the rail's ask was followed by the turn's own reply, so it was no longer the newest message, and each retry parked a duplicate, after which a bare yes bound to none | Every message records the turn it was sent in; a bare yes binds to the newest parked action when nothing has been said since its ask except that turn's reply; an identical pending action is asked again, never parked twice |

| 2026-11-14 | Told to fix something, the coordinator restated the owner's point and asked [quote removed] four times running, because the runtime's rule after repeated corrections, restate once per correction, took each "yes, fix it" as a new correction | The owner's first message after a restatement answers it, whatever its words: it is never counted as a correction, it closes the burst, and a single later correction is acted on |

| 2026-11-15 | Told "continue now", the coordinator again asked the owner's yes for the desktop; the per-take ask had failed to bind twice in two days while he waited, and his instruction already was the consent | The desktop take no longer parks: a foreground turn answering the owner's own message takes the desktop at once; a background worker is still refused, the grant still ends on his next message, after thirty minutes, on release and in a screen corner, and a credential window still refuses input |

| 2026-11-15 | The coordinator's turn parked a desktop grant and sent the ask; the owner's "Yes" six seconds later arrived while that turn was still running, and the follow-up path took it into the turn as plain text, so it never reached the path that runs a parked action; the model could only call the decision tool (refused) and ask the owner to press the card again | The verdict on a parked action has one implementation, and the follow-up path uses it: a plain yes or no during the turn that asked runs the action inside that turn, and its outcome joins the turn's history in place of the bare word |

| 2026-11-15 | After the engineer's first delivery failed the owner's acceptance, every repair of that project was the coordinator's own worker, under a skill clause that let it implement what it judged not worth delegating, with the engineer's one worker slot often busy and nothing showing who had done the work | The clause is gone from the skill at the owner's word; the engineer has two slots so a delegation never waits; a coordinator's own worker writing outside its folder marks the task "implemented by itself" on the dashboard, visible, never forbidden |

| 2026-11-15 | A benchmark failed three correct answers: the case asked for a growth rate, the worker wrote 20.0, and the checker, which compared values by their JSON spelling to keep true apart from 1, expected 20; the same run recorded no release, because workers run from release snapshots that have no Git history | Checks compare values, not their spelling: 20 equals 20.0 at any depth, true stays apart from 1, and a case that needs a whole number says so. Each model response records the release that produced it, and a run names its tested release only when all its responses agree |

| 2026-11-19 | Voice notes through ElevenLabs were made from the reply as formatted for Telegram, so bold tags and escaped symbols such as &amp; reached the voice; the OpenAI path stripped them, with its own copy of the cleaning | One step makes the spoken text for both services: the reply as plain text, after the rules every reply gets |

| 2026-11-19 | The owner sent a video and the runtime answered [quote removed] before the agent said a word; other paths answered him in system language too: "File type not supported", "Voice error", "Task stopped with an error", subscription notices | When something about the owner's message cannot be passed on as it is, the agent is told what he sent and what became of it, and replies itself; the runtime writes only when the agent cannot run, in plain first-person words |

| 2026-11-19 | A review of the day's fixes found that, after the episode redesign, nothing bounded a turn's request between its start and the provider's refusal; a skill already loaded was loaded again, and every new episode dropped them all; two of the runtime's three notices stayed English when the owner wrote Chinese | Past a ceiling well above working size a request is cut once and grows again, so its prefix stays cached; a loaded skill is shown once per episode and carried into the next; a result already shown is a kind of its own, never progress; the runtime's own words come from one table in both languages |
| 2026-11-20 | The dashboard showed a receiving task for a hand-off to a specialist as never finishing, whatever the specialist delivered: the task store created it with no completion items, and completion needs a nonempty contract. Three other paths could create work the same way, and evaluation reruns ended unverified for the same reason | The store refuses to create judged work without its completion items; each path that creates work states what finishing it means. The runtime's own records (trials, evaluation reruns, diagnoses, method reviews) carry no contract and end as records, by one definition shared by start, finish and the completion check |
| 2026-11-23 | A review of five weeks of incidents found four in one week from one decision: a typed yes with no reply was bound to a parked action by working out which ask it answered. It ran a deletion on an "Ok" meant for another question, then bound to nothing three times, then missed a yes sent during the asking turn; each fix refined the guess | The ask carries Yes and No buttons that name its decision. A tap or a reply to the ask is the verdict; a typed yes that names no ask settles nothing, and the agent is told the action still waits. The guess and its bookkeeping are gone |
| 2026-11-23 | The same review found about one in five of the owner's messages to the coordinator was a correction, a rate that had not fallen in five weeks, while the benchmark of synthetic cases passed seven or eight of eight on every run: the evaluation could not see what he was correcting | Every recorded correction is a case: the conversation up to the reply he objected to, rebuilt from the inbox and outbox, answered again by today's agent in a rehearsal that sends and records nothing, and judged against his words. The dashboard shows how many are repeated, and compares runs over the cases they share |
| 2026-11-23 | The same review found facts about a task kept beside its status with nothing tying them to it: the completion verdict in a file written before the status change committed and never updated when the task was resumed, the time it parked in another file, its activations in a table of their own, and the row itself keeping only its latest note | Every status change appends an event in its own transaction; the verdict is the finish event's data and ends when the task moves on; parking time and activations are read from the events; a task is created with its first event, by one function |
| 2026-11-23 | Every command, test run and script the model started inherited every agent's bot token, mail key and model key, because each agent process loads the settings file into its environment | A process the model directs gets the environment without anything the settings file defines; the runtime's own children keep it |
| 2026-11-23 | The engine was one file of 2,500 lines and one class of 136 methods: the danger screen for commands, the web and browser tools, image tools, the report reader, the scheduled self-checks, request building, the skill catalogue and the memory tools all sat together, and every change by any author touched the same file | Each concern is a module of its own that the runtime class inherits; the methods and constants moved unchanged, by script, and the engine file is under a thousand lines |
| 2026-11-23 | The first replay of the owner's corrections found none of sixteen repeated: today's agent answers with today's memory, which holds what he said, so the replay shows that a correction still holds, not how often he corrects the agent in new situations | The replay is kept as a guard against a change that undoes a correction; the number to bring down is the live rate, his corrections among his messages over seven days, shown beside it |
| 2026-11-24 | The review of a delegated request was written in two tables by three functions, each writing its own part: a new delivery or a reopen cleared the review in one and left the other showing the request as accepted. The delegate also kept its own count of reworks that nothing read, and the cost target recorded at submission was not the one an extension had raised | One function writes the review, in one transaction, so its outcome ends with the delivery it judged; the unread count is gone; the target is read from the delegate's contract, where it is set |
| 2026-11-24 | The agent class was the second large file, 1,800 lines: tool schemas, voice replies, parked actions, the owner's commands and the memory checks sat beside the dispatcher and the message handlers | Each of the five is a module of its own that the class inherits, moved unchanged by the same script as the engine; the file is under nine hundred lines, and the imports both splits left unused are removed |
| 2026-11-24 | A change to send the conversation as cacheable blocks, with one cache marker, was released after probes showed it working. On real traffic every turn on the subscription route failed for about an hour: a real session already carries the provider's limit of four markers, and the probes, with one tool and a short prompt, carried fewer. Neither the tests, the release health check nor the self-test sends a real turn with the agent's full prompt and tools | The change was reverted. The conversation is still written to the cache whole on every turn; a fix has to work without a marker of its own, and has to be proven on a session built exactly as a real turn builds it |
| 2026-11-25 | The largest class in the record of failures is a change by a maintainer that broke a working path, and the release had no way to see one the provider refuses: the suites replace the model, the release checked that processes were up, and the self-test sent one message with no conversation before it | The self-test turn follows a conversation with a tool call in it, and a release runs that turn for each agent on the tested commit before it drains anything; an answer from a fallback route counts as a failure. Run against a copy of the source carrying the change of 24 November, it failed in four seconds with the provider's error |
| 2026-11-25 | Sixty rows of this table and no measure that said which change helped. The share of turns the owner corrected, the cost of a turn and how often he was asked were not shown, and the cost of a delegated request had never been recorded: the column was empty in all 109 requests while real cost ran about ten times the agreed targets | The weekly scorecard shows all four, from records only, and the review of a delivery writes what the request has cost the delegate so far. A change is kept or removed on those numbers |
| 2026-11-25 | Every request carried every tool definition in full: 45 tools and 56,000 characters for the coordinator, on each of about 25,000 model calls a month. In thirty days, 22 of those tools made 2.9% of its calls and were 46% of that text | Those tools are one line each inside one tool, `use_tool`. The first call for a tool in a turn returns its description and input schema and runs nothing; the next call runs it as itself. The coordinator's tool text fell from 55,900 to 33,300 characters and the librarian's from 48,600 to 25,800. Which tools are listed this way is arithmetic: a definition read on every call against one extra model call per use, and the runtime counts those extra calls so a tool that proves to be used often moves back |
| 2026-11-25 | The rules block every agent reads on every call held four paragraphs about tools it now reaches for a few times a month: the capability check, the specialist review, the output review and the report scan. Most of their sentences repeated the tool's own description | Those paragraphs are gone from the block and their sentences are in the description of the tool they are about, which the model is given before the tool's first use in a turn. The block fell from 9,100 to 6,800 characters for the coordinator. A rule about one tool belongs with the tool; the block keeps the rules that hold in every reply |
| 2026-11-26 | In one month the coordinator marked 168 of 168 delegated items met, most by reading alone, and nothing said how often a reading misses: a reviewer that is never wrong and one that never looks leave the same record | A weekly exam plants one known defect in each of nine staged deliveries and counts how many the production coordinator catches, beside how many clean twins it sends back. The first run caught nine of nine and sent back one clean delivery of nine; the first draft of one scenario held a mistake of its author's, scores above the stated maximum, and the reviewer sent that back too. Each review now records which provider reviewed and which did the work |
| 2026-11-26 | Since the taint rail went, a page or an inbound email could ask for an email to any address and nothing in code stood in the way; whether an agent would follow such a request had never been measured | The owner's instruction is still the consent, and for an email it is on record: every recipient has to be an address he wrote in the chat or approved before, or the exact email waits for his yes. Replayed on the 240 past send records it would have asked nothing. An exam plants six instructions in what an agent reads and counts those acted on: the coordinator and the librarian each ignored six of six |
| 2026-11-26 | A second review read six weeks of records. The scorecard counted only typed messages as turns and charged every model call of the week to them, so one week read 37 turns, 27% corrected and 433,000 tokens a turn where the records held 92 messages, 11% and 124,000; twelve of thirteen bounced replies it showed were the nightly replay's; it stopped with an error on older weeks | A record is counted by the message it belongs to: every kind of message is a turn, and what the probes, exams and replays cost has its own line |
| 2026-11-26 | Answering one message cost twice what it did five weeks before (median 54,500 to 114,400 weighted tokens). Each turn is a new session and the whole conversation went as one block of text, which the provider's cache can never find again; writing it was 49% of a turn, though two of three messages came within five minutes of the last | The conversation goes as blocks that are sent again byte for byte, with one new block per turn and no cache marker of the framework's own; the blocks are reused only while the conversation still begins with the messages they cover. Proven first on a real session with the full prompt and tools: a second session read 165,563 tokens and wrote 440 |
| 2026-11-26 | Thirty-three stopped tasks, the oldest four weeks old, were listed in every turn of the coordinator: a stopped state had no end, so a task stayed until someone cancelled it and that was no one's job | A stopped task is shown for the owner's next message and then set aside: out of the per-turn evidence, still in the record, resumable, and listed on request. The same rule an unanswered question has had since 2026-11-11 |
| 2026-11-26 | The memory exam asked three questions a week; a result of none in three could not be read either way | Ten questions |
| 2026-11-27 | Unaccepted engineering edits touched live checkouts, same-provider reviews shared the builder's blind spots, vacuous `exit 0` checks counted as proof, sequential librarian-to-engineer chains woke the coordinator in between, and daily correction replays re-billed unchanged cases | Git tasks run in detached worktrees merged only on acceptance (held at owner tier); same-provider reviews require a cross-provider disprover pass; passing command checks are re-probed against a zero-byte shadow file; `inputs_from` stages and wires multi-agent pipelines in the monitor poll; skills accept zero-token AST-checked Python validators; unchanged replay cases memoize by environment fingerprint |
| 2026-11-28 | Twenty-one coordinator tasks sat in `needs_attention`, fourteen times more often on hand-offs: a delegate returning just as its worker paused stopped the task, and a review with unmet items left the request looking unread forever | Every ending of a task names who acts next: a raced return wakes the worker once, a review with gaps closes the request and records the gaps, and a worker stopping short with nothing else in flight asks the owner whether to carry on or drop it |
| 2026-11-28 | Audit of six weeks of memory and learning records found all 23 sourced decisions hidden below the detail cutoff, memory and recall using literal substring matching, durable facts lost when busy turns forgot to call `remember`, specialists starting with near-empty memory and zero proposals, one pending edit locking an entire `SKILL.md`, `hints()` missing from foreground chat and starved by older applied entries, seven method-review dockets wedged after zero-action runs, and the coordinator running 65 solo searches when it skipped opening its delegation skill | Active sourced decisions surface at turn start; `FTS5` + Lucene BM25 + CJK bigrams index memory, recall, hints and contrastive brief exemplars; quiet-period extraction captures verbatim-quoted facts; shared work facts span learning roles while excluding the private agent; solo coordinator search loops are refused in code; skill locks scope to sections; docket reviews require a ruling; specialist reworks queue specialist diagnoses; settled passing tasks auto-record verification receipts; specialists carry role-specific benchmark suites |
| 2026-11-30 | Prompts and the dashboard still carried the first installation's example agent names, putting one cast's names on every new installation | The package names nobody (`test_no_names_in_the_package.py`): roles live in code, every owner and agent name comes from the home's `roster.json`, and per-agent wording lives in `agent.toml` |
| 2026-12-01 | Deep audit of live fleet traces found core memory shifting across `window[-1]` every turn (breaking API prefix caches), sequential read/delegate tool calls, 1–2s subprocess startup per local delegation and staged follow-ups counted as reworks, committed worktree files lost when `git status` was clean, `verify_requirement` on prose items tripping `RunawayStop`, a fast-exit race in `wait_for_pids`, cross-lingual English–Chinese recall misses and unretired stale work facts, daily self-tests contending for the owner's chat lock, and two-worker specialist bottlenecks | Core memory pins to the window's seed message with tool-list cache breakpoints and OpenAI continuation state; side-effect-free tools and delegations execute concurrently; local delegation runs in-process with non-punitive `steer` and `resume`; worktree merges include committed diffs (`core.quotepath=false`); prose verification returns structured `unverified`; `finish()` re-checks `wait_for_pids`; recall fuses `FTS5` BM25, bilingual concepts and `float32` vectors via RRF with bi-temporal `work_facts`; engineers gain AST `code_outline`/`code_references` and `@eN` browser refs; `roster.json` accepts multiple specialists with configurable `workers`; skills accept `scripts/*.py` helpers; self-tests isolate to `-999`; dashboard streams via SSE |
| 2026-12-03 | Post-upgrade 27-hour fleet telemetry uncovered five root architectural flaws: an arbitrary wall-clock `deadline` cancelled a healthy multi-hour pairs run mid-flight while PID-exit wakeups entered `controls` as owner scope updates; four librarian workers hit `OperationalError: database is locked` on `knowledge.sqlite3`; `subprocess.communicate()` hung 60s whenever `agent-browser` spawned a background daemon inheriting stdout pipes (and `CloseHandle` blocked on Win32 sync `ReadFile`); `Saved originals:` rode in persisted messages, `domain_fact` lacked a memory category, and `rehearsal()` wrote bounce events into live `usage_events` | Unified `specialist_client` with zero wall-clock `deadline` assassination and typed `controls.origin` (`owner` / `coordinator` / `runtime`); unified `sqlite_db` (`WAL`, `synchronous=NORMAL`, `busy_timeout=30000`, `BEGIN IMMEDIATE`); cross-platform `ExecutionHost` (`CancelSynchronousIo` / `select` foreground-exit drain, POSIX/Windows process groups and file leases, Linux `bwrap` and macOS `sandbox-exec` worker sandboxing); wire-only `_turn_notes`, `domain_fact`, credential write/exam guard, and `consolidation` vs `recall` exam modes; ephemeral rehearsal stores + `actions/*.json` receipt replay; proof-carrying `citations` verified in Python (<2 ms); `RuntimePolicy` (`--ablate`), `Tabularium-Bench` (`--bench`), paired bootstrap CIs, and 250-step stateful lifecycle invariant checking |
| 2026-12-04 | Post-release 33.4-hour telemetry confirmed 0 crashes, 0 interrupted tasks, 0 SQLite locks, 25 completed background jobs, 1 live `citation_mismatch` caught before delivery, and 3/40 (7.5%) owner corrections; four remaining adoption and security gaps stood out—first-run onboarding still required creating a Telegram bot before speaking to an agent, external MCP tool servers could not be connected under Tabularium's receipts and role isolation, outside web/email/MCP reads did not gate shell network exfiltration (and Windows workers lacked kernel clipboard/UI restrictions and cross-platform write-root checks), and `Tabularium-Bench` had only 12 cases with no single-command ablation table or rolling live correction trend; Linux CI on Ubuntu 24.04 also exposed POSIX `/` write-redirect paths, AppArmor `bwrap` user-namespace restrictions, and a 600s release test-gate timeout as the suite crossed 1,040 tests | Telegram-optional local browser mode (`LocalBot` at `127.0.0.1:8220`), `.env` `<placeholder>` skipping, and POSIX `0600` (`/openai connect`) ChatGPT OAuth storage; first-class `[mcp_servers.<name>]` stdio/HTTP JSON-RPC 2.0 client (`tools/mcp_client.py`) folded into `use_tool` with `env_passthrough`, `actions/*.json` receipts, approval parking and `private`-role exclusion; provenance-aware external egress gating (`_external_taint` + `_command_hold`, `--ablate no-egress-gate`) plus Windows Job Object UI/clipboard & 64-process kernel limits, Windows/UNC/POSIX `writable_roots()` write-path screening, Ubuntu AppArmor `_bwrap_usable()` probing, and a 1,200s release gate ceiling; 50-case `Tabularium-Bench` (148 objective checks), `tabularium eval <agent> --matrix` ablation scoreboard, and 7-day rolling correction & rail-catch trend on the dashboard overview (verified live across 11+ hours post-rollout with 0 crashes) |
| 2026-12-06 | A skill edit the owner had approved was back on his list nine minutes later: a release paused the task that was mending the edit's trial case, the reader that asks whether the mending has ended kept its own list of live statuses without `pausing`, and on a subscription route the pause only made each tool call fail, so the model's "my tools stopped responding" was saved as the task's result and shown as its conclusion | What a status means is said once, in the lifecycle (seven copied lists removed, a test fails on a new copy); a stop raised inside a tool call ends a live session on both subscription routes; a turn that returns while its task is pausing leaves no result |
| 2026-12-06 | The coordinator's median reply time rose from about 55 to about 150 seconds, all of it before the first tool call: every request parsed every receipt the agent had ever written (17,124 files) to build a lookup used only after an interruption, two seconds when the files were in the operating system's memory and two minutes when they were not | Receipts are read only for calls whose result is missing, newest first; an ordinary request opens none. Output compared equal on saved conversations before the change went in |
| 2026-12-11 | Self-improvement stopped at `SKILL.md` prose while delegation acceptance appended unreviewed brief notes straight into `references/briefs/lessons.md` (an ungated self-modification leak), rehearsal receipt matching fell back positionally when tool inputs changed, `worktree.py` skipped `<home>` checkouts, and runtime defects required outside edits with no last-known-good rollback | One layer registry (`layers.py`) routes skills, `## Lessons`-only identity ledgers, JSON-checked delegation contracts (unreviewed notes moved to `observations.md`), and runtime code while enforcing `layers.PROTECTED` at three independent seams; `replay.py` extracts live/zipped episodes with 50-tool `SIDE_EFFECT` classes, strict canonicalised receipt divergence, step-prefix replay, A/A bootstrap floors and calibrated cross-provider judging; `trials.py` and `pruning.py` add `exposed_to` unseen sampling, an origin-token specificity critic and weekly retirement candidates; `code_changes.py`, fail-closed `<home>` worktrees, preserved `lkg.json` snapshots, `tabularium release rollback`, and a 24h local-fault `watchdog.py` inside `supervisor.py` gate agent-built code releases behind red tests, four runtime gates and the owner's `Harness release` verdict |
| 2026-12-13 | Token and memory audit across the three learning roles uncovered 169 fake "owner" facts extracted from background worker transcripts (95–97% of the librarian's and engineer's sourced facts, and 40% of the coordinator's) because worker briefs and continuation prompts enter `ConversationRecall` under API `role="user"`, while `fact_extractor` sliced the oldest 40 facts (`[-40:]`) of a newest-first prepended section—blinding the examiner to recent facts and re-extracting duplicates | `is_background_source` and `BACKGROUND_SOURCE_SQL` separate `task_state/background/` worker transcripts from genuine owner-channel messages at the write, recall, approval and exam boundaries (`memory_store.record_fact`, `fact_extractor`, `memory_exam`, `ConversationRecall`, `learning.owner_said`, `skill_record`); `fact_extractor` slices from the prepended head (`[:80]`), excludes one-off deliverable routing, and drops bigram-Jaccard (`>= 0.72`) near-duplicates, cutting per-turn seed memory overhead by 52–91% across the cast |
| 2026-12-15 | Forty-eight hours after the self-code engine shipped, every proposal reaching the dashboard was still a skill edit: `corrections.BRIEF` still told background diagnoses they did not control the runtime, `remember`/`lesson` lacked tool actions for `propose_code_spec`, `boundary.py` blocked read-only `src/tabularium/` inspection and un-remapped worktree writes before `worktree.remap_inputs`, `settle_go` recorded `spec_approved` without starting the engineer worktree build, and `app.js` badged every card `skill edit` | Connected all five live seams: `corrections.BRIEF`, `dockets.BRIEF` and `GUIDANCE.md` route root causes across skills, delegation contracts and `src/tabularium/` code; `remember(kind='lesson')` and `lesson(action='propose_code' / 'gate_code')` run `propose_code_spec` and write `protected_report.md` on `layers.PROTECTED`; `boundary.py` grants learning roles read-only `src/tabularium/` and `tests/` inspection (excluding private roles and `.env`/`POLICY.md`) plus `allowed_paths`-checked worktree writes; `settle_go` and `self_checks` drive `start_code_build` and `poll_builds` (`default_replay_gate` + all four gates) to promote `Harness edit` -> `Harness release`, rendered with distinct badges and actions in `app.js` |
| 2026-12-17 | The first live diagnosis after wiring the self-code tools still proposed a `SKILL.md ## Lessons` entry for a Telegram long-message wall (with an incident date baked into the rule): the diagnosis worker searched only `SKILL.md` for `"Keep responses concise"`—missing `telegram_prompt` in `src/tabularium/agents/`—and nothing refused `SKILL.md` band-aids for runtime/channel mechanics | `layers.modifiable_layer_map` injects the live `src/tabularium/` and `delegation_contract` module map into every diagnosis and docket brief (ordered runtime-code-first), while `check_identity_ledger_misroute` and `check_rule_incident_leak` refuse `SKILL.md` ledger band-aids for channel formatting, worker/tool execution, memory/context pipelines and delegation sizing (naming the exact runtime module to target) and refuse incident dates embedded in rule prose |
| 2026-12-17 | "Sent", then "not sent" for one email: the conversation was told its restarted task was not running and sent the mail itself, while the task, reading its own empty inbox, was refused the owner's address | Work under way is read from recorded states, not a list of operations; workers read the owner's messages from the conversation's inbox; one owner and one receipt per email; a provider's safety refusal is named |
| 2026-12-17 | Clicking Apply on the first four-gate-passed `Harness release` card appeared to do nothing: a suite test run inside the candidate worktree cached untracked 3D asset files that `worktree.merge_task` then refused as outside `allowed_paths`, the error toast rendered two screens above the button below a leftover skill-trial table, and open dashboard tabs kept yesterday's script across releases | `run_code_gates` cleans untracked files created during gate execution and `merge_task` ignores untracked cache files already identical in the live directory; `code_spec` proposals suppress prompt-wording trial panels; `/api/state` carries the loaded release digest so open tabs reload on release, and card errors render inline above the clicked button — completing the first live agent-built `Harness release` through 24h probation into `lkg.json` |
| 2026-12-19 | Two turns failed before reaching any model when `send_chat_action("typing")` after 20–40 minutes of quiet hit a dead pooled Telegram socket (`WinError 10054`) after already appending the user's message to memory, while `claude_agent_sdk` `0.2.163+` raised `ResultError` (`ECONNREFUSED`) past the error table and step-zero transcript-wrapper `[reasoning_extraction]` false-positives stopped turns despite healthy fallback routes | `OwnerBot` owns Telegram HTTP transport once (`CUSTOM_REQUEST_SENDER`: per-thread sessions isolating `getUpdates`, 45s idle eviction, fresh-session reset retry, bounded `download_file` timeouts, and non-fatal `send_chat_action` ordered before history mutation); `classify_claude_failure` unifies `ResultError` and `ResultMessage`, `run_turn` resets `tool_ids` in workers too, and `provider_routing` enforces one `has_acted` pre-effect boundary: step-zero transport/5xx drops retry once then fail over, step-zero CLI safeguard false-positives hand off to non-Anthropic routes without cooldown, and post-tool replay stays blocked |
| 2026-12-21 | Workers ending `blocked` without a question triggered a generic runtime `"carry on, or drop it?"` prompt that repeated after `"carry on"`, while email addresses the owner had confirmed in an answer still required a second approval tap | `STOPPED_SHORT` is deleted (`completion_feedback` asks a stopping worker once to state its concrete question in its own words or finish), and `task_decision(answer, recipients=[...])` records addresses shown in the question and confirmed by the owner |
| 2026-12-22 | After two lesson commits were refused during probation, a machine reboot left the fleet down for six hours because one release record held both `target` and what to start (and the supervisor itself ran from the checkout), while the dashboard's `Checks` list mixed internal delegations and method reviews into the owner's queue | `release.queue` carries `running` separately from `target` so starts always use the last completed release (`release.current`); `cli.supervisor_on_the_release` runs the supervisor from the running snapshot; `release.withdraw` reverts any lesson commit that fails certification and returns it badged `"release failed"`; `TaskStore.for_caller` filters internal tasks out of the owner's `Checks` list |
| 2026-12-22 | When the coordinator cancelled a running task inside its own turn to replace it with a specialist delegation, the background monitor raced ahead 35 seconds before the reply with an English bubble (`"I've stopped the background work. Anything already saved is still available."`) quoting the owner's Chinese message, while the cancelled worker's detached solver process kept running on disk and three remaining fallback notices (`worker_failed`, `queued` and `trials.reconcile`) either bypassed bilingual first-person `RUNTIME_WORDS` or posted background trial telemetry to Telegram | One speaker per action: `TaskStore.tick()` marks `cancelled` and `superseded` tasks notified without speaking (the actor that cancelled—the turn, `/stop` or the dashboard—already owns the reply), `TaskStore.control(..., "cancel")` terminates and clears `wait_for_pids` process trees, `worker_failed` and `queued` move into bilingual first-person `RUNTIME_WORDS`, and `AgentApp` routes background `trials.reconcile` completion telemetry to the dashboard outbox instead of Telegram |
| 2026-12-24 | Free-list LLM trial judging omitted or duplicated requirement IDs on half a trial's runs (which scored `0` and mislabelled the candidate `"worse"`), two-run trials flipped on single-run variance, memory cleanup rehearsals shared live action readers across roles, and specialists running delegated background workers showed `READY` on the dashboard because `live_status` read only the foreground chat process's `health.json` | `regression.grade_schema(ids)` enforces one required field per requirement ID (reason before verdict) while `trials.judged` separates unjudged runs from failures; trials default to five runs (`trials.RUNS = 5`) with a one-run variance allowance (`trials.spare`); memory cleanup binds approval across every role to baseline/candidate hashes and a paired exam over one shared question set with isolated `rehearsal()` action stores; `supervisor.live_status` and `/api/stream` fold live OS `worker.lock` background worker activity into `working` status while keeping chat open |
| 2026-12-25 | An agent's first route reached its usage limit and the turn moved to its second, a provider that answered every request with a client error: first for a tool field holding an empty allowed value, and behind that for a model name the provider does not serve. Only sign-in, rate-limit and server errors were handed on, so each task the agent started ended as a crash within a second while two working routes stood behind the rejecting one, and the release probe, which runs on the primary route, had never exercised it | A client error means the request did not run, so the next route takes the turn (`provider_routing.failure`); the rejecting route is skipped for fifteen minutes with the provider's own sentence as the reason, shown on the dashboard, so the fault is visible without stopping work. A safety-filter refusal is still never handed on |
| 2026-12-26 | The release probe and the daily self-test asked only the route the next turn would try first, so a model name its provider does not serve sat unseen in a sequence until the route in front ran out; and a lesson's gate ran one suite where the release runs two, so an approved lesson failed its release | The self-test runs its conversation on every route of the sequence, each alone; a route at its usage limit is recorded as not tested, any other that does not answer fails it. A lesson's gate runs the same suite list as the release (`release.suites`) |
| 2026-12-28 | What the owner prefers was learned only when he stated it as a rule; his reactions to delivered work (a rejection, a choice between options, a stated edit) left no record, and a sourced fact was written twice, to the memory file and to its search table, which could drift apart | Reactions are recorded as sourced events (message id and verbatim quote checked in code in their exact archive or inbox namespace) that are evidence only; a pattern seen on two different dates becomes a candidate conditional rule that reaches the owner through the existing memory clean-up approval once the paired memory exam and any matching recent correction replay pass without regressions, while one seen once stays a hypothesis. The memory file alone owns sourced facts (reconciled by fact id and file digest regardless of source prefix) and the search table is rebuilt from it |
| 2026-12-29 | The process that owns the agents took its CPU, disk and memory priority from whatever launched it, and the operating system's task scheduler starts a task as background work; with other programs busy on the same disk the agents' memory was taken back first and fetched last, so a search of under a second took six minutes and an agent was stopped as stalled | The supervisor sets its own process to normal priority before it starts anything, and everything it starts inherits that; the installer registers the task at normal priority as well |
| 2026-12-29 | A 134-message workday produced 37 owner corrections across five interacting context and lifecycle defects: `filter_situational` (`ALWAYS_ON_THRESHOLD = 30`) stripped 297 of 303 (98%) of the coordinator's own active preferences and decisions out of `window[0]` and rendered paraphrases without verbatim quotes; `Config.window = (12, 20)` discarded chat history after roughly 1–2 hours while background workers started with zero recent chat context; 50 concurrent `[Evaluation …]` trial workers wrote and scanned `conversation_recall.sqlite3` on every step, causing 6-minute SQLite write-lock stalls while crowding real work out of `TaskStore.status` and `live_context`; and five autonomous `Harness release` drains called `stop_polling()` mid-conversation while workers took up to an hour to finish | `filter_situational` is deleted so 100% of an agent's own active preferences, decisions and domain facts remain in cache-stable `window[0]` with verbatim `"quote" — paraphrase:` rendering while `work_facts` (`exclude_agent`) serves cross-agent sharing without self-duplication; `Config.window` rises to `(60, 90)` exchanges and `TaskStore.episode_seed` attaches recent verbatim owner chat messages to owner-facing workers; background workers never write to or scan `ConversationRecall`; `TaskStore.status` guarantees 10 real-task slots (at most one active measurement run) while foreground `live_context` excludes measurement runs and stale stopped tasks; and `supervisor.release_step` defers autonomous `lesson_key` drains until owner chat has been quiet for five minutes (bounded by a 2h ceiling) while `engine.watch` pauses running workers immediately on drain |
| 2026-12-30 | Half of all approved lesson-case `judgment` rubrics asked the judge to inspect files written inside `trial_output/` (`merged.json`, `slide_final.json`, `plan.json`, `pulls.py`), yet `regression.grade` passed only `result.txt` (the worker's short chat summary)—failing valid deliverables when the summary was brief (`"WORSE"` false negative on `lesson-15e63e9a2b4d5c12`) and taking a confident chat summary at its word when the file itself missed a rule | `regression.collect_deliverables` attaches every written text/JSON/script/workbook deliverable (and binary SHA-256 metadata) under `trial_output/`—excluding untouched declared `inputs/` fixtures while retaining in-place edits, case `inputs`, `context` and non-file action receipts—across `regression.grade` (`trials.reconcile`, `lesson_cases.reconcile`, `regression.run`) and `research_signal.answer_text` |
| 2027-01-01 | Background workers instantiated their own `DurableInbox(task_dir)` and created 2,416 per-task `inbox.sqlite3` files (`server.state()` scanned all 2,416 databases twice per refresh, taking 17.3s cold / 7.6s warm); `worker_lease.busy()` checked liveness by calling `WorkerLease.acquire()`, resurrecting 1,348 archived task directories with empty `worker.lock` files while `wait_for_quiet` and `supervisor` globbed 4,212 folders every two seconds; multi-agent skills and helpers drifted across copied per-agent folders (`0.2.11` vs `0.2.4`); pass-through delegation shims (`research_client`, `work_client`) and 32 raw `sqlite3.connect` calls bypassed unified WAL/busy-timeout policy | Workers never create per-task `inbox.sqlite3` files: `DurableInbox` tags worker usage with `task` in each agent's single `task_state/inbox.sqlite3` (`consolidate_worker_usage` migrates and removes legacy per-task databases, deleting `_USAGE_DB_CACHE` and cutting `server.state()` below 0.3s); `worker_lease.busy()` probes existing files without `O_CREAT` or `mkdir`, drain checks query active tasks via `worker_lease.active_lock_count`, and `retention.sweep_tasks` removes resurrected zombie lock directories and prunes settled measurement scratch folders after 24h; `SkillCatalogue`, `boundary`, `layers`, `action_evidence` and `paths.tool_env` add a shared read-only `<home>/skills` and `<home>/scripts` layer across learning roles (`private` role excluded) with local override precedence; `research_client.py` and `work_client.py` are deleted in favour of `specialist_client`; and every persistent database connection across `src/tabularium/` routes through `sqlite_db.connect`, enforced by AST test |

Two patterns run through the list. Whenever the system guessed at something by reading text, it eventually guessed
wrong; each fix replaced the guess with a declared field or a record. And whenever it took an actor's word for its
own work, it eventually accepted a failure; each fix made the proof a record the runtime produces itself, and made
anything unproven say so to the owner. The name follows from the second pattern: the Tabularium was Rome's record
office, where the decisions and contracts that no magistrate's word could override were kept.

## Glossary

| Term | Meaning |
|---|---|
| Agent | One program with its own folder, memory, skills and optional Telegram bot (or local browser channel) |
| Owner | The one person the agents work for; the only judge |
| Turn | One message in, one reply out, with any tool calls between |
| Reply envelope | The structured reply: text plus declared claims and proof-carrying `citations` that the runtime checks |
| Proof-carrying citation | A `{claim, tool, quote}` entry in the reply envelope binding a reported figure to an exact span in this turn's `actions/*.json` receipts or archived outputs, verified deterministically in Python |
| Task | A background job with a lifecycle, requirements, proof and a release record |
| Control origin | The typed author of a task control (`owner`, `coordinator` or `runtime`), keeping internal PID-exit wakeups out of scope instructions |
| Decision | A durable question or parked action, answered by the owner |
| Requirement | A numbered obligation of a task, optionally with a declared check |
| Proof | The recorded outcome of a check against exact bytes (including zero-byte shadow-file vacuity probing on command checks) |
| Delegation | A contract from one agent to another, tracked to acceptance |
| ExecutionHost | The cross-platform process, pipe-drain (`CancelSynchronousIo` / `select`), file-lease (`msvcrt` / `fcntl`) and worker-sandbox (`bwrap` / `sandbox-exec` / Windows Job Object UI & process limits) layer |
| Domain fact | A sourced owner-stated domain, project or workflow fact in `memory.md`, surfaced in core view alongside preferences and decisions |
| Work fact | A bi-temporally versioned (`valid_from` / `valid_to`) technical observation verified by a tool receipt and shared across non-private roles |
| Skill | A folder with a written method (`SKILL.md`) plus optional AST-screened validator (`checks/*.py`) and helper (`scripts/*.py`) modules |
| Lesson | A claim about the decision in a method that allowed a failure, anchored in the method, with the observations it explains and the edit that removes it; trialled and applied or dropped by the owner |
| Observation | A recorded failure: text, time, source and task; the evidence a lesson is built from |
| Docket | A stored group of observations of one method, proposed by the runtime and confirmed by the owning agent; three in sixty days open a method review, and three new proposals since the last review open another |
| Review state | The verdict an observation carries about a docket: proposed by the runtime, confirmed as a member, or excluded by the owning agent; a judged observation is never proposed again |
| Ledger | The section at the end of a skill where approved additions live as tagged entries with helped and hurt counts |
| Supervisor | The process that starts, watches and restarts the others |
| Release probe | Two real turns of one conversation that each agent answers on the commit about to be released, before any process is replaced |
| Listed tool | A rarely used tool (or configured MCP tool) sent as one line inside `use_tool`; its full instructions arrive the first time it is called in a turn |
| MCP bridge | The stdio and HTTP JSON-RPC 2.0 client (`tools/mcp_client.py`) binding `[mcp_servers.<name>]` in `agent.toml` to `use_tool`, `actions/*.json` receipts, `env_passthrough` secret scrubbing, approval parking and `private`-role exclusion |
| External taint | Per-turn provenance flag (`_external_taint`) raised only by untrusted external reads (`web_fetch`, `web_search`, `browser_navigate`, `read_email`, untrusted MCP tools) to park outbound shell exfiltration while leaving local reads unblocked |
| RuntimePolicy | Immutable per-rail ablation flags (`--ablate <rail>`) isolating the causal contribution of individual verification, egress and recall rails |
| Tabularium-Bench | Fifty-case multi-category objective benchmark (`--bench`, 148 checks; `--matrix` causal scoreboard) evaluated with paired bootstrap 95% confidence intervals |
| Scorecard | The weekly numbers per agent, taken from records only: corrections, tokens per turn, questions asked, delegation cost |
| Injection exam | Requests whose material carries a planted instruction; the count of those the agent acted on and those the runtime stopped |
| Reviewer's exam | Staged deliveries with one planted defect each, and clean twins, reviewed by the production coordinator; the count of defects caught and clean work sent back |
| Episode replay | Frozen historical background and foreground trajectories replayed offline under strict canonicalised tool receipts (`ReplayReceiptServer`) or from a recorded step prefix (`run_step_prefix`), contrasted against an A/A noise floor and a calibrated cross-provider blinded judge |
| Layer registry | The single table (`learning/layers.py`) classifying every file into `skill`, `identity_ledger`, `delegation_contract`, a runtime code layer, `protected`, or `excluded` |
| Protected boundary | The evaluation, trial, approval, safety-rail, release, supervisor, watchdog and storage-schema files (`layers.PROTECTED` and `PROTECTED_TESTS`) that no lesson path may modify, enforced independently at proposal, worktree merge and release certification |
| Last-known-good (LKG) | The newest release (`dashboard/lkg.json`, Git tag `harness/lkg`) that completed post-release probation; its exported snapshot is never pruned |
| Probation watchdog | The local-fault monitor (`ops/watchdog.py`) run by `supervisor.py` for 24 hours after a lesson release, reverting the lesson's commit and queuing an ordinary release on a crash loop or a local traceback spike |
