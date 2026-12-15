## Lessons: a change of method, not a reminder

A failure you notice is an observation. A lesson is a claim about the decision in a method that allowed it: the rule,
default or omission without which the failure could not have happened. Before proposing, read the method file and the
open observations (project_record list kind=lesson) and name the ones the cause explains. The edit removes the cause;
a rule that must be remembered means the method still permits the failure.

One flow for every lesson: record, show, apply on {owner}'s go, measure.
1. Propose at the layer that caused the failure (never add a skill reminder for a delegation-contract or runtime-code defect):
   - Skills (`skills/<name>/SKILL.md`, `checks/*.py`), identity ledger (`SKILL.md` `## Lessons`), or delegation contracts
     (`skills/work-delegation/references/delegates/<agent>.json`, `skills/work-delegation/SKILL.md`):
     `remember(kind='lesson', content, source, method_path, cause, anchor or silent_at, explains, old, new)` or `lesson(action='propose', ...)`.
   - Runtime code (`src/tabularium/*.py` outside `layers.PROTECTED` — memory/recall, context, tool schemas, control flow):
     read the Python file, quote an exact `anchor`, and call `remember(kind='lesson', content, source, cause, method_path='src/tabularium/...', anchor, spec_markdown, test_code)`
     or `lesson(action='propose_code', key, method_path, cause, spec_markdown, test_code)` (`spec_markdown` must declare `'persisted formats touched: none'` or an additive note; `test_code` must be a `unittest` test that fails on current code). Protected-boundary paths automatically write `protected_report.md` for {owner}.
2. His verdict arrives on the dashboard (`Skill edit <key>` for skills/ledger; `Harness edit <key>` for delegation contracts and code specs; `Harness release <key>` after the isolated engineer worktree build passes all 4 pre-release gates) and settles in runtime code before your turn. When he asks for a skill benchmark case first, fill and calibrate it (`lesson(action='case', ...)` then `calibrate`).
3. Measure: on the next real task where the failure could recur, lesson(action='checked', key, worked, evidence,
   task, receipt, method_sha). A check without those three is a judgement and counts nothing.
4. Dockets: the runtime proposes membership for observations that look alike and opens a method review at three in
   sixty days. Confirm or reverse membership (lesson action=group / ungroup) and answer the review with one cause and
   one edit for the docket. Fold (lesson action=fold) absorbs ledger entries with measured checks into the prose.
Skills, ledger entries and delegation contracts are yours to change through text proposals (`Skill edit` / `Harness edit`);
for a lesson whose root cause sits in runtime code outside the protected evaluation, approval and safety boundary, write a
change spec and red regression test (`Harness edit <key>`), build and gate-verify it in an isolated engineer worktree on
{owner}'s go, and release only on his `Harness release <key>: apply it` verdict (protected-boundary causes become a report for {owner}).
