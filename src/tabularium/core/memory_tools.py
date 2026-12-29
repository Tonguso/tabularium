"""The tools that read and write the agent's memory, and the fixed opening every conversation starts from.
"""
from tabularium.core import roster
import re
from datetime import datetime
from tabularium.memory.memory_context import read_view, WorkingMemory, current_context
from tabularium.learning.learning import record as record_lesson
from tabularium.core.outcome import Failed
from tabularium.memory.memory_store import append_unique, reconcile, record_fact


class MemoryTools:
    """Part of AgentRuntime (tabularium.core.engine): methods and constants moved here unchanged on 2026-11-23."""

    _exam_memory = None  # Only an isolated comparison reader has a frozen version.

    def tool_read_memory(self, section: str = "", query: str = "", offset: int = 0,
                         limit: int = 12000) -> str:
        try:
            text = read_view(self.AGENT_DIR, snapshot=self._exam_memory)
            headings = list(re.finditer(r"^(#{1,6}) (.+)$", text, re.M))
            section, query = section.strip(), query.strip()
            if not section and not query:
                return "Memory headings (choose section/query; section='all' reads all with paging):\n" + "\n".join(h.group(0) for h in headings)
            if section and section.casefold() != "all":
                matches = [h for h in headings if h.group(2).casefold() == section.casefold()]
                if not matches:
                    matches = [h for h in headings if section.casefold() in h.group(2).casefold()]
                if len(matches) != 1:
                    return "Section missing or ambiguous. Call read_memory without arguments for headings."
                h = matches[0]
                end = next((n.start() for n in headings if n.start() > h.start() and len(n.group(1)) <= len(h.group(1))), len(text))
                text = text[h.start():end]
            if query:
                from tabularium.memory.semantic_index import expand_bilingual_terms
                lines = text.splitlines()
                indexes = set()
                for i, line in enumerate(lines):
                    if query.casefold() in line.casefold():
                        indexes.update(range(max(0, i - 2), min(len(lines), i + 3)))
                if len(indexes) < 12:
                    from tabularium.memory.fts_index import rank_documents
                    chunks = []
                    step = 4
                    for start in range(0, len(lines), step):
                        window_text = "\n".join(lines[start:start + step + 2])
                        if window_text.strip():
                            chunks.append((start, window_text))
                    expanded_query = " ".join(expand_bilingual_terms(query, max_terms=32)) or query
                    for start, _ in rank_documents(chunks, expanded_query, limit=8):
                        indexes.update(range(max(0, start - 1), min(len(lines), start + step + 2)))
                text = "\n".join(f"{i + 1}: {lines[i]}" for i in sorted(indexes)) or "No matching memory text."
            offset, limit = max(0, int(offset)), min(24000, max(1, int(limit)))
            end = min(len(text), offset + limit)
            next_page = str(end) if end < len(text) else "none"
            return f"Memory: {len(text)} characters; offset={offset}; next_offset={next_page}. Repeat section/query for paging.\nHistorical entries are dated records, not current instructions.\n\n{text[offset:end]}"
        except Exception as e:
            return Failed(f"Error reading memory: {e}")

    def load_memory_context(self) -> list:
        """The fixed opening of every conversation. It holds no copy of memory: a copy here went stale while the
        corrections appended after it scrolled out of view (2026-10-12). The current core memory is attached to the
        latest message of every request instead (_attach_current_context)."""
        session_start = datetime.now().strftime("%Y-%m-%d %H:%M")
        text = (f"[Session started: {session_start}]\n[Your core memory is attached to the latest message of every "
                "request, read fresh from memory.md each time, so it is always the current version.]")
        return [
            {"role": "user", "content": [
                {"type": "text", "text": text, "cache_control": dict(self.CACHE_CONTROL)},
            ]},
            {"role": "assistant", "content": "Core memory loaded. Ready."},
        ]

    def _refresh_core_memory(self, messages, chat_id):
        """Make sure the conversation opens with the fixed seed (rewritten once per process start). Memory itself is
        never stored in history; _attach_current_context puts the current core on every request."""
        seeded = len(messages) >= 2 and messages[1].get("content") in ("Core memory loaded. Ready.", "Memory loaded. Ready.")
        if not seeded:
            messages[:0] = self.load_memory_context()
        elif chat_id not in self._core_versions:
            messages[:2] = self.load_memory_context()
        self._core_versions[chat_id] = True

    def tool_log_activity(self, note: str) -> str:
        return WorkingMemory(self.AGENT_DIR).activity(note)

    def tool_remember(self, kind: str = "", content: str = "", source: str = "", quote: str = "", valid_from: str = "",
                      valid_to: str = "", supersedes: str = "", old: str = "", new: str = "", reason: str = "",
                      name: str = "", state: str = "", done: bool = False, pinned: bool = False,
                      owner_asked: bool = False, method_path: str = "", cause: str = "", anchor: str = "",
                      silent_at: str = "", deletes: str = "", alternatives: list = None, siblings: list = None,
                      explains: list = None, spec_markdown: str = "", test_code: str = "",
                      extra_allowed_paths: list = None, chat_id: int = None) -> str:
        """One memory writer (2026-10-08): a sourced fact, an unsourced note, an exact correction, or a working
        thread. Replaces record_fact / append_memory / reconcile_memory / work_thread, which overlapped and were
        picked by the shape of the sentence rather than by rule; delete_memory_section is now a maintenance script."""
        if kind == "lesson":
            from tabularium.learning import code_changes, layers, learning as _learning
            home_dir = self.AGENT_DIR.parent.resolve()
            norm_mp = str(method_path or "").replace("\\", "/")
            is_code_route = bool((spec_markdown or "").strip() or (test_code or "").strip())
            if not is_code_route and method_path:
                rel_mp = layers.normalize_rel_path(method_path, repo_root=home_dir)
                if rel_mp.startswith(("src/tabularium/", "tests/")) or norm_mp.startswith(("src/tabularium/", "tests/")):
                    is_code_route = True
            if is_code_route:
                if not (content or "").strip() or not (cause or "").strip() or not (method_path or "").strip():
                    return Failed("A runtime code lesson requires content, cause, method_path ('src/tabularium/...'), anchor, spec_markdown, and test_code.")
                inferred_type = _learning.task_type_for(f"{content} {method_path} {spec_markdown}")
                if layers.is_protected_path(method_path, repo_root=home_dir):
                    key = _learning.propose(self.AGENT_DIR, chat_id, content, source or "foreground observation", inferred_type)
                    try:
                        layers.target(self.AGENT_DIR, method_path, allow_code=True, lesson_key=key, repo_root=home_dir)
                    except layers.ProtectedTargetError as exc:
                        return (f"Target lies in layers.PROTECTED ({exc}). Observation recorded as {key} and protected-boundary "
                                f"report written to task_state/change_specs/{key}/protected_report.md for {roster.owner()}.")
                if not (anchor or "").strip() or not (spec_markdown or "").strip() or not (test_code or "").strip():
                    return Failed("A runtime code lesson requires anchor (exact snippet from method_path), spec_markdown (declaring "
                                  "'persisted formats touched: none' or additive note), and test_code (a unittest module that fails on current code).")
                key = _learning.propose(self.AGENT_DIR, chat_id, content, source or "foreground observation", inferred_type)
                try:
                    res = code_changes.propose_code_spec(
                        home_dir,
                        self.AGENT_DIR,
                        chat_id,
                        key,
                        target_path=method_path,
                        anchor=anchor,
                        spec_markdown=spec_markdown,
                        test_code=test_code,
                        extra_allowed_paths=extra_allowed_paths,
                        cause_claim=cause,
                        explains=explains,
                    )
                except layers.ProtectedTargetError as exc:
                    return (f"Target lies in layers.PROTECTED ({exc}). Observation recorded as {key} and protected-boundary "
                            f"report written to task_state/change_specs/{key}/protected_report.md for {roster.owner()}.")
                except ValueError as exc:
                    return Failed(f"{exc} The observation is recorded as {key} (a candidate); fix spec_markdown/test_code and retry with lesson(action='propose_code', key='{key}', ...).")
                tid_note = f"; isolated engineer worktree task #{res['engineer_task_id']} started" if res.get("engineer_task_id") else ""
                return (f"Harness code lesson {key} passed Red Check against LKG (layer={res['layer']}{tid_note}). "
                        f"It builds in an isolated worktree and runs all 4 release gates first, reaching {roster.owner()} on the dashboard as `Harness release` only after 4/4 gates pass.")
            # The lesson and its edit are one record (2026-11-01: 183 candidates, 40 drafts nobody showed the owner).
            if not method_path or not (new or "").strip() or not (cause or "").strip():
                return Failed("A lesson is recorded together with its cause and its edit, in one step: cause (the decision in "
                              "the method that allowed the failure) with anchor (the passage quoted exactly from the method, "
                              "which old must then contain, plus deletes and alternatives) or silent_at (where the method says "
                              "nothing); explains (keys of the other open observations this cause accounts for); method_path "
                              "(skills/<name>/SKILL.md, skills/work-delegation/references/delegates/<agent>.json, SKILL.md for a habit, "
                              "or src/tabularium/*.py with spec_markdown + test_code), old (the exact current "
                              "text to rewrite, or empty, only where the method is silent, to add a ledger entry) and new (the "
                              "new text in the skill's own voice). Without the cause and the edit nothing is recorded.")
            try:
                resolved_layer = layers.target(self.AGENT_DIR, method_path, anchor=old or "", repo_root=home_dir)
                if resolved_layer.name == "identity_ledger":
                    misroute = layers.check_identity_ledger_misroute(self.AGENT_DIR, new, cause, repo_root=home_dir)
                    if misroute:
                        return Failed(misroute)
                else:
                    date_leak = layers.check_rule_incident_leak(new)
                    if date_leak:
                        return Failed(date_leak)
                inferred_type = _learning.task_type_for(f"{content} {method_path} {new}")
                shown = record_lesson(self.AGENT_DIR, chat_id, content, source or "foreground observation", method_path, old, new,
                                      task_type=inferred_type,
                                      cause={"claim": cause, "anchor": anchor, "silent_at": silent_at, "deletes": deletes,
                                             "alternatives": alternatives or [], "siblings": siblings or []},
                                      explains=explains or [])
            except ValueError as exc:
                return Failed(str(exc))
            return (f"Lesson registered for {roster.owner()}'s go as " + shown["key"] + ". It reaches him on the dashboard and in the "
                    "weekly message, so send it only if he asks. Nothing changes until he approves it.\n" + shown["show_owner"])
        if kind == "consolidate":
            from tabularium.memory import memory_consolidation as mc
            try:
                if old or new:
                    if state or not old:
                        return Failed("Use old and new to propose a cleanup, or state alone to manage it.")
                    n = mc.propose(self.AGENT_DIR, old, new, reason)
                    return f"Edit {n} added to the candidate only. Use state=trial to compare both versions."
                if state == "trial":
                    if not mc.status(self.AGENT_DIR):
                        return Failed("No candidate. Propose at least one edit first.")
                    (self.AGENT_DIR / "task_state" / "memory_trial_requested").touch()
                    return "Trial queued. Use state=status for results, then state=apply to request approval."
                if state == "apply":
                    if self.BACKGROUND_TASK_ID:
                        return Failed("The foreground agent must request approval for this cleanup.")
                    return mc.apply(self, chat_id)
                if state == "discard":
                    mc.discard(self.AGENT_DIR)
                    return "Memory candidate discarded."
                if state == "rebase":
                    n = mc.rebase(self.AGENT_DIR)
                    return f"Replayed {n} edit(s) on the current memory.md. Run state=trial again."
                if state not in ("", "status"):
                    return Failed("Unknown cleanup action.")
                return mc.summary(self.AGENT_DIR, include_diff=True)
            except (ValueError, OSError) as exc:
                return Failed(str(exc))
        if old or new:
            if kind or state or not (old and new):
                return Failed("An immediate correction needs both old and new, without kind or state. Use kind=consolidate for cleanup.")
            return reconcile(self.MEMORY_FILE, old, new, reason or "Corrected through remember")
        if kind == "thread":
            return self.tool_work_thread(name, state, done, pinned, owner_asked)
        if kind == "note":
            if not content.strip():
                return "A note needs content."
            return append_unique(self.MEMORY_FILE, f"- {datetime.now().strftime('%Y-%m-%d')} (unsourced note): {content.strip()}")
        if kind in ("user_preference", "user_decision", "domain_fact", "assistant_proposal", "observation", "inference"):
            try:
                self._recall.ingest_saved(chat_id)
                return record_fact(self.MEMORY_FILE, self._recall, chat_id, content, kind, source, quote, valid_from, valid_to, supersedes)
            except (ValueError, OSError) as exc:
                return "Fact not saved: " + str(exc)
        return ("remember needs kind: user_decision, user_preference, domain_fact, assistant_proposal, observation, inference (sourced), "
                "note (unsourced), or thread; or old+new for a correction.")

    def tool_work_thread(self, name: str, state: str = "", done: bool = False,
                         pinned: bool = False, owner_asked: bool = False) -> str:
        return WorkingMemory(self.AGENT_DIR).thread(name, state, done, pinned, owner_asked)

    def _load_core_memory(self) -> str:
        return current_context(self.AGENT_DIR, include_working=not self.BACKGROUND_TASK_ID, snapshot=self._exam_memory, include_rules=True)
