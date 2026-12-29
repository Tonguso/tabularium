# -*- coding: utf-8 -*-
"""
Created on Sun Dec 20 21:15:00 2026

@author: Alex
"""
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from tabularium.memory import fact_extractor
from tabularium.models import provider_routing as routing
from tabularium.core.shared_handlers import SharedHandlers

OPEN = {'kind':'openai_api', 'model':'gpt-test'}
SECOND = {'kind':'anthropic_api', 'model':'claude-test'}
# Protected evaluation boundary, benchmark judge kept fixed so scores stay comparable.
PROTECTED_BENCHMARK = {'learning/regression.py', 'learning/lesson_cases.py', 'learning/trials.py', 'ops/agent_control.py'}


class SideCalls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root/'task_state').mkdir()
        routing.save(self.root, {'routes':[OPEN]})
        self.agent = NS(AGENT_DIR=self.root, config=NS(role=NS(learns=True)), _inbox=NS(idle_seconds=lambda:9999, record_event=Mock()), OPENAI_API_KEY='test', OPENAI_REASONING_EFFORT='low', _cache_key=lambda:'test')
        self.agent._responses_call = SharedHandlers._responses_call.__get__(self.agent)
        self.agent._recall = NS(ingest_saved=Mock(), connect=self.connect)
        self.client = self.enterContext(patch('openai.OpenAI')).return_value.responses.create
        self.client.return_value = NS(output_text='{"items":[],"taste_events":[]}', output=[], status='completed')

    def connect(self):
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.execute('create table messages(id, chat, speaker, source, text, said_at)')
        db.execute("insert into messages values(1, ?, 'user', 'telegram', 'I prefer tea without sugar every morning.', '')", (str(OWNER_CHAT_ID),))
        return db

    def test_openai_only(self):
        self.assertEqual(fact_extractor.flush(self.agent)['scanned'], 1)
        args = self.client.call_args.kwargs
        self.assertEqual(args['model'], OPEN['model'])
        self.assertEqual(args['text']['format']['schema'], fact_extractor.EXTRACT_SCHEMA)
        self.assertEqual(args['tools'], [])

    def test_failover(self):
        routing.save(self.root, {'routes':[OPEN, SECOND]})
        self.client.side_effect = TimeoutError()
        self.agent.anthropic_client = Mock()
        with patch('tabularium.models.structured.answer', return_value=('{"items":[],"taste_events":[]}', NS())) as answer:
            self.assertEqual(fact_extractor.flush(self.agent)['scanned'], 1)
            self.assertEqual(self.client.call_count, 1)
            self.assertEqual(answer.call_args.args[1], SECOND['model'])
        self.assertIsNone(routing.ACTIVE.get())

    def test_backoff(self):
        self.client.side_effect = TimeoutError('private')
        with patch('time.time') as clock:
            for now, count in [(1000,1),(1060,1),(1120,2),(1240,2),(1360,3),(1780,3)]:
                clock.return_value = now
                try:
                    fact_extractor.flush(self.agent)
                except routing.Unavailable:
                    pass
                self.assertEqual(self.client.call_count, count)
            self.assertIn('fact_extractor', str(routing.side_warnings(self.root/'task_state')))
            self.assertNotIn('private', str(routing.side_warnings(self.root/'task_state')))
            clock.return_value = 1840
            self.client.side_effect = None
            self.assertEqual(fact_extractor.flush(self.agent)['scanned'], 1)
            self.assertFalse(routing.side_warnings(self.root/'task_state'))

    def test_search_retries_immediately(self):
        from tabularium.core.side_call import ready, side_call
        with patch('tabularium.models.structured.invoke', side_effect=[TimeoutError(), 'found']) as invoke:
            with self.assertRaises(routing.Unavailable):
                side_call(self.agent, 'search', 'system', 'query')
            self.assertFalse(ready(self.agent, 'search'))
            self.assertEqual(side_call(self.agent, 'search', 'system', 'query'), ('found', OPEN))
            self.assertEqual(invoke.call_count, 2)
            self.assertTrue(ready(self.agent, 'search'))

    def test_reviewer_prefers_other_family(self):
        from tabularium.core.side_call import side_call
        routing.save(self.root, {'routes':[SECOND, OPEN]})
        with patch('tabularium.models.structured.invoke', return_value='review') as invoke:
            self.assertEqual(side_call(self.agent, 'reviewer', 'system', 'packet', avoid=('anthropic',)), ('review', OPEN))
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(invoke.call_args.args[1], OPEN)
            invoke.side_effect = [TimeoutError(), 'fallback']
            self.assertEqual(side_call(self.agent, 'reviewer', 'system', 'packet', avoid=('anthropic',)), ('fallback', SECOND))

    def test_override_is_local_and_survives_save(self):
        from tabularium.core.side_call import side_call
        routing.save(self.root, {'routes':[OPEN], 'side_calls':{'advisor':[SECOND]}})
        routing.save(self.root, {'routes':[OPEN]})
        with patch('tabularium.models.structured.invoke', return_value='ok'):
            self.assertEqual(side_call(self.agent, 'advisor', 'system', 'query')[1], SECOND)
            self.assertEqual(side_call(self.agent, 'examiner', 'system', 'query')[1], OPEN)

    def test_shared_schemas(self):
        from tabularium.learning import correction_eval
        from tabularium.memory import memory_exam
        def check(schema):
            if 'properties' in schema:
                self.assertEqual(set(schema['properties']), set(schema['required']))
                for child in schema['properties'].values():
                    check(child)
            if 'items' in schema:
                check(schema['items'])
        for schema in [fact_extractor.EXTRACT_SCHEMA, memory_exam.QUESTION_SCHEMA, memory_exam.GRADE_SCHEMA, correction_eval.JUDGE_SCHEMA]:
            check(schema)

    def test_no_bypass(self):
        root = Path(__file__).resolve().parents[1]/'src/tabularium'
        hits = []
        for p in root.rglob('*.py'):
            path = p.relative_to(root).as_posix()
            if path in PROTECTED_BENCHMARK or path.startswith('models/') or path == 'core/turn_loop.py':
                continue
            for line in p.read_text(encoding='utf-8').splitlines():
                if path == 'core/engine.py' and ('self.anthropic_client = anthropic.Anthropic(' in line or 'haiku' in line and ('_TIER_' in line or '"haiku":' in line)):
                    continue
                if path == 'learning/correction_eval.py' and line.startswith(('JUDGE_ALIAS = ', '    text, resp = structured.answer(runtime.anthropic_client,')):
                    continue  # Protected default; scheduled caller must inject the routed judge below.
                if 'anthropic_client' in line or re.search(r'''['"]haiku['"]''', line):
                    hits.append(path)
        self.assertEqual(hits, [])
        self.assertIn('judge=', (root/'core/memory_checks.py').read_text(encoding='utf-8'))
