"""Every lesson carries its own benchmark case (2026-10-26, Alex: [quote removed]).

A correction's lesson drafts a case from its task; the agent fills the oracle and checkable points; calibration (floor:
the current skill alone, ceiling: the skill with the rule stated) refuses broken and non-discriminating cases by code;
the owner's quoted yes adds the rest to the benchmark; approved cases of one skill recombine into a reserved case
drafted by code; a trial with no chosen cases runs on the skill's own cases."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from agent_harness import put
from tabularium.learning import learning
from tabularium.learning import lesson_cases
from tabularium.learning import regression
from tabularium.learning import trials
from tabularium.records import background_runtime as rt
WORK = [{"item": "Do what the brief asks", "check": "Read the result", "critical": True}]   # judged work is born with its contract
SKILL = '---\nname: basket\nmetadata:\n  version: "1.8.5"\n---\n\nRead archives.\n'


def requirement(value, ident="value"):
    return dict(id=ident, description=f"result.txt holds {value}", check=dict(kind="text", path="result.txt", expected=value))


class LessonCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "coordinator"
        (self.root / "task_state").mkdir(parents=True)
        db = sqlite3.connect(self.root / "task_state/conversation_recall.sqlite3")
        try:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, chat TEXT, speaker TEXT, text TEXT)")
            db.execute("INSERT INTO messages VALUES (7, '1', 'user', 'yes, add that case')")
            db.execute("INSERT INTO messages VALUES (8, '1', 'assistant', 'yes, add that case')")
            db.commit()
        finally:
            db.close()
        self.skill = self.root / "skills/basket/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text(SKILL, encoding="utf-8")
        self.store = rt.TaskStore(self.root)
        env = patch.dict(os.environ)
        env.start(); self.addCleanup(env.stop)
        for name in (trials.READS_ENV, trials.TRIAL_DIR_ENV, trials.OVERRIDES_ENV):
            os.environ.pop(name, None)

    def lesson(self, rule="Save the value the owner named, nothing else", request="Save result.txt containing A."):
        task = self.store.start(1, request, "", completion_items=WORK)["id"]
        key = learning.propose(self.root, 1, rule, str(self.store.directory(task) / "checkpoint.json"), "basket_build")
        learning.propose_change(self.root, 1, key, self.skill, "", rule + ".", {"claim": "The skill says nothing about it.", "silent_at": "the rules", "alternatives": ["a", "b"]})
        return key

    def read(self, key, slot="case"):
        return learning.read(self.root, 1, key)[slot]

    def settle(self, key, slot, floor, ceiling):
        for run in self.read(key, slot)["calibration"]["runs"]:
            folder = self.store.directory(run["task"])
            (folder / "trial_output").mkdir(exist_ok=True)
            (folder / "trial_output/result.txt").write_text(floor if run["arm"] == "floor" else ceiling, encoding="utf-8")
            put(self.store, run["task"], "finished")
        lesson_cases.reconcile(self.store)
        return self.read(key, slot)

    def calibrated(self, key, slot="case"):
        lesson_cases.calibrate(self.root, 1, key, self.store, slot)
        self.assertEqual(self.settle(key, slot, "X", "A")["status"], "calibrated")
        return lesson_cases.approve(self.root, 1, key, 7, "yes, add that case", slot)

    def test_a_lesson_drafts_its_case_from_the_tasks_request_and_the_owners_rule(self):
        key = self.lesson()
        case = self.read(key)
        self.assertEqual(case["status"], "draft")
        self.assertEqual(case["request"], "Save result.txt containing A.")
        self.assertIn("nothing else", case["rule"])
        self.assertEqual(case["requirements"], [])
        self.assertIn("still need an oracle", learning.digest(self.root, 1))

    def test_the_agent_fills_the_oracle_and_points_in_benchmark_form(self):
        key = self.lesson()
        with self.assertRaises(ValueError):                              # not a benchmark check
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [dict(id="v", check=dict(kind="vibes"))])
        out = lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        self.assertEqual((out["status"], out["requirements"]), ("draft", 1))
        regression.validate_case(lesson_cases.record(key, learning.read(self.root, 1, key)))
        self.assertNotIn("still need an oracle", learning.digest(self.root, 1))

    def test_calibration_runs_both_arms_in_isolation_with_the_skill_as_it_stands(self):
        key = self.lesson()
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        out = lesson_cases.calibrate(self.root, 1, key, self.store)
        self.assertEqual(len(out["tasks"]), 2 * lesson_cases.RUNS)
        arms = {}
        for ident in out["tasks"]:
            ctx = json.loads((self.store.directory(ident) / "context.json").read_text(encoding="utf-8"))
            self.assertIs(ctx["notify_telegram"], False)
            self.assertEqual(ctx["trial"]["calibration"], "case")
            arms[ctx["trial"]["arm"]] = self.store.get(ident)["request"]
        self.assertNotIn("Rule to apply", arms["floor"])
        self.assertIn("Rule to apply, stated by the owner: Save the value", arms["ceiling"])
        self.assertEqual(Path(json.loads((self.store.directory(out["tasks"][0]) / "context.json").read_text(encoding="utf-8"))["trial"]["skill"]).read_text(encoding="utf-8"), SKILL)
        with self.assertRaises(ValueError):
            lesson_cases.calibrate(self.root, 1, key, self.store)     # already running

    def test_calibration_refuses_broken_and_non_discriminating_cases_and_keeps_the_rest(self):
        for floor, ceiling, status, reason in (("A", "A", "rejected", "not discriminating"),
                                               ("X", "X", "rejected", "broken"),
                                               ("X", "A", "calibrated", "makes the difference")):
            key = self.lesson(rule=f"Rule for {floor}{ceiling}")
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
            lesson_cases.calibrate(self.root, 1, key, self.store)
            case = self.settle(key, "case", floor, ceiling)
            self.assertEqual(case["status"], status, (floor, ceiling))
            self.assertIn(reason, case["calibration"]["verdict"])
            self.assertTrue((Path(case["calibration"]["folder"]) / "evidence.json").exists())
        digest = learning.digest(self.root, 1)
        self.assertIn("CASE? ", digest)
        self.assertIn("refused: broken", digest)

    def test_a_judgment_requirement_is_graded_by_the_judge_and_a_silent_judge_is_not_a_broken_case(self):
        judged = [dict(id="tone", description="The reply reads as the owner's own words", check=dict(kind="judgment", rubric="Met only if no phrase is the assistant's own."))]

        def run(judge, passes=1):
            key = self.lesson(rule=f"Rule {len(seen)} {judge.__name__}")
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner's wording", judged)
            lesson_cases.calibrate(self.root, 1, key, self.store)
            for r in self.read(key)["calibration"]["runs"]:
                (self.store.directory(r["task"]) / "result.txt").write_text(r["arm"], encoding="utf-8")
                put(self.store, r["task"], "finished")
            with patch.object(regression, "api_judge", judge):
                for n in range(passes):
                    lesson_cases.reconcile(self.store, now=1000 + n * (regression.GRADE_RETRY + 1))
            return self.read(key)
        seen = []

        def answers(prompt, schema):
            seen.append(prompt)
            met = json.loads(prompt)["candidate"] == "ceiling"
            return json.dumps({"items": [{"id": "tone", "met": met, "reason": "read"}]})

        def silent(prompt, schema):
            raise TimeoutError("no answer")
        case = run(answers)
        self.assertEqual(case["status"], "calibrated", case["calibration"]["verdict"])
        self.assertEqual(len(seen), 2 * lesson_cases.RUNS)
        case = run(silent)                                    # one silent grading settles nothing: it is tried again
        self.assertEqual(case["status"], "calibrating")
        self.assertEqual(case["calibration"]["grading"]["attempts"], 1)
        case = run(silent, passes=regression.GRADE_ATTEMPTS)
        self.assertEqual(case["status"], "rejected")
        self.assertIn("not graded", case["calibration"]["verdict"])
        self.assertNotIn("broken", case["calibration"]["verdict"])

    def test_a_judge_that_answers_on_the_second_grading_calibrates_the_case(self):
        """2026-11-30: the judge's answer was cut off at its output limit, the calibration was recorded as refused,
        and the edit the owner had approved went back to his list unchanged, each time he approved it. The runs are
        saved; a grading the judge did not complete is repeated, and the first complete one is the verdict."""
        judged = [dict(id="tone", description="The reply reads as the owner's own words", check=dict(kind="judgment", rubric="Met only if no phrase is the assistant's own."))]
        key = self.lesson(rule="Rule cut off")
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner's wording", judged)
        lesson_cases.calibrate(self.root, 1, key, self.store)
        for r in self.read(key)["calibration"]["runs"]:
            (self.store.directory(r["task"]) / "result.txt").write_text(r["arm"], encoding="utf-8")
            put(self.store, r["task"], "finished")
        calls = []

        def judge(prompt, schema):
            calls.append(prompt)
            if len(calls) <= 2 * lesson_cases.RUNS:
                return '{"items": [{"id": "tone", "met": true, "reason": "the reply uses'      # cut off mid-string
            return json.dumps({"items": [{"id": "tone", "met": json.loads(prompt)["candidate"] == "ceiling", "reason": "read"}]})
        with patch.object(regression, "api_judge", judge):
            lesson_cases.reconcile(self.store, now=1000)
            self.assertEqual(self.read(key)["status"], "calibrating")
            lesson_cases.reconcile(self.store, now=1001)                       # too soon: no second call yet
            self.assertEqual(len(calls), 2 * lesson_cases.RUNS)
            lesson_cases.reconcile(self.store, now=1000 + regression.GRADE_RETRY + 1)
        self.assertEqual(self.read(key)["status"], "calibrated", self.read(key)["calibration"].get("verdict"))

    def test_calibration_is_a_band_over_repeated_runs_not_one_flaky_pair(self):
        """2026-11-02 (GDPevo): one pass without the rule, or one failure with it, no longer decides the case."""
        def settle_runs(key, floor_outputs, ceiling_outputs):
            runs = self.read(key)["calibration"]["runs"]
            outputs = {"floor": list(floor_outputs), "ceiling": list(ceiling_outputs)}
            for run in runs:
                folder = self.store.directory(run["task"]); (folder / "trial_output").mkdir(exist_ok=True)
                (folder / "trial_output/result.txt").write_text(outputs[run["arm"]].pop(0), encoding="utf-8")
                put(self.store, run["task"], "finished")
            lesson_cases.reconcile(self.store)
            return self.read(key)
        for floor, ceiling, status, reason in ((["X", "A", "X"], ["A", "A", "A"], "calibrated", "1 of 3 passed without it, 3 of 3 with it"),
                                               (["A", "A", "X"], ["A", "A", "A"], "rejected", "already passes 2 of 3"),
                                               (["X", "X", "X"], ["A", "X", "X"], "rejected", "only 1 of 3 runs passed")):
            key = self.lesson(rule=f"Rule for {''.join(floor)}{''.join(ceiling)}")
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
            lesson_cases.calibrate(self.root, 1, key, self.store)
            case = settle_runs(key, floor, ceiling)
            self.assertEqual(case["status"], status, (floor, ceiling))
            self.assertIn(reason, case["calibration"]["verdict"])

    def test_a_foreground_lesson_takes_its_request_from_owners_message_and_its_rule_from_the_edit(self):
        """2026-11-02: a lesson from a conversation had an empty request, and its rule was the failure sentence."""
        db = sqlite3.connect(self.root / "task_state/conversation_recall.sqlite3")
        try:
            db.execute("INSERT INTO messages VALUES (9, '1', 'user', '[2026-11-02 Monday 09:00] Build me the Q4 basket workbook')")
            db.commit()
        finally:
            db.close()
        key = learning.record(self.root, 1, "I built the workbook before the membership was frozen", "message:9",
                              self.skill, "", "Freeze the membership before building the workbook.",
                              cause={"claim": "The skill says nothing about when the membership is fixed.", "silent_at": "the rules", "alternatives": ["a", "b"]})["key"]
        case = self.read(key)
        self.assertEqual(case["request"], "Build me the Q4 basket workbook")
        self.assertEqual(case["rule"], "Freeze the membership before building the workbook.")

    def test_a_crashed_arm_is_a_failed_run_and_the_case_is_refused_not_retried(self):
        key = self.lesson()
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        lesson_cases.calibrate(self.root, 1, key, self.store)
        runs = self.read(key)["calibration"]["runs"]
        for run in runs:
            folder = self.store.directory(run["task"]); (folder / "trial_output").mkdir(exist_ok=True)
            (folder / "trial_output/result.txt").write_text("A", encoding="utf-8")
            put(self.store, run["task"], "interrupted" if run["arm"] == "ceiling" else "finished", "Worker error: test")
        lesson_cases.reconcile(self.store)
        self.assertEqual(self.read(key)["status"], "rejected")
        self.assertIn("broken", self.read(key)["calibration"]["verdict"])

    def test_the_owners_words_add_a_calibrated_case_to_the_benchmark_frozen(self):
        key = self.lesson()
        with self.assertRaises(ValueError):
            lesson_cases.approve(self.root, 1, key, 7, "yes, add that case")               # not calibrated
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        lesson_cases.calibrate(self.root, 1, key, self.store)
        self.settle(key, "case", "X", "A")
        with self.assertRaises(ValueError):
            lesson_cases.approve(self.root, 1, key, 8, "yes, add that case")               # the assistant's words
        with self.assertRaises(ValueError):
            lesson_cases.approve(self.root, 1, key, 7, "words he never said")
        out = lesson_cases.approve(self.root, 1, key, 7, "yes, add that case")
        self.assertEqual((out["status"], out["benchmark_cases"]), ("approved", 1))
        ids = [c["id"] for c in regression.load_cases(self.root)]
        self.assertIn(key + "-case", ids)
        self.assertIn("invoice-v1", ids)                                                  # the shared benchmark stays
        case = next(c for c in regression.load_cases(self.root) if c["id"] == key + "-case")
        self.assertEqual(case["oracle"]["reviewed_by"], "owner message 7")
        self.assertEqual(case["split"], "development")
        with self.assertRaises(ValueError):
            lesson_cases.fill(self.root, 1, key, "case", None, "changed", [requirement("B")])   # frozen

    def test_recombination_drafts_a_reserved_case_by_code_and_the_trial_uses_the_skills_cases(self):
        a = self.lesson(rule="Keep the owner's value", request="Save result.txt containing A.")
        b = self.lesson(rule="Never add a trailing note", request="Save result.txt containing A and nothing after it.")
        other = self.store.start(1, "Save result.txt containing Z.", "", completion_items=WORK)["id"]
        c = learning.propose(self.root, 1, "A lesson of another skill", str(self.store.directory(other) / "checkpoint.json"), "other")
        with self.assertRaises(ValueError):
            lesson_cases.recombine(self.root, 1, a, [b])                                   # not approved yet
        for key in (a, b):
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
            self.calibrated(key)
        with self.assertRaises(ValueError):
            lesson_cases.recombine(self.root, 1, a, [c])                                   # another skill (no proposal)
        out = lesson_cases.recombine(self.root, 1, a, [b])
        self.assertEqual(out["slot"], "reserved")
        self.assertIn("Save result.txt containing A.\n\nAlso: Never add a trailing note.", out["request"])
        reserved = self.read(a, "reserved")
        self.assertEqual(reserved["split"], "reserved")
        self.assertEqual([r["id"] for r in reserved["requirements"]], ["value", "r2-value"])   # same path, so portable
        self.assertEqual(reserved["from"], [a, b])
        self.calibrated(a, "reserved")
        ids = [c["id"] for c in regression.load_cases(self.root)]
        self.assertIn(a + "-reserved", ids)
        spec = lesson_cases.default_spec(self.root, 1, a, dict(repetitions=1))
        self.assertEqual(spec["development_cases"], sorted([a + "-case", b + "-case"]))
        self.assertEqual(spec["heldout_cases"], [a + "-reserved"])
        chosen = dict(development_cases=["invoice-v1"], heldout_cases=[b + "-case"])
        self.assertEqual(lesson_cases.default_spec(self.root, 1, a, chosen), chosen)        # explicit choice stands
        started = trials.start(self.root, 1, a, dict(repetitions=1, max_steps=5), self.store)
        record = learning.read(self.root, 1, a)["trial"]
        self.assertEqual(record["splits"], {a + "-case": "development", b + "-case": "development", a + "-reserved": "heldout"})
        self.assertEqual(len(started["tasks"]), 6)
        # a second wording is tried on the same cases: the reserved one this lesson has now run is development
        again = lesson_cases.default_spec(self.root, 1, a, {})
        self.assertEqual((again["development_cases"], again["heldout_cases"]), (sorted([a + "-case", b + "-case", a + "-reserved"]), []))
        self.assertEqual(lesson_cases.default_spec(self.root, 1, b, {})["heldout_cases"], [a + "-reserved"])   # unseen by the other lesson

    def approved_by_the_owner(self, key):
        """The state the owner's Apply leaves while the case is prepared: his words kept, the edit off his list."""
        go = {"source_id": 7, "quote": "yes, add that case", "at": 1.0}
        learning._update(self.root, 1, key, lambda d: d.update(auto_apply=dict(go), case_requested={"source": "message:7", "quote": go["quote"], "at": 1.0}))

    def refused_for_a_check_the_rule_does_not_decide(self):
        """A case of two checks, calibrated on the owner's go: the rule decides one (result.txt holds A); the other
        (extra.txt, which no run writes) is about something else, so it is missed with the rule stated too."""
        key = self.lesson(rule=f"Rule {len(self.store.status(1))}")
        extra = dict(id="extra", description="extra.txt holds the write-up", check=dict(kind="text", path="extra.txt", expected="Z"))
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A"), extra])
        self.approved_by_the_owner(key)
        lesson_cases.calibrate(self.root, 1, key, self.store)
        return key, self.settle(key, "case", "X", "A")

    def test_a_refused_case_goes_back_to_its_author_with_what_each_check_showed(self):
        """2026-11-30: three of four cases the coordinator wrote were refused because they carried checks the rule
        does not decide (the quality of the write-up; an insight from the incident the rule does not state). The
        refusal said only "1 of 3 runs passed", the agent was never asked to mend its case, and the owner met the
        same proposal again each time he approved it."""
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        self.assertEqual(case["status"], "rejected")
        self.assertIn("extra: met in 0 of 3 runs with the rule stated", case["calibration"]["verdict"])
        self.assertNotIn("value:", case["calibration"]["verdict"])                 # the check the rule decides is not blamed
        self.assertEqual(case["calibration"]["requirements"]["value"], {"floor": 0, "ceiling": 3, "of": [3, 3], "said": ""})
        self.assertEqual((case["revisions"], learning.read(self.root, 1, key).get("go_blocked")), (1, None))
        task = self.store.get(case["repair_task"])
        self.assertTrue(task["request"].startswith(f"[Skill trial case repair {key}]"))
        self.assertIn("- extra (extra.txt holds the write-up): 0 of 3 without, 0 of 3 with.", task["request"])
        self.assertIn("- value (result.txt holds A): 0 of 3 without, 3 of 3 with.", task["request"])
        self.assertNotIn(key, [p["key"] for p in learning.proposals(self.root, 1)])    # being mended: not his to deal with
        # the author takes the stray check out and calibrates again: the case is kept and the owner's go carries on
        with patch.object(regression, "api_judge", self.judge_of_removals(corrected=())):
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        self.assertEqual([r["id"] for r in self.read(key)["taken_out"]], ["extra"])
        lesson_cases.calibrate(self.root, 1, key, self.store)
        put(self.store, task["id"], "finished")
        self.assertIn(self.settle(key, "case", "X", "A")["status"], ("calibrated", "approved"))
        self.assertNotIn("repair_task", self.read(key))

    def test_a_reworded_edit_is_calibrated_in_its_new_words(self):
        key = self.lesson(rule="Save the value the owner named")
        lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        self.assertIn("Save the value the owner named", lesson_cases.record(key, learning.read(self.root, 1, key))["rule"])
        learning.propose_change(self.root, 1, key, self.skill, "", "Save exactly the letter he named, in result.txt.",
                                {"claim": "The skill says nothing about it.", "silent_at": "the rules", "alternatives": ["a", "b"]})
        lesson_cases.calibrate(self.root, 1, key, self.store)
        told = [self.store.get(r["task"])["request"] for r in self.read(key)["calibration"]["runs"] if r["arm"] == "ceiling"]
        self.assertTrue(all("Save exactly the letter he named" in request for request in told), told[0])
        self.assertFalse(any("Save the value the owner named" in request for request in told))
        self.assertEqual(self.read(key)["rule"], "Save exactly the letter he named, in result.txt.")

    def judge_of_removals(self, corrected):
        """A judge of removed checks that says the named ids ask for what the owner corrected."""
        def judge(prompt, schema):
            asked = json.loads(prompt)
            self.assertIn("what_went_wrong_and_what_the_owner_said", asked)
            return json.dumps({"items": [{"id": c["id"], "corrected": c["id"] in corrected, "reason": "it is the defect he named"} for c in asked["checks_being_removed"]]})
        return judge

    def test_a_mending_may_not_take_out_the_check_for_what_the_owner_corrected(self):
        """2026-11-30: handed back a refused case about reviewing a spec, the author classed the two checks for the
        defects the owner had named as "not decided by the rule" and removed them; the case then calibrated and the
        edit would have been applied as proven. Whether a check is the owner's correction is not the author's call."""
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        with patch.object(regression, "api_judge", self.judge_of_removals(corrected=("extra",))):
            with self.assertRaisesRegex(ValueError, "extra asks for what .* corrected .*reword the edit"):
                lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        self.assertEqual([r["id"] for r in self.read(key)["requirements"]], ["value", "extra"])      # the case is as it was
        self.assertNotIn("taken_out", self.read(key))
        with patch.object(regression, "api_judge", side_effect=TimeoutError("no answer")):           # no verdict, no removal
            with self.assertRaises(TimeoutError):
                lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        self.assertEqual(len(self.read(key)["requirements"]), 2)

    def test_what_a_mending_took_out_is_shown_with_the_edit(self):
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        with patch.object(regression, "api_judge", self.judge_of_removals(corrected=())):
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A")])
        learning._update(self.root, 1, key, lambda d: (d.pop("case_requested", None), d.pop("auto_apply", None)))
        shown = next(p for p in learning.proposals(self.root, 1) if p["key"] == key)["shown"]
        self.assertIn("TAKEN OUT OF THE TRIAL CASE WHEN IT WAS MENDED: extra (extra.txt holds the write-up)", shown)

    def test_a_mending_that_ends_without_a_case_returns_the_edit_with_the_authors_finding(self):
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        task = case["repair_task"]
        (self.store.directory(task) / "result.txt").write_text("The check is what the owner corrected; the wording does not produce it. Proposed: name the file.", encoding="utf-8")
        put(self.store, task, "finished")
        lesson_cases.reconcile(self.store)
        lesson = learning.read(self.root, 1, key)
        self.assertIn("the wording does not produce it", lesson["go_blocked"]["reason"])
        self.assertEqual(lesson["go_blocked"]["quote"], "yes, add that case")          # his go is kept with the reason
        self.assertNotIn("auto_apply", lesson)
        shown = next(p for p in learning.proposals(self.root, 1) if p["key"] == key)
        self.assertTrue(shown["blocked"])
        self.assertIn("the wording does not produce it", shown["shown"])
        # the card says in one sentence why it is back and what each answer does now
        self.assertTrue(shown["returned"].startswith("Back without a trial: Case calibration refused"))
        self.assertIn("Apply, no trial adopts it as written", shown["returned"])
        self.assertFalse(shown["tried"])

    def test_a_mending_paused_for_a_release_has_not_ended(self):
        """2026-12-06: a release paused the mending task; "pausing" was not on the reader's own list of live
        statuses, so the edit went back to the owner's list with the interrupted worker's words as its finding."""
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        task = case["repair_task"]
        (self.store.directory(task) / "result.txt").write_text("I didn't finish: my tools stopped responding.", encoding="utf-8")
        for status in ("pausing", "queued", "waiting_on_delegate"):         # paused, waiting for the new build, parked
            put(self.store, task, status)
            lesson_cases.reconcile(self.store)
            lesson = learning.read(self.root, 1, key)
            self.assertEqual((lesson.get("go_blocked"), lesson["case"].get("repair_task"), "auto_apply" in lesson), (None, task, True), status)
            self.assertNotIn(key, [p["key"] for p in learning.proposals(self.root, 1)], status)

    def test_a_case_is_mended_a_bounded_number_of_times(self):
        key, case = self.refused_for_a_check_the_rule_does_not_decide()
        for revision in range(1, lesson_cases.CASE_REPAIRS + 1):
            self.assertEqual(self.read(key)["revisions"], revision)
            put(self.store, self.read(key)["repair_task"], "finished")
            extra = dict(id="extra", description="extra.txt holds the write-up", check=dict(kind="text", path="extra.txt", expected="Z"))
            lesson_cases.fill(self.root, 1, key, "case", None, "Owner named A", [requirement("A"), extra])   # mended badly: nothing removed
            lesson_cases.calibrate(self.root, 1, key, self.store)
            self.settle(key, "case", "X", "A")
        lesson = learning.read(self.root, 1, key)
        self.assertEqual(lesson["case"]["revisions"], lesson_cases.CASE_REPAIRS)       # no third task
        self.assertIn("extra: met in 0 of 3 runs with the rule stated", lesson["go_blocked"]["reason"])
        self.assertEqual(lesson["go_blocked"]["quote"], "yes, add that case")

    def test_the_monitor_grades_calibrations_beside_trials(self):
        src = Path(rt.__file__).read_text(encoding="utf-8")
        self.assertIn("lesson_cases.reconcile(self)", src)


if __name__ == "__main__":
    unittest.main()
