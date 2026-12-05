# Context loading redesign, 2026-10-23

The old request builder treated the agent's whole working state as relevant to every worker.
It also placed every optional skill description in every system prompt. A worker inherited
unrelated tasks/questions and current projects; its own full contract was pinned only after
history trimming, with brief/update truncation. These are ownership problems, not a need for
another summarizer.

Design considered: model-selected summaries of all context, or explicit ownership plus retrieval.
The latter preserves authoritative text and removes the global-state path from workers. No new
summarization service, vector database, routing heuristic, or additional model call was added.

## Measurement before changing code

Previous live benchmark: docs/evaluation-live-baseline.json, two cases per agent, k=1.
Generation input/cache-read/output tokens were Cato 162156/122205/1335; Cal 55238/0/513;
Vit 87001/69420/1296; Tacitus 86908/56221/2120. Input includes cache reads. These are accumulated
provider-reported tokens across responses, not the size of a single prompt or quota units.

Saved Claude worker system prompts: Cato 53807 bytes, Vit 32387, Tacitus 30338. Cal uses Responses
and had no corresponding saved system-prompt file. Optional/standing skill catalogue metadata
(name plus description) totals: Cato 14732 characters/30 skills; Cal 8424/19; Vit 10421/27;
Tacitus 2402/4 (its standing standing method remains in full).
At inspection time, current memory projection/live task projection sizes in characters were:
Cato 12741/2765; Cal 2227/0; Vit 2124/0. These are current measurements, not reconstructed
historical payloads. Tacitus memory and conversation were not inspected or measured offline.

## Replacement

- Workers receive live task evidence and pending decisions scoped to their own task. Foreground
  requests retain the cross-task overview and all pending questions.
- Core memory and sourced preferences remain current. Worker requests omit unrelated working
  threads, recent activity and project-register summaries. Those remain retrievable via read_memory.
  No memory file was changed; no arbitrary filtering of personal instructions was attempted.
- The initial skill index carries names. Existing skill(name="") returns full descriptions;
  skill(name="exact-name") returns the method. Standing skills, identity, policy, tool definitions,
  and the communication core remain loaded. Skill selection still requires model judgment;
  this change does not claim that all specialized tasks have been evaluated.
- Every worker request starts with its complete durable brief, acknowledged scope updates
  (including verified decision answers), and current completion requirements/next action/decision
  ledger. Missing or invalid contract data fails loudly. Saved conversation is not modified.
  Mid-session updates retain the existing delivery mechanism, including the SDK tool-result path.
- Removed the brief/update truncation constants, catch-and-continue missing-contract path,
  unconditional description catalogue and global working-state projection from worker requests.
- context_sizes.json under each runtime's task_state records integer character counts only:
  system, Anthropic-shaped tool schemas, prepared messages and the context components within
  messages. Components overlap with the message total; do not add them twice. This is the host
  request/session-start projection, not the SDK's hidden internal requests or exact provider tokens.

## Verification and comparison limits

New regression tests first failed on the old code: unrelated decisions/working state were loaded,
long requirements were lost, optional descriptions were always injected, and no size diagnostics
existed. Tests use real agent objects for all four roles, actual SQLite decision resolution and
reopened stores, real checkpoints, short/trimmed histories, and protected compaction. Foreground
questions, fresh core preferences, and standing methods remain available. Skill catalogue lookup
is tested, but the two live benchmark cases do not measure specialist skill-selection quality.

Concurrent release dd004a0 changes how isolated evaluations handle questions and correction bursts.
It also captured the context(store, chat, task) helper edit while this redesign was in progress.
Those changes are preserved. Any Tacitus quality change cannot be attributed solely to context
loading. The live comparison is a small observational baseline, not a controlled causal estimate.

Full-suite and post-restart live results are recorded below.

## Release and live results

Code release e8a536d; both full suites passed (362 shared, 92 Cato). Compilation and whitespace
checks passed. All four agents completed the announced graceful restart; new PIDs were confirmed.
All eight live attempts then completed under e8a536d, using the same benchmark fingerprint and k=1.

| Agent | Requirements passed | Input tokens | Cache-read portion | Output tokens | Responses |
|---|---:|---:|---:|---:|---:|
| coordinator | 100% → 100% | 162,156 → 93,235 (-42.5%) | 122,205 → 66,474 | 1,335 → 1,264 | 7 → 6 |
| librarian | 100% → 100% | 55,238 → 36,363 (-34.2%) | 0 → 0 | 513 → 453 | 6 → 5 |
| engineer | 100% → 100% | 87,001 → 54,341 (-37.5%) | 69,420 → 40,791 | 1,296 → 1,376 | 7 → 6 |
| private | 50% → 100% | 86,908 → 104,307 (+20.0%) | 56,221 → 78,417 | 2,120 → 1,374 | 6 → 7 |

All 32 requirements passed after the change (28/32 before). Grading still costs zero model calls.
Combined input tokens: 391,303 → 288,246 (-26.3%). This is an observed result,
not a promise of the same saving on ordinary tasks or provider subscription quota. Response counts
changed. Tacitus completed an additional case and used MORE total input tokens; its earlier question
stop and concurrent evaluation-policy change prevent attributing that quality difference to loading.
Provider/model/billing routes match the baseline: Cal OpenAI gpt-6.1-sol subscription; others
Claude SDK claude-opus-5-5 subscription. No benchmark failure was retried away.

Comparable saved system-prompt character counts (excluding the SDK active-model suffix):
Cato 52,892 → 38,269; Vit 31,912 → 21,584; Tacitus 29,759 → 28,030.
Cal's new system prompt is 22,535 characters; a saved pre-change prompt was unavailable.
Invoice-task context counts after the change:

| Agent | Core characters | Own live task characters | Contract characters | Prepared messages characters |
|---|---:|---:|---:|---:|
| coordinator | 7,569 | 374 | 512 | 13,258 |
| librarian | 1,270 | 373 | 512 | 6,581 |
| engineer | 1,193 | 373 | 512 | 4,753 |
| private | 14,856 | 372 | 512 | 17,868 |

The tool schemas are 5,316 characters in these restricted benchmark workers. Ordinary workers have
larger tool sets. The core, live state and contract are already included in prepared message counts.
Tacitus's numbers came only from the runtime's integer diagnostics, not inspection of private text.
Full synthetic results, per-attempt routes, deltas and numeric context diagnostics are saved in
context-loading-comparison.json. No additional restart is required for this report.

## Tool definitions (2026-11-25)

The replacement above left tool definitions loaded in full. Measured over thirty days, they were the largest
fixed part of a request: 45 definitions and 55,900 characters for the coordinator on each of about 25,000 model
calls a month, and 22 of those tools made 2.9% of its tool calls while being 46% of that text.

- Those 22 tools are one line each inside one tool, use_tool. The first call for a tool in a turn returns its
  description and input schema and runs nothing; the next call runs it as itself, so approvals, the path
  boundary and the receipts see the real tool. The list is constant, so the provider's cache still reads it.
- Which tools are listed is arithmetic: a definition read on every call against one extra model call per use.
  The runtime counts those extra calls (usage event tool_instructions), so a tool used often moves back.
- Four paragraphs of the shared rules block were about listed tools. Their sentences moved into those tools'
  descriptions; none was dropped unless the description already said it.

| Sent on every call, characters | Before | After |
|---|---:|---:|
| Coordinator tool text | 55,947 | 33,334 |
| Librarian tool text | 48,671 | 25,836 |
| Engineer tool text | 49,053 | 27,622 |
| Shared rules block, coordinator | 9,087 | 6,845 |

The private agent already has a short tool list and is unchanged. One real turn on each subscription route
called a listed tool this way and answered correctly; the fallback route was not tested with a real call. The
effect on cost is read from tokens per turn on the weekly scorecard.


## Prefix-cached seed pinning, wire-only attachment notes, hybrid recall, and zero-bloat MCP folding (2026-12-01 to 2026-12-04)

1. **Seed-pinned core memory and API prompt caching.** Moving core memory onto `window[-1]` on every turn mutated the
   previous turn's message whenever a new turn arrived, invalidating provider prefix caches. `request_context.py` now
   attaches fresh core memory to the opening seed message (`window[0]`), keeping completed intermediate turns
   byte-identical across multi-turn conversations, while `turn_loop.py` attaches tool-list `cache_control` breakpoints
   on Anthropic API calls and per-chat `ResponsesContext` continuation state on OpenAI Responses calls.
2. **Wire-only attachment notes (`_turn_notes`).** Local attachment cache paths (`Saved originals: ...`) are stored in
   `agent._turn_notes` for the active wire request only and never written into persisted `conversations` or
   `conversation_recall.sqlite3`.
3. **Surfaced decisions, `domain_fact`, and credential guard.** Core memory view (`memory_context.py`) surfaces active
   sourced preferences, active sourced decisions, and active sourced domain facts (`domain_fact`: durable project, desk,
   and workflow facts), extracted both explicitly and during quiet-period consolidation (`fact_extractor.py`).
   `memory_store.contains_secret` rejects API keys, tokens, and PEM keys at both write and memory-exam boundaries.
4. **Hybrid `FTS5` BM25 + bilingual concept + `float32` vector RRF recall and bi-temporal `work_facts`.** Automatic
   recall (`semantic_index.py`, `conversation_recall.py`, `work_facts.py`) combines SQLite `FTS5` (with CJK bigrams and
   Lucene BM25 IDF), offline English–Chinese concept expansion, and optional SQLite-cached `float32` cosine embeddings
   via Reciprocal Rank Fusion (`hybrid_rrf`), while shared technical observations (`work_facts.sqlite3`, excluding the
   private role) track `valid_from`, `valid_to`, and `superseded_by` so retired endpoints drop out of default recall
   without losing audit history.
5. **Zero-bloat MCP server folding (`[mcp_servers.<name>]` -> `use_tool`).** External stdio and HTTP JSON-RPC 2.0 MCP
   servers configured in `agent.toml` (`tools/mcp_client.py`) register their tools via `extra_deferred` in
   `deferred_tools.py` as one-line `mcp__<server>__<tool>` entries inside `use_tool` rather than top-level tool schemas,
   keeping baseline prompt token counts flat while delivering full JSON Schemas on demand and preserving `actions/*.json`
   receipts, `env_passthrough` secret scrubbing, approval parking, and `private`-role exclusion.
