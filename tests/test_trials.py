"""Independent evidence, isolation and real worker lifecycle for lesson screening."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from agent_harness import put, make_agent, AGENTS
from tabularium.learning import learning
from tabularium.learning import trials
from tabularium.learning import regression
from tabularium.core import session_lifecycle
from tabularium.core.outcome import Refused
from tabularium.records import background_runtime as rt
SKILL = '---\nname: basket\nmetadata:\n  version: "1.8.5"\n---\n\nRead archives.\n'

def cases():
    return [dict(id=name, version=1, request=f'Save result.txt containing {value}.',
                 oracle=dict(basis=f'Explicit requested value {value}', reviewed_by='test author'),
                 requirements=[dict(id='value', check=dict(kind='text', path='result.txt', expected=value))])
            for name, value in [('dev', 'A'), ('held', 'B')]]


class Trials(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / 'coordinator'
        (self.root / 'task_state').mkdir(parents=True)
        db = sqlite3.connect(self.root / 'task_state/conversation_recall.sqlite3')
        try:
            db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, chat TEXT, speaker TEXT, text TEXT)')
            db.execute("INSERT INTO messages VALUES (7, '1', 'user', 'ok, approve it')")
            db.commit()
        finally:
            db.close()
        self.skill = self.root / 'skills/basket/SKILL.md'
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text(SKILL, encoding='utf-8')
        self.key = learning.propose(self.root, 1, 'Freeze membership', 'message:7', 'basket_build')
        self.propose()
        self.store = rt.TaskStore(self.root)
        self.spec = dict(development_cases=['dev'], heldout_cases=['held'], repetitions=2, max_steps=12)
        self.corpus = cases()
        mock = patch.object(regression, 'load_cases', return_value=self.corpus)
        mock.start(); self.addCleanup(mock.stop)
        env = patch.dict(os.environ)
        env.start(); self.addCleanup(env.stop)
        for name in (trials.READS_ENV, trials.TRIAL_DIR_ENV, trials.OVERRIDES_ENV):
            os.environ.pop(name, None)

    def propose(self, text='Freeze membership.'):
        learning.propose_change(self.root, 1, self.key, self.skill, '', text, {'claim': 'The skill says nothing about it.', 'silent_at': 'the rules'})

    def start(self):
        return trials.start(self.root, 1, self.key, self.spec, self.store)

    def record(self):
        return learning.read(self.root, 1, self.key)['trial']

    def ctx(self, ident):
        return json.loads((self.store.directory(ident) / 'context.json').read_text(encoding='utf-8'))

    def settle(self, crash=False, new_wording_works=True, wrote=None):
        for i, run in enumerate(self.record()['runs']):
            folder = self.store.directory(run['task'])
            out = folder / 'trial_output'
            out.mkdir(exist_ok=True)
            right = 'A' if run['case'] == 'dev' else 'B'
            text = wrote(run) if wrote else right if new_wording_works or run['arm'] == 'baseline' else 'WRONG'
            (out / 'result.txt').write_text(text, encoding='utf-8')
            (folder / 'result.txt').write_text('Claim: everything passed.', encoding='utf-8')
            put(self.store, run['task'], 'interrupted' if crash and i == 0 else 'finished', 'Worker error: test')

    def test_reproposal_invalidates_completed_trial(self):
        learning.set_trial(self.root, 1, self.key, {'done': True})
        self.propose('A different rule.')
        self.assertNotIn('trial', learning.read(self.root, 1, self.key))
        self.assertRaisesRegex(ValueError, 'Run the trial first', learning.approve, self.root, 1, self.key, 7, 'ok, approve it')

    def test_candidate_is_exactly_the_applied_ledger_edit(self):
        p = learning.read(self.root, 1, self.key)['proposal']
        self.assertEqual(learning.render_change(SKILL, self.key, p), learning._bump_version(learning.add_entry(SKILL, self.key, p['new_text'], p['at'])))
        self.start(); self.settle()
        trials.reconcile(self.store, lambda *a: True)
        tested = Path(self.record()['folder'], 'variant.md').read_text(encoding='utf-8')
        learning.approve(self.root, 1, self.key, 7, 'ok, approve it')
        self.assertEqual(self.skill.read_text(encoding='utf-8'), tested)

    def test_trial_tools_cannot_escape_through_shell_or_search(self):
        runtime = NS(_all_tools=lambda p: [{'name': n} for n in ('read_file', 'write_file', 'execute_command', 'web_search', 'task_checkpoint')])
        trials.scope(runtime, {'trial': {'max_steps': 12}})
        self.assertEqual(runtime._tool_scope, {'read_file', 'write_file'})

    def test_freezes_both_arms_and_hides_oracles_before_launch(self):
        self.start()
        self.assertEqual(len(self.record()['runs']), 8)
        for run in self.record()['runs']:
            ctx = self.ctx(run['task'])
            self.assertFalse(ctx['notify_telegram'])
            self.assertNotIn('requirements', ctx)
            self.assertNotIn('oracle', ctx)
            self.assertTrue(Path(ctx['trial']['skill']).is_file())
        self.assertEqual(self.skill.read_text(encoding='utf-8'), SKILL)
        self.skill.write_text('Live changed', encoding='utf-8')
        baseline = Path(self.record()['folder'], 'baseline.md')
        self.assertEqual(baseline.read_text(encoding='utf-8'), SKILL)

    def test_inputs_must_be_disjoint_and_reviewed(self):
        self.spec['heldout_cases'] = ['dev']
        self.assertRaisesRegex(ValueError, 'disjoint', self.start)
        self.spec['heldout_cases'] = ['unreviewed']
        self.assertRaisesRegex(ValueError, 'reviewed', self.start)

    def test_exposed_case_cannot_be_relabelled_as_heldout(self):
        self.start(); self.settle()
        trials.reconcile(self.store, lambda *a: True)
        self.propose('Another candidate.')
        self.corpus[1]['id'] = 'renamed'
        self.spec['heldout_cases'] = ['renamed']
        self.assertRaisesRegex(ValueError, 'exposed', self.start)

    def test_crash_is_a_failed_attempt_not_silently_retried(self):
        self.start(); self.settle(crash=True)
        self.store.retry_interrupted()
        notices = []
        trials.reconcile(self.store, lambda c, t: notices.append(t))
        trials.reconcile(self.store, lambda c, t: notices.append(t))
        self.assertEqual(len(notices), 1)
        first = self.record()['outcomes'][0]
        self.assertFalse(first['grade']['passed'])
        self.assertEqual(first['status'], 'interrupted')
        self.assertIn('could not be measured', notices[0])

    def test_not_graded_until_every_run_settles_and_delivery_retries(self):
        self.start()
        trials.reconcile(self.store, lambda *a: self.fail('Premature delivery'))
        self.assertFalse(self.record()['done'])
        self.settle()
        self.assertRaises(OSError, trials.reconcile, self.store, lambda *a: False)
        self.assertTrue(self.record()['done'])
        self.assertNotIn('notified', self.record())
        trials.reconcile(self.store, lambda *a: True)
        self.assertTrue(self.record()['notified'])
        # back on his list, the edit says why in one sentence and what his answer does now (2026-11-30: a returned
        # edit looked exactly as it had before his go)
        card = self.card()
        self.assertTrue(card['tried'] and card['passed'])
        self.assertEqual(card['badge'], 'trial passed')
        self.assertEqual(card['returned'], "Its trial passed: with the new wording 4 of 4 runs met every check, with the current "
                                           "wording 4 of 4. Apply adopts it; Drop discards it.")

    def card(self):
        return next((p for p in learning.proposals(self.root, 1) if p['key'] == self.key), None)

    def fail_on_his_go(self):
        """He said apply; the trial his go started ran and the new wording did not pass."""
        learning._update(self.root, 1, self.key, lambda d: d.update(auto_apply={'source_id': 7, 'quote': 'ok, approve it', 'at': 1}))
        self.start(); self.settle(new_wording_works=False)
        notices = []
        trials.reconcile(self.store, lambda c, t: notices.append(t))
        return notices

    def test_a_wording_that_fails_his_trial_comes_back_as_a_different_wording(self):
        """2026-12-01, the owner: [quote removed] The same wording used to return, to be adopted as failed or dropped."""
        notices = self.fail_on_his_go()
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].startswith(f"Skill edit {self.key} FAILED its trial and was not applied: with the new wording 0 of 4 "
                                              "runs met every check, with the current wording 4 of 4. Its author is writing a different wording"))
        self.assertEqual(self.skill.read_text(encoding='utf-8'), SKILL)                    # nothing applied
        lesson = learning.read(self.root, 1, self.key)
        task = self.store.get(lesson['revision']['task'])
        self.assertIn('Freeze membership.', task['request'])                              # the wording that failed
        self.assertIn('dev / value', task['request'])                                     # and what each check showed
        self.assertIn('0 of 2 with your wording', task['request'])
        self.assertIsNone(self.card())                                                    # off his list while its author works
        trials.reconcile(self.store, lambda *a: self.fail('nothing more is sent'))
        self.assertIsNone(self.card())
        # its author proposes a different wording and the task ends: back on his list, said to be the second
        self.propose('Freeze membership at the rebalance date.')
        put(self.store, task['id'], 'finished')
        trials.reconcile(self.store, lambda *a: self.fail('nothing more is sent'))
        card = self.card()
        self.assertEqual(card['badge'], 'failed trial, new wording')
        self.assertTrue(card['returned'].startswith("The wording you approved failed its trial (with the new wording 0 of 4 runs met every "
                                                    "check, with the current wording 4 of 4) and was not applied. This is a different wording"))
        self.assertIn('It has not been tried yet: Apply runs its trial', card['returned'])
        self.assertFalse(card['tried'])
        self.assertIn('ADD AT THE END:\nFreeze membership at the rebalance date.', card['shown'])
        self.assertIn('WHICH FAILED ITS TRIAL', card['shown'])
        self.assertTrue(card['shown'].rstrip().endswith('Freeze membership.'))            # the first wording, beside the second
        # the second wording is tried by its author: the card carries both results
        self.spec = dict(development_cases=['dev', 'held'], heldout_cases=[], repetitions=2, max_steps=12)
        self.start(); self.settle()
        trials.reconcile(self.store, lambda *a: True)
        card = self.card()
        self.assertIn('Its own trial passed: with the new wording 4 of 4', card['returned'])
        self.assertTrue(card['passed'])
        self.assertNotIn('task', learning.read(self.root, 1, self.key)['revision'])       # an agent's own trial starts no further round

    def test_the_notice_is_sentences_for_the_owner_not_the_evidence_file(self):
        """2026-12-08, the owner, at a notice of forty lines of token counts and file paths: [quote removed] The message was the run-by-run evidence file with one sentence on top."""
        failed = self.fail_on_his_go()[0]
        self.propose('Freeze membership at the rebalance date.')
        learning._update(self.root, 1, self.key, lambda d: (d.pop('revision', None), d.update(auto_apply={'source_id': 7, 'quote': 'ok, approve it', 'at': 1})))
        self.spec = dict(development_cases=['dev', 'held'], heldout_cases=[], repetitions=2, max_steps=12)
        self.start(); self.settle()
        applied = []
        trials.reconcile(self.store, lambda c, t: applied.append(t))
        self.assertTrue(applied[0].startswith(f"Skill edit {self.key} passed its trial and was applied to SKILL.md: with the new wording 4 of 4"))
        for text, wording in ((failed, 'Freeze membership.'), (applied[0], 'Freeze membership at the rebalance date.')):
            self.assertIn('The edit: ' + wording, text)                                    # what was tried, in its words
            for evidence in ('input=', 'cached=', 'Output:', 'quality=', 'paired screening', 'Allowance', 'task_state'):
                self.assertNotIn(evidence, text)
            self.assertLess(len(text), 700)
        self.assertIn('quality=', Path(self.record()['report']).read_text(encoding='utf-8'))   # the evidence is still kept

    def test_the_card_shows_the_result_by_test_and_check_in_words(self):
        """2026-12-08, the owner, at the evidence file on the edit's card: [quote removed]."""
        """Then, at counts per test: "the user knows what is the expected outcome, what is the benchmark, what are the
        outcomes of each trial, what would count as good outcome, what is the verdict"."""
        other = learning.propose(self.root, 1, 'Keep the archive', 'message:7', 'basket_build')
        self.corpus[0].update(rule='- **Keep the archive.** Never delete it.', lesson_from=[other])
        self.corpus[0]['requirements'][0]['description'] = 'The saved value is the one asked for.'
        record = self.own_and_another(lambda own, new: 'C' if own and new else 'WRONG')
        card = self.card()
        self.assertEqual(card['trial'], dict(
            verdict='passed', runs=2, evidence=record['report'],
            headline="With the new wording, each of the 2 runs met every check of the edit's own test, and none of the skill's 1 other test did worse.",
            pass_means="with the new wording, each of the 2 runs must meet every check of the edit's own test, and no other test of this skill may do worse than with the current wording.",
            own=[dict(id=f'{self.key}-case', own=True, name=f'{self.key}-case', task='Save result.txt containing C',
                      checks=[dict(name='value', current=[False, False], new=[True, True])],
                      score='Checks met with the current wording: 0 of 1 checks in run 1, 0 of 1 checks in run 2. '
                            'With the new wording: 1 of 1 checks in run 1, 1 of 1 checks in run 2.')],
            others=[dict(id='dev', own=False, name='Keep the archive. Never delete it', task='Save result.txt containing A',
                         checks=[dict(name='The saved value is the one asked for', current=[False, False], new=[False, False])],
                         score='Checks met with the current wording: 0 of 1 checks in run 1, 0 of 1 checks in run 2. '
                               'With the new wording: 0 of 1 checks in run 1, 0 of 1 checks in run 2.',
                         outcome='same', note='the new wording did as well as the current one; the edit this test was written for is not applied yet')]))
        for evidence in ('input=', 'cached=', 'quality=', 'paired screening', 'Allowance', 'TRIAL DONE'):   # the evidence file is not the card
            self.assertNotIn(evidence, card['shown'])

    def test_a_run_the_judge_gave_no_verdict_on_is_not_a_run_the_wording_failed(self):
        """2026-12-24, the owner, at a card headed "not measured" with one line reading "WORSE ... fails with both
        wordings": "The wording has more ticks, why does it still say worse?" The other test had been judged once
        in four runs (the current wording, 3 of 4 checks); the three unjudged runs counted as scores of zero."""
        def run(case, arm, attempt, marks):
            items = [dict(id=f'R{n}', status={True: 'passed', False: 'failed', None: 'unverified'}[m],
                          reason='Judge unverified: ValueError' if m is None else 'read') for n, m in enumerate(marks, 1)]
            return dict(case=case, arm=arm, attempt=attempt, status='finished',
                        grade=dict(passed=all(m is True for m in marks), quality=sum(m is True for m in marks) / len(marks), items=items))
        cases = [dict(id='lesson-x-case', request='List the stocks.', requirements=[dict(id='R1', description='Names quoted'), dict(id='R2', description='Prose in Chinese')]),
                 dict(id='lesson-y-case', rule='Say what goes in.', request='Explain the models.', requirements=[dict(id='R1'), dict(id='R2')])]
        record = dict(folder='trials/lesson-x/abc', cases=cases, report='report.md', outcomes=[
            run('lesson-x-case', 'baseline', 1, [False, True]), run('lesson-x-case', 'variant', 1, [True, True]),
            run('lesson-x-case', 'baseline', 2, [False, True]), run('lesson-x-case', 'variant', 2, [None, None]),
            run('lesson-y-case', 'baseline', 1, [None, None]), run('lesson-y-case', 'variant', 1, [None, None]),
            run('lesson-y-case', 'baseline', 2, [True, False]), run('lesson-y-case', 'variant', 2, [None, None])])
        card = trials.summary(record)
        self.assertEqual(card['verdict'], 'not measured')
        self.assertEqual(card['headline'], '4 of the 8 runs could not be judged (shown as –), so this trial says nothing for or against '
                                           'the new wording. What was judged is below.')
        self.assertEqual(card['own'][0]['score'], 'Checks met with the current wording: 1 of 2 checks in run 1, 1 of 2 checks in run 2. '
                                                  'With the new wording: 2 of 2 checks in run 1, run 2 not judged.')
        other = card['others'][0]
        self.assertEqual((other['outcome'], other['note']), ('not judged', 'too few of its runs were judged to compare the two wordings'))
        self.assertFalse(trials.clean_pass(record))
        # Judged in every run, a wording that meets fewer checks is still worse, and the card says where
        record['outcomes'][3:] = [run('lesson-x-case', 'variant', 2, [True, True]),
                                  run('lesson-y-case', 'baseline', 1, [True, False]), run('lesson-y-case', 'variant', 1, [False, False]),
                                  run('lesson-y-case', 'baseline', 2, [True, False]), run('lesson-y-case', 'variant', 2, [False, False])]
        card = trials.summary(record)
        self.assertEqual((card['verdict'], card['others'][0]['outcome']), ('not passed', 'worse'))
        self.assertEqual(card['headline'], 'In the other test "Say what goes in" the new wording did worse than the current one.')

    def test_a_trial_that_names_no_number_runs_each_wording_five_times(self):
        """2026-12-24, the owner, after two runs said [quote removed] and five said "passed" on the same edit:
        "Make five runs the default for trials"."""
        del self.spec['repetitions']
        started = self.start()
        self.assertEqual(len(started['tasks']), len(self.spec['development_cases'] + self.spec['heldout_cases']) * 2 * 5)
        self.assertEqual(self.record()['repetitions'], 5)

    def test_a_run_that_did_not_finish_is_shown_as_not_measured(self):
        self.start(); self.settle(crash=True)
        self.store.retry_interrupted()
        trials.reconcile(self.store, lambda *a: True)
        trial = self.card()['trial']
        self.assertEqual(trial['verdict'], 'not measured')
        self.assertIn(None, [m for t in trial['own'] for c in t['checks'] for m in c['current'] + c['new']])

    def own_and_another(self, wrote, repetitions=2):
        """A trial on the edit's own case and on another lesson's case of the same skill. `wrote` may take the
        run's number (0, 1, ...) as a third argument."""
        own = f'{self.key}-case'
        self.corpus += [dict(id=own, version=1, request='Save result.txt containing C.', oracle=dict(basis='C', reviewed_by='test author'),
                             requirements=[dict(id='value', check=dict(kind='text', path='result.txt', expected='C'))])]
        self.spec = dict(development_cases=[own, 'dev'], heldout_cases=[], repetitions=repetitions, max_steps=12)
        self.start()
        seen = {}
        def text(run):
            n = seen[run['case'], run['arm']] = seen.get((run['case'], run['arm']), -1) + 1
            return wrote(run['case'] == own, run['arm'] == 'variant', *([n] if repetitions != 2 else []))
        self.settle(wrote=text)
        trials.reconcile(self.store, lambda *a: True)
        return self.record()

    def test_at_five_runs_one_run_short_is_not_the_wording_s_doing(self):
        """2026-12-24, the owner: [quote removed]. The same wording, run five times on a test nothing
        had changed for, met every check three times and fell short twice. The rule written for two runs asked for
        every run and failed an edit for any shortfall on another test."""
        own_short = lambda own, new, n: ('C' if new and n else 'WRONG') if own else 'A'       # own test: new 4 of 5, current 0 of 5
        record = self.own_and_another(own_short, repetitions=5)
        self.assertTrue(trials.clean_pass(record))
        card = trials.summary(record)
        self.assertEqual(card['headline'], "With the new wording, 4 of the 5 runs met every check of the edit's own test, and none of the skill's 1 other test did worse.")
        self.assertEqual(card['pass_means'], "with the new wording, at least 4 of the 5 runs must meet every check of the edit's own test (and more runs than with the current "
                                             "wording, if one falls short), and no other test of this skill may fall more than one run behind the current wording.")

    def test_at_five_runs_another_test_one_run_behind_does_not_fail_the_edit_and_two_do(self):
        behind = lambda by: lambda own, new, n: ('C' if new else 'WRONG') if own else ('WRONG' if new and n < by else 'A')
        record = self.own_and_another(behind(1), repetitions=5)
        self.assertTrue(trials.clean_pass(record))
        other = trials.summary(record)['others'][0]
        self.assertEqual((other['outcome'], other['note']), ('same', 'the new wording fell short in one run more than the current one, which is within what the same wording does from run to run'))

    def test_at_five_runs_two_runs_behind_on_another_test_fails_the_edit(self):
        record = self.own_and_another(lambda own, new, n: ('C' if new else 'WRONG') if own else ('WRONG' if new and n < 2 else 'A'), repetitions=5)
        self.assertFalse(trials.clean_pass(record))
        self.assertEqual(trials.summary(record)['others'][0]['outcome'], 'worse')

    def test_at_five_runs_four_of_five_is_not_a_pass_when_the_current_wording_does_as_well(self):
        record = self.own_and_another(lambda own, new, n: ('C' if n else 'WRONG') if own else 'A', repetitions=5)      # both wordings 4 of 5
        self.assertFalse(trials.clean_pass(record))
        self.assertEqual(trials.summary(record)['verdict'], 'not passed')

    def test_below_five_runs_every_run_still_has_to_meet_every_check(self):
        record = self.own_and_another(lambda own, new, n: ('C' if new and n else 'WRONG') if own else 'A', repetitions=4)   # new 3 of 4
        self.assertFalse(trials.clean_pass(record))
        self.assertIn("each of the 4 runs must meet every check of the edit's own test, and no other test of this skill may do worse", trials.summary(record)['pass_means'])

    def test_an_edit_is_not_failed_for_a_test_the_current_skill_already_fails(self):
        """2026-12-08: a trial runs every approved case of the skill, and an edit had to pass them all. Two of three
        belonged to edits not yet in the skill, so the current skill failed them and no wording of a third edit could
        pass: every edit to that skill failed its trial whatever it said."""
        record = self.own_and_another(lambda own, new: 'C' if own and new else 'WRONG')     # the other case: failed by both
        self.assertTrue(trials.clean_pass(record))
        self.assertEqual(trials.tally(record), "on its own test the new wording met every check in 2 of 2 runs, the current wording in "
                                               "0 of 2; of the skill's 1 other test, none came out worse")

    def test_an_edit_that_fails_its_own_test_does_not_pass(self):
        record = self.own_and_another(lambda own, new: 'WRONG' if own else 'A')
        self.assertFalse(trials.clean_pass(record))

    def test_an_edit_that_makes_another_test_worse_does_not_pass(self):
        record = self.own_and_another(lambda own, new: 'C' if own else 'WRONG' if new else 'A')
        self.assertFalse(trials.clean_pass(record))
        self.assertIn("of the skill's 1 other test, 1 came out worse", trials.tally(record))

    def test_an_author_with_no_better_wording_says_so_on_the_card(self):
        self.fail_on_his_go()
        task = learning.read(self.root, 1, self.key)['revision']['task']
        (self.store.directory(task) / 'result.txt').write_text('The current skill already freezes membership; drop the edit.', encoding='utf-8')
        put(self.store, task, 'finished')
        trials.reconcile(self.store, lambda *a: self.fail('nothing more is sent'))
        card = self.card()
        self.assertEqual(card['badge'], 'trial not passed')
        self.assertEqual(card['returned'], "Back from its trial, which it did not pass: with the new wording 0 of 4 runs met every check, "
                         "with the current wording 4 of 4. Asked for a different wording, its author concluded: The current skill already "
                         "freezes membership; drop the edit. Apply anyway adopts it as it is; Drop discards it.")

    def test_a_trial_that_did_not_run_to_the_end_asks_nobody_for_a_new_wording(self):
        learning._update(self.root, 1, self.key, lambda d: d.update(auto_apply={'source_id': 7, 'quote': 'ok, approve it', 'at': 1}))
        self.start(); self.settle(crash=True)
        self.store.retry_interrupted()
        trials.reconcile(self.store, lambda *a: True)
        self.assertNotIn('revision', learning.read(self.root, 1, self.key))               # a crashed run says nothing about the wording
        self.assertEqual(self.card()['badge'], 'trial not passed')

    def test_claims_do_not_replace_deliverables(self):
        self.start(); self.settle()
        run = self.record()['runs'][0]
        (self.store.directory(run['task']) / 'trial_output/result.txt').write_text('WRONG', encoding='utf-8')
        trials.reconcile(self.store, lambda *a: True)
        self.assertFalse(self.record()['outcomes'][0]['grade']['passed'])
        self.assertTrue(self.record()['outcomes'][1]['grade']['passed'])

    def test_reads_cannot_see_oracle_siblings_or_live_memory(self):
        self.start()
        run = self.record()['runs'][0]
        folder = self.store.directory(run['task'])
        trials.prepare_worker(self.ctx(run['task']), folder)
        self.assertIsNone(trials.read_refusal(self.ctx(run['task'])['trial']['skill']))
        self.assertIsNone(trials.read_refusal(folder / 'trial_output/x.txt'))
        for path in [self.root / 'memory.md', folder / 'context.json', Path(self.record()['folder']) / 'variant.md']:
            self.assertIsInstance(trials.read_refusal(path), Refused)
        self.assertIsInstance(trials.write_refusal(self.skill), Refused)

    def test_frozen_skill_tampering_stops_worker(self):
        self.start()
        ident = self.record()['runs'][0]['task']
        ctx = self.ctx(ident)
        Path(ctx['trial']['skill']).write_text('Changed', encoding='utf-8')
        self.assertRaisesRegex(ValueError, 'changed', trials.prepare_worker, ctx, self.store.directory(ident))

    def test_effort_limit_does_not_open_another_session(self):
        calls = []
        def run():
            calls.append(1)
            raise session_lifecycle.SessionLimit('limit')
        result = session_lifecycle.continue_turn(NS(_trial=True), [], 1, run)
        self.assertFalse(result.complete)
        self.assertEqual(calls, [1])

    def test_all_agents_enforce_trial_scope_and_skip_live_memory(self):
        for name in AGENTS:
            folder = self.root / name
            folder.mkdir()
            runtime = make_agent(name, folder, background=True)
            trials.scope(runtime, {'trial': {'max_steps': 4}})
            self.assertFalse(runtime._tool_scope - {'read_file', 'write_file'})
            for tool in ('execute_command', 'web_search', 'remember', 'task_decision', 'send_email'):
                self.assertIsInstance(runtime._execute_tool_unguarded(tool, {}, 1), Refused)
            runtime._load_core_memory = lambda: self.fail('Live memory accessed')
            window = [{'role': 'user', 'content': 'Frozen task'}]
            self.assertEqual(runtime._attach_current_context(window, 1), window)

    def test_real_workers_produce_artifacts_and_one_settled_report(self):
        (self.root / 'agent.py').write_text(STUB, encoding='utf-8')
        self.spec['repetitions'] = 1
        self.start()
        notices = []
        self.store.last_monitor = time.time()
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                self.store.tick(lambda c, t: notices.append(t))
                if self.record().get('notified'):
                    break
                time.sleep(.1)
            logs = '\n'.join((self.store.directory(r['task']) / 'worker.log').read_text(encoding='utf-8', errors='replace') for r in self.record()['runs'] if (self.store.directory(r['task']) / 'worker.log').exists())
            self.assertTrue(self.record().get('done'), logs)
            self.assertEqual(len(notices), 1, logs)
            self.assertTrue(all(r['grade']['passed'] for r in self.record()['outcomes']), logs)
            self.assertEqual(self.skill.read_text(encoding='utf-8'), SKILL)
        finally:
            for proc in self.store.processes.values():
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)

    def test_standing_skill_is_replaced_not_duplicated(self):
        before = 'Follow this method:\nRead archives.\n'
        prompt = trials.skill_prompt(before, SKILL, SKILL.replace('Read archives.', 'Freeze membership.'))
        self.assertNotIn('Read archives.', prompt)
        self.assertEqual(prompt.count('Freeze membership.'), 1)

    def test_cannot_change_proposal_during_running_trial(self):
        self.start()
        self.assertRaisesRegex(ValueError, 'trial is running', self.propose, 'Another rule')

    def test_failed_scheduling_cannot_authorize_approval(self):
        mocked = patch.object(self.store, 'start', side_effect=OSError('queue unavailable'))
        mocked.start()
        try:
            self.assertRaises(OSError, self.start)
        finally:
            mocked.stop()
        trials.reconcile(self.store, lambda *a: True)
        self.assertFalse(trials.evidence_matches(learning.read(self.root, 1, self.key)))

    def test_comparison_requires_matching_routes_and_measured_tokens(self):
        self.start(); self.settle()
        trials.reconcile(self.store, lambda *a: True)
        r = self.record()
        for run in r['outcomes']:
            run['usage'] = dict(known=True, input_total=100, cache_read=0, output=20,
                                routes=[dict(provider='test', model='same', billing='test')])
        r['outcomes'][1]['usage']['input_total'] = 80
        report = trials.render_report(r)
        self.assertIn('input tokens -20', report)
        r['outcomes'][1]['usage']['routes'][0]['model'] = 'different'
        self.assertIn('INCONCLUSIVE', trials.render_report(r))
        self.assertNotIn('input tokens -20', trials.render_report(r))

    def test_pending_report_cannot_be_replaced_or_approved(self):
        self.start(); self.settle()
        self.assertRaises(OSError, trials.reconcile, self.store, lambda *a: False)
        self.assertRaisesRegex(ValueError, 'trial is running', self.propose)
        self.assertRaisesRegex(ValueError, 'Wait for the trial', learning.approve, self.root, 1, self.key, 7, 'ok, approve it', True)

    def test_legacy_finished_trial_needs_fresh_cases(self):
        learning.set_trial(self.root, 1, self.key, dict(done=True, baseline=0, variant=0))
        self.assertFalse(trials.evidence_matches(learning.read(self.root, 1, self.key)))
        self.start()
        self.assertEqual(self.record()['version'], 2)


STUB = '''from pathlib import Path
from types import SimpleNamespace as NS
import json, os
from tabularium.records.background_runtime import TaskStore
AGENT_DIR = Path(__file__).resolve().parent
store = TaskStore(AGENT_DIR)
ident = int(os.environ["COORDINATOR_BACKGROUND_TASK"])
RUNTIME_DIR = store.directory(ident)
_inbox = NS(local=NS())
SYSTEM_PROMPT = "fixture"
conversations = {}
class RunawayStop(RuntimeError): pass
def load_model_prefs(chat): pass
def _conversation_path(chat): return RUNTIME_DIR / f"conversation_{chat}.json"
def load_conversation(chat): return []
def save_conversation(chat): _conversation_path(chat).write_text(json.dumps(conversations.get(chat, [])))
def run_turn(messages, chat):
    value = 'A' if 'containing A.' in messages[-1]['content'] else 'B'
    (RUNTIME_DIR / 'trial_output/result.txt').write_text(value, encoding='utf-8')
    return 'Artifact saved.'
runtime = NS(SYSTEM_PROMPT=SYSTEM_PROMPT, BACKGROUND_TASK_ID=str(ident), _tool_scope=None,
             _all_tools=lambda p: [{"name": "read_file"}, {"name": "write_file"}])
'''
