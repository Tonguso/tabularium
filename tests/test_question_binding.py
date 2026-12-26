"""A reply answers its own question; optional proposals cannot reopen delivered work."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from tests.agent_harness import make_agent, put
from tabularium.records import task_decisions as td
from tabularium.core.reply_envelope import Reply, reply
from tabularium.core import roster
WORK = [{"item": "Do what the brief asks", "check": "Read the result", "critical": True}]   # judged work is born with its contract


class QuestionBinding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def agent(self, name='coordinator'):
        p = self.root / name
        p.mkdir(exist_ok=True)
        return make_agent(name, p)

    def test_new_conversation_question_never_reuses_unrelated_pending_question(self):
        for name in roster.agents():
            a = self.agent(name)
            first = a._background.ask(1, 0, 'Draw near-threshold baskets?')
            r = td.verify_reply(a, [], 1, Reply('Which font?', question='Which font?'))
            self.assertNotEqual(first['id'], r.decision_id)
            td.bind_messages(a._background, r.decision_id, [900])
            self.assertEqual(td.by_message(a._background, 1, 900)['question'], 'Which font?')
            self.assertEqual(len(a._background.decisions(1)), 2)

    def turn(self, a, message_id, text, date, reply_to=None):
        """Alex's message `message_id` is the one this turn answers, as the inbox records it."""
        payload = {'message_id': message_id, 'date': date, 'text': text}
        if reply_to:
            payload['reply_to_message'] = {'message_id': reply_to}
        with a._inbox.db() as db:
            db.execute('INSERT INTO jobs(chat,message,handler,payload,status,created) VALUES (?,?,?,?,?,?)',
                       (1, message_id, 'handle_message', json.dumps(payload), 'running', date))
        a._inbox.local.message_id = message_id
        a._inbox.local.turn_messages = [(message_id, text)]

    def test_a_stopped_task_is_shown_for_his_next_message_then_set_aside_and_stays_resumable(self):
        import time
        a = self.agent()
        store = a._background
        stopped = store.start(1, 'Fix the layout', completion_items=WORK)['id']
        waiting = store.start(1, 'Make a report', completion_items=WORK)['id']
        store.move(stopped, 'stop', 'needs_attention', 'The worker did not declare a complete result.')
        store.ask(1, waiting, 'Choose A or B')
        shown = lambda: [t['task_id'] for t in json.loads(td.context(store, 1).split(chr(10), 1)[1])['tasks'] if t['task_id'] in (stopped, waiting)]
        self.assertEqual(shown(), [stopped, waiting])
        # His next message is answered with the stopped task still in view; after that turn it is set aside.
        self.turn(a, 901, 'Book the flight', date=time.time() + 60)
        td.verify_reply(a, [], 1, Reply('Booked.'))
        evidence = td.context(store, 1)
        self.assertEqual(shown(), [waiting])                                   # a task waiting on his answer never leaves
        self.assertIn('"tasks_set_aside": {"count": 1', evidence)
        self.assertNotIn('Fix the layout', evidence)
        self.assertEqual(store.get(stopped)['status'], 'needs_attention')      # the record is unchanged
        self.assertEqual([t['id'] for t in store.overview(1).get('set_aside', [])], [])     # among the ten newest: listed there
        self.assertIn(stopped, [t['id'] for t in store.overview(1)['tasks']])
        self.assertIn(str(stopped), td.context(store, 1, stopped))             # its own worker still sees it
        store.control(1, stopped, 'resume')
        self.assertEqual(shown(), [stopped, waiting])                          # any move brings it back
        self.assertNotIn('tasks_set_aside', td.context(store, 1))

    def test_conversation_question_lapses_when_owner_moves_on_and_stays_answerable(self):
        a = self.agent()
        asked = a._background.ask(1, 0, 'Shall I draft the memo?')
        td.bind_messages(a._background, asked['id'], [900])
        task = a._background.start(1, 'Make a report', completion_items=WORK)['id']
        kept = a._background.ask(1, task, 'Choose A or B')
        # His next message is about something else: the conversation question leaves the evidence, the task's stays.
        self.turn(a, 901, 'Book the flight', date=asked['created'] + 60)
        td.verify_reply(a, [], 1, Reply('Booked.'))
        self.assertEqual([d['id'] for d in a._background.decisions(1)], [kept['id']])
        evidence = td.context(a._background, 1)
        self.assertNotIn('draft the memo', evidence)
        self.assertIn('"questions_not_answered": {"count": 1', evidence)
        self.assertEqual([d['id'] for d in td.lapsed(a._background, 1)], [asked['id']])
        self.assertEqual([d['id'] for d in json.loads(td.execute(a, 1, dict(action='list')))], [kept['id'], asked['id']])
        # A reply to the question's own message keeps it pending even when the agent does not settle it this turn.
        again = a._background.ask(1, 0, 'Which font?')
        td.bind_messages(a._background, again['id'], [902])
        self.turn(a, 903, 'Why?', date=again['created'] + 60, reply_to=902)
        td.verify_reply(a, [], 1, Reply('Because it reads better.'))
        self.assertEqual([d['id'] for d in a._background.decisions(1)], [kept['id'], again['id']])
        # The question this reply declares is new, so it stays; a lapsed question still takes his late quoted answer.
        self.turn(a, 904, 'Fine', date=again['created'] + 120)
        r = td.verify_reply(a, [], 1, Reply('And the colour?', question='And the colour?'))
        self.assertEqual([d['id'] for d in a._background.decisions(1)], [kept['id'], r.decision_id])
        row = td.answer_record(a._background, 1, asked['id'], 'yes, draft it', json.dumps({'message_id': 905, 'quote': 'draft it'}))
        self.assertEqual(row['state'], 'answered')
        self.assertEqual([d['id'] for d in td.lapsed(a._background, 1)], [again['id']])     # 'Fine' moved past it too

    def test_reply_is_a_candidate_not_an_answer_or_continuation(self):
        for name in roster.agents():
            a = self.agent(name)
            task = a._background.start(1, 'Make a report', completion_items=WORK)['id']
            d = a._background.ask(1, task, 'Choose A or B')
            td.bind_messages(a._background, d['id'], [900])
            for text in ('Why?', 'Use Lato', 'Choose B'):
                msg = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=901,
                    text=text, reply_to_message=SimpleNamespace(message_id=900))
                handled, note = a._settle_by_reply(msg)
                self.assertFalse(handled)
                self.assertIn('task_decision', note)
                self.assertEqual(a._background.decisions(1, task)[0]['state'], 'pending')
                self.assertEqual(a._background.pending_controls(task), [])

    def test_explicit_id_survives_provider_envelope(self):
        r = reply(dict(reply='Choose B?', question='Choose B?', decision_id=42))
        self.assertEqual(r.decision_id, 42)

    def test_completed_worker_keeps_optional_question_without_blocking_delivery(self):
        a = self.agent()
        s = a._background
        put(s, 1, 'finished')
        db = sqlite3.connect(s.database)
        try:
            db.execute('UPDATE tasks SET notified=1 WHERE id=1')
            db.commit()
        finally:
            db.close()
        task = s.start(1, 'Research the options', completion_items=[dict(item='Report', check='Read it', critical=True)])['id']
        put(s, task, 'running')
        r = Reply('Research delivered. Start a separate trial?', task_outcome='completed', question='Start a separate trial?')
        self.assertEqual(s.finish(task, r), 'finished')
        self.assertEqual(s.decisions(1, task), [])
        d = s.decisions(1, 0)[0]
        self.assertEqual(d['question'], 'Start a separate trial?')
        record = s.completion(task)
        self.assertEqual(record['decision_id'], d['id'])
        (s.directory(task) / 'result.txt').write_text(str(r), encoding='utf-8')
        notices = []
        s.tick(lambda chat, text: notices.append(text))
        self.assertEqual(notices[0].decision_id, d['id'])
        td.answer_record(s, 1, d['id'], 'Yes', 'synthetic verified source')
        self.assertEqual(s.get(task)['status'], 'finished')
        self.assertEqual(s.pending_controls(task), [])

    def test_explicit_id_cannot_relabel_a_different_question(self):
        a = self.agent()
        d = a._background.ask(1, 0, 'Draw baskets?')
        r = Reply('Which font?', question='Which font?')
        r.decision_id = d['id']
        out = td.verify_reply(a, [], 1, r)                    # the wrong id is dropped, never a crash (2026-10-27 23:27)
        self.assertNotEqual(out.decision_id, d['id'])
        self.assertEqual({x['question']: x['id'] for x in a._background.decisions(1)},
                         {'Draw baskets?': d['id'], 'Which font?': out.decision_id})

    def test_a_reply_that_rewords_a_tasks_open_question_is_delivered_and_the_question_takes_its_words(self):
        """2026-12-26 13:08: the reply declared the open decision with other words, the binding was dropped, the new
        question was refused because the task already had one, and the owner got "something went wrong"."""
        for name in roster.agents():
            a = self.agent(name)
            task = a._background.start(1, 'Make a report', completion_items=WORK)['id']
            d = a._background.ask(1, task, 'Choose A or B')
            td.bind_messages(a._background, d['id'], [900])
            r = Reply('One thing is open: A, or B?', question='A, or B?', decision_id=d['id'])
            r.decision_task_id = task
            out = td.verify_reply(a, [], 1, r)
            self.assertEqual(out.decision_id, d['id'])
            self.assertEqual([(x['id'], x['question']) for x in a._background.decisions(1, task)], [(d['id'], 'A, or B?')])
            self.assertEqual(td.by_message(a._background, 1, 900)['id'], d['id'])      # his reply to the first wording still binds
            self.assertRaises(ValueError, a._background.ask, 1, task, 'Something else?')   # through the tool: still refused

    def test_a_question_on_a_task_that_cannot_hold_it_is_a_conversation_question(self):
        a = self.agent()
        s = a._background
        task = s.start(1, 'Make a report', completion_items=WORK)['id']
        put(s, task, 'finished')
        r = Reply('Done earlier. Shall I extend it?', question='Shall I extend it?')
        r.decision_task_id = task
        out = td.verify_reply(a, [], 1, r)
        self.assertEqual([x['id'] for x in s.decisions(1, 0)], [out.decision_id])
        self.assertEqual(s.decisions(1, task), [])

    def test_verified_current_answer_resumes_once_and_preserves_other_decisions(self):
        a = self.agent()
        s = a._background
        task = s.start(1, 'Build report', completion_items=WORK)['id']
        d = s.ask(1, task, 'Choose A or B')
        other = s.ask(1, 0, 'Draw baskets?')
        db = sqlite3.connect(a._inbox.database)
        try:
            db.execute("INSERT INTO jobs(chat,message,handler,payload,status,created) VALUES (1,901,'handle_message',?,'running',0)",
                       (json.dumps({'text': 'Choose B'}),))
            db.commit()
        finally:
            db.close()
        a._inbox.local.message_id = 901
        bad = td.execute(a, 1, dict(action='answer', decision_id=d['id'], answer='A', quote='Choose A'))
        self.assertIn('not in', str(bad))
        self.assertEqual(s.pending_controls(task), [])
        values = dict(action='answer', decision_id=d['id'], answer='B', quote='Choose B')
        first = td.execute(a, 1, values)
        self.assertEqual(td.execute(a, 1, values), first)
        self.assertEqual(s.get(task)['status'], 'queued')
        self.assertEqual(len(s.pending_controls(task)), 1)
        self.assertEqual([x['id'] for x in s.decisions(1)], [other['id']])

    def test_stale_worker_cannot_create_an_optional_question(self):
        a = self.agent()
        s = a._background
        s.worker_attempt = 'obsolete'
        self.assertRaises(ValueError, s.finish, 1,
            Reply('Done. Another project?', task_outcome='completed', question='Another project?'))
        self.assertEqual(s.decisions(1), [])

    def test_optional_question_does_not_override_a_real_blocker(self):
        a = self.agent()
        s = a._background
        task = s.start(1, 'Report', completion_items=[dict(item='Report', check='Read it', critical=True)])['id']
        put(s, task, 'running')
        (s.directory(task) / 'checkpoint.json').write_text(json.dumps({'blocker': 'Missing required data'}))
        self.assertEqual(s.finish(task, Reply('Partial. Another report?', task_outcome='completed',
                                             question='Another report?')), 'needs_attention')
        self.assertEqual(s.decisions(1, task), [])
        self.assertEqual(len(s.decisions(1, 0)), 1)

    def test_questionless_reply_cannot_carry_a_decision_binding(self):
        a = self.agent()
        d = a._background.ask(1, 0, 'Draw baskets?')
        r = Reply('Here is the weather.', decision_id=d['id'])
        self.assertEqual(td.verify_reply(a, [], 1, r).decision_id, 0)
        self.assertEqual([x['id'] for x in a._background.decisions(1)], [d['id']])

    def test_action_id_cannot_bind_an_unrelated_question(self):
        a = self.agent()
        d = a._background.ask(1, 0, 'Send the report?')
        td.park_action(a._background, 1, 'send_email', {'to': 'test@example.test'}, 'Send?', d['id'])
        r = Reply('Which font?', question='Which font?', decision_id=d['id'])
        out = td.verify_reply(a, [], 1, r)
        self.assertNotEqual(out.decision_id, d['id'])
        self.assertEqual(next(x for x in a._background.decisions(1) if x['id'] == d['id'])['kind'], 'action')
