"""Offline route order, billing and handoff checks; no live providers or messages."""
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from tabularium.models import provider_routing as routing
class Routing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.agent = NS(AGENT_DIR=self.root, RUNTIME_DIR=self.root, _review_counts={},
                        _strip_old_images=Mock(), OPENAI_API_KEY='fake', ANTHROPIC_API_KEY='fake',
                        send_message=Mock(), run_turn_anthropic=Mock(return_value='Claude API'),
                        run_turn_openai=Mock(return_value='OpenAI'))
        self.routes = [{'kind': k, 'model': 'gpt-test' if k.startswith('openai') else 'claude-test'}
                       for k in ['openai_subscription','anthropic_subscription','openai_api']]
        routing.save(self.root, {'enabled': True, 'routes': self.routes})

    def use(self, target, name, **kw):
        change = patch.object(target, name, **kw)
        self.addCleanup(change.stop)
        return change.start()

    def plan_failure(self, event=None, headers=None):
        from tabularium.core.shared_handlers import SharedHandlers
        from contextlib import nullcontext
        client = Mock()
        self.agent._routing = routing
        self.agent._inbox = Mock()
        self.agent._cache_key = lambda: "test"
        self.agent.OPENAI_REASONING_EFFORT = "low"
        self.agent._is_context_window_error = lambda error: False
        code = "subscription_sharing_usage_limit_exceeded"
        if event:
            client.responses.create.return_value = nullcontext(iter([event]))
        else:
            exc = RuntimeError("sensitive provider body")
            exc.status_code = 429
            exc.body = {"error": {"code": code}}
            exc.response = NS(headers=headers or {})
            client.responses.create.side_effect = exc
        return SharedHandlers._responses_call(self.agent, client, model="gpt-test", instructions="",
                                              input_items=[], tools=[], plan_mode=True)

    def test_usage_rejection_without_time_hands_off_once_then_recovers(self):
        self.use(routing, 'effective_routes', return_value=[self.routes[0], self.routes[2]])
        route_file = self.root / 'task_state/route_openai_subscription.json'
        attempts = []
        def answer(messages, chat):
            attempts.append(routing.ACTIVE.get()['kind'])
            if attempts[-1] == 'openai_subscription' and len(attempts) <= 3:
                self.plan_failure()
            return 'done'
        self.agent.run_turn_openai.side_effect = answer
        for _ in range(2):
            self.assertEqual(routing.run(self.agent, [], 1), 'done')
            record = routing.read(route_file)
            self.assertTrue(record['quota'])
            self.assertFalse(record.get('retry_at'))
            self.assertIn('unknown', record['reason'].lower())
            self.assertNotIn('sensitive',str(record))
        self.agent.send_message.assert_called_once()
        self.assertIn('Settings', self.agent.send_message.call_args.args[1])
        self.assertEqual(routing.run(self.agent, [], 1), 'done')
        self.assertEqual(routing.read(route_file), {})
        self.assertEqual(attempts, ['openai_subscription','openai_api'] * 2 + ['openai_subscription'])

    def test_provider_retry_time_is_honored_and_does_not_cross_models(self):
        clock = self.use(routing.time, 'time', return_value=100000)
        self.use(routing, 'effective_routes', return_value=[self.routes[0], self.routes[2]])
        def answer(messages, chat):
            if routing.ACTIVE.get()['kind'] == 'openai_api':
                return 'configured fallback'
            self.plan_failure(headers={'Retry-After':'73'})
        self.agent.run_turn_openai.side_effect = answer
        self.assertEqual(routing.run(self.agent, [], 1), 'configured fallback')
        record = routing.read(self.root/'task_state/route_openai_subscription.json')
        self.assertEqual(record['retry_at'], 100073)
        self.assertFalse(routing.cooling(record, dict(self.routes[0], model='gpt-other')))
        self.agent.run_turn_openai.side_effect = lambda *args: routing.ACTIVE.get()['kind']
        self.assertEqual(routing.run(self.agent, [], 1), 'openai_api')
        clock.return_value = 100073
        self.assertEqual(routing.run(self.agent, [], 1), 'openai_subscription')

    def test_stream_failures_and_malformed_retry_header_never_create_a_timer(self):
        code = 'subscription_sharing_usage_limit_exceeded'
        for event in (NS(type='error',code=code), NS(type='response.failed',response=NS(error=NS(code=code))), None):
            try:
                self.plan_failure(event, {'retry-after':'invalid'})
            except routing.Unavailable as exc:
                self.assertTrue(exc.quota)
                self.assertIsNone(exc.retry_seconds)
            else:
                self.fail('request rejection was silently accepted')

    def test_legacy_guess_cannot_disable_a_valid_connection_or_route(self):
        from tabularium.models.openai_chatgpt import ChatGPTPlan, PLAN_SCOPE
        plan = ChatGPTPlan('test')
        plan.store = self.root/'connection'
        profile = dict(scopes=[PLAN_SCOPE], quota_exhausted=True, quota_retry_at=time.time()+18000,
                       access_token='test', expires_at=time.time()+900)
        self.use(plan, 'load', return_value=profile)
        self.assertEqual(plan.access_token(), 'test')
        self.assertNotIn('limit reached', plan.status())
        old = dict(model='gpt-test', quota=True, notified=True, retry_at=time.time()+18000,
                   reason='ChatGPT subscription usage limit reached')
        self.assertFalse(routing.cooling(old,self.routes[0]))
        self.assertFalse(routing.cooling(dict(old,reason='localized old message'), self.routes[0]))

    def test_native_search_and_exam_share_the_primary_route_record(self):
        from tabularium.core.side_call import side_call
        from tabularium.models import structured
        routing.save(self.root, {'routes':[self.routes[0], self.routes[2]]})
        seen = []
        def invoke(agent, route, role, *args):
            seen.append(route['kind'])
            if len(seen) == 1:
                self.plan_failure(headers={'retry-after':'30'})
            return 'result'
        self.use(structured, 'invoke', side_effect=invoke)
        for role in ('search','examiner'):
            side_call(self.agent, role, 'system', 'hello')
        self.assertEqual(seen,['openai_subscription','openai_api','openai_api'])
        self.assertEqual(routing.run(self.agent, [], 1),'OpenAI')
        self.assertEqual(self.agent.run_turn_openai.call_count,1)
        self.assertTrue(routing.read(self.root/'task_state/route_openai_subscription.json')['quota'])

    def test_rejected_route_is_skipped_by_search_in_the_same_turn_only(self):
        from tabularium.core.side_call import side_call
        from tabularium.models import structured
        routing.save(self.root, {'routes': [self.routes[0], self.routes[2]]})
        seen = []
        def invoke(agent, route, *args):
            seen.append(route['kind'])
            return 'a result'
        def primary(messages, chat):
            if routing.ACTIVE.get()['kind'] == 'openai_subscription':
                raise routing.subscription_limit()
            return side_call(self.agent, 'search', 'system', 'query')[0]
        self.use(structured, 'invoke', side_effect=invoke)
        self.agent.run_turn_openai.side_effect = primary
        routing.run(self.agent, [], 1)
        side_call(self.agent, 'search', 'system', 'query')
        self.assertEqual(seen, ['openai_api','openai_subscription'])

    def test_real_search_and_structured_transport_respect_the_same_limit(self):
        from tabularium.core.shared_handlers import SharedHandlers
        from tabularium.core.side_call import side_call
        from contextlib import nullcontext
        routing.save(self.root, {'routes': [self.routes[0]]})
        self.agent._chatgpt_plan = NS(access_token=lambda: 'fake')
        self.agent._responses_call = SharedHandlers._responses_call.__get__(self.agent)
        self.agent._routing = routing
        self.agent._inbox = Mock()
        self.agent._cache_key = lambda: 'test'
        self.agent.OPENAI_REASONING_EFFORT = 'low'
        self.agent._is_context_window_error = lambda e: False
        client = self.enterContext(patch('openai.OpenAI'))
        client.return_value.responses.create.return_value = nullcontext(iter([
            NS(type='error', code='subscription_sharing_usage_limit_exceeded')]))
        self.assertRaises(routing.Unavailable, side_call, self.agent, 'search', 'system','query')
        from tabularium.core.side_call import ready
        self.assertTrue(ready(self.agent, 'search'))
        self.assertEqual(client.call_args.kwargs['max_retries'], 0)
        self.assertFalse(routing.read(self.root/'task_state/route_openai_subscription.json')['notified'])
        client.return_value.responses.create.return_value = nullcontext(iter([
            NS(type='response.completed', response=NS(output_text='ok', output=[], status='completed'))]))
        self.assertEqual(side_call(self.agent, 'examiner', 'system','query')[0], 'ok')
        self.assertEqual(routing.read(self.root/'task_state/route_openai_subscription.json'), {})

    def test_late_success_cannot_erase_a_newer_provider_pause(self):
        path = self.root/'task_state/route_openai_subscription.json'
        route = self.routes[0]
        self.assertTrue(routing.record_outcome(path, route, {}, routing.subscription_limit()))
        previous = routing.read(path)
        rejection = routing.subscription_limit({'Retry-After':'91'})
        self.assertFalse(routing.record_outcome(path, route, previous, rejection))
        routing.record_outcome(path, route, previous)
        self.assertTrue(routing.cooling(routing.read(path), route))

    def test_ordinary_429_is_not_a_plan_denial_and_http_dates_are_supported(self):
        self.use(routing.time, 'time', return_value=100000)
        exc = RuntimeError('client failure')
        exc.status_code = 429
        exc.response = NS(headers={'Retry-After':'Fri, 02 Jan 1970 03:48:00 GMT'})
        event = routing.failure(exc)
        self.assertFalse(event.quota)
        self.assertEqual(event.retry_seconds, 80)
        from tabularium.models.subscription_runtime import classify_claude_failure
        self.assertIsNone(classify_claude_failure('', '', 429, '').retry_seconds)

    def test_a_turn_asked_of_one_route_runs_on_it_alone_even_while_it_is_skipped(self):
        """The self-test asks each route in turn (2026-12-26): the one named, cooling or not, and nothing behind it."""
        (self.root/'task_state').mkdir(exist_ok=True)
        routing.atomic_json(self.root/'task_state'/'route_openai_api.json',
                            {'model': 'gpt-test', 'reason': 'Provider rejected the request (404)', 'retry_at': time.time()+900})
        seen = []
        self.agent.run_turn_openai.side_effect = lambda messages, chat: seen.append(routing.ACTIVE.get()['kind']) or 'OpenAI'
        self.assertEqual(routing.run(self.agent, [], 1, self.routes[2]), 'OpenAI')
        self.assertEqual(seen, ['openai_api'])
        self.assertEqual(routing.read(self.root/'task_state'/'route_openai_api.json'), {})     # it answered: no longer skipped
        self.agent.run_turn_openai.side_effect = routing.Unavailable('Provider rejected the request (404): no such model', 900)
        with self.assertRaisesRegex(RuntimeError, 'no such model'):
            routing.run(self.agent, [], 1, self.routes[2])
        self.agent.run_turn_anthropic.assert_not_called()

    def test_order_and_completed_tool_receipt_survive_handoff(self):
        history = [{'role': 'user', 'content': 'Send once'}]
        def first(messages,chat):
            if routing.ACTIVE.get()['kind']=='openai_subscription':
                messages.append({'role':'user','content':'Email already sent, receipt 123'})
                raise routing.Unavailable('quota',3600,quota=True)
            self.assertIn('receipt 123',messages[-1]['content'])
            return 'done'
        self.agent.run_turn_openai.side_effect=first
        with patch('tabularium.models.subscription_runtime.run_claude',side_effect=routing.Unavailable('quota',3600,quota=True)) as claude:
            self.assertEqual(routing.run(self.agent,history,1),'done')
        self.assertEqual(claude.call_count,1)
        self.assertEqual(len(history),2)
        self.assertIsNone(routing.ACTIVE.get())
        self.assertEqual(self.agent.send_message.call_count, 2)
        for call in self.agent.send_message.call_args_list:
            self.assertIn('quota', call.args[1])
            self.assertIn('fallback', call.args[1])

    def test_unknown_outcome_never_falls_back(self):
        self.agent.run_turn_openai.side_effect=RuntimeError('tool outcome unknown')
        with patch('tabularium.models.subscription_runtime.run_claude') as claude:
            with self.assertRaisesRegex(RuntimeError,'unknown'):
                routing.run(self.agent,[],1)
            claude.assert_not_called()
        self.assertIsNone(routing.ACTIVE.get())

    def test_a_request_one_provider_rejects_goes_to_the_next_route(self):
        """2026-12-25: a tool field one provider would not accept (400), then a model name it does not serve (404),
        ended every task an agent started while working routes stood behind the rejecting one."""
        for status, said in ((400, 'tools[0].function_declarations[17]: enum[0]: cannot be empty'),
                             (404, 'models/x is not found for API version v1beta')):
            rejected = RuntimeError(f'API {status}: {said}')
            rejected.status_code = status
            self.agent.run_turn_openai.side_effect = rejected
            routing.atomic_json(self.root/'task_state/route_openai_subscription.json', {})
            with patch('tabularium.models.subscription_runtime.run_claude', return_value='Claude'):
                self.assertEqual(routing.run(self.agent, [], 1), 'Claude')
            skipped = routing.read(self.root/'task_state/route_openai_subscription.json')
            self.assertIn(f'Provider rejected the request ({status})', skipped['reason'])
            self.assertIn(said, skipped['reason'])                      # the dashboard shows why the route is skipped
        self.agent.send_message.assert_not_called()

    def test_cooldown_skips_and_expiry_restores_preferred(self):
        self.agent.run_turn_openai.side_effect=routing.Unavailable('quota',60)
        with patch('tabularium.models.subscription_runtime.run_claude',return_value='Claude'):
            self.assertEqual(routing.run(self.agent,[],1),'Claude')
            self.agent.run_turn_openai.reset_mock(side_effect=True)
            self.assertEqual(routing.run(self.agent,[],1),'Claude')
            self.agent.run_turn_openai.assert_not_called()
            routing.atomic_json(self.root/'task_state/route_openai_subscription.json',{})
            self.agent.run_turn_openai.return_value='restored'
            self.assertEqual(routing.run(self.agent,[],1),'restored')

    def test_selected_paid_route_has_no_routine_notice(self):
        routing.save(self.root,{'enabled':True,'routes':[self.routes[-1]]})
        self.agent.send_message.side_effect=RuntimeError('Telegram unavailable')
        self.assertEqual(routing.run(self.agent,[],1), 'OpenAI')
        self.agent.send_message.assert_not_called()
        self.agent.run_turn_openai.assert_called_once()

    def test_invalid_and_duplicate_routes_rejected(self):
        for rows in [[],self.routes+[self.routes[0]],[{'kind':'openai_api','model':'claude-test'}]]:
            with self.assertRaises(ValueError):
                routing.validate({'enabled':True,'routes':rows})


class Override(unittest.TestCase):
    """A temporary route goes first without rewriting routing.json; a bad or expired one is ignored."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.agent = NS(AGENT_DIR=self.root, RUNTIME_DIR=self.root, _review_counts={},
                        _strip_old_images=Mock(), OPENAI_API_KEY='fake', ANTHROPIC_API_KEY='fake',
                        send_message=Mock(), run_turn_anthropic=Mock(return_value='Claude API'),
                        run_turn_openai=Mock(return_value='OpenAI'))
        # Vit's permanent order (2026-11-14)
        self.routes = [{'kind': 'anthropic_subscription', 'model': 'claude-perm'},
                       {'kind': 'openai_subscription', 'model': 'gpt-perm'},
                       {'kind': 'anthropic_api', 'model': 'claude-perm'},
                       {'kind': 'openai_api', 'model': 'gpt-perm'}]
        routing.save(self.root, {'enabled': True, 'routes': self.routes})
        self.claude = patch('tabularium.models.subscription_runtime.run_claude', return_value='Claude')
        self.run_claude = self.claude.start()
        self.addCleanup(self.claude.stop)

    def file(self):
        return self.root/'routing_override.json'

    def test_override_first_then_permanent_order_without_its_kind(self):
        routing.set_override(self.root, 'openai_subscription', 'gpt-6.1-sol', 'Alex: switch to OpenAI')
        self.assertEqual(routing.effective_routes(self.root),
                         [{'kind': 'openai_subscription', 'model': 'gpt-6.1-sol'}, self.routes[0], self.routes[2], self.routes[3]])
        seen = []
        self.agent.run_turn_openai.side_effect = lambda m, c: seen.append(dict(routing.ACTIVE.get())) or 'OpenAI'
        self.assertEqual(routing.run(self.agent, [], 1), 'OpenAI')
        self.assertEqual(seen, [{'kind': 'openai_subscription', 'model': 'gpt-6.1-sol'}])
        self.run_claude.assert_not_called()

    def test_kind_absent_from_sequence_is_added_first(self):
        routing.save(self.root, {'enabled': True, 'routes': self.routes[:1]})
        routing.set_override(self.root, 'openai_api', 'gpt-6.1-sol', '')
        self.assertEqual(routing.effective_routes(self.root),
                         [{'kind': 'openai_api', 'model': 'gpt-6.1-sol'}, self.routes[0]])

    def test_override_route_falls_back_and_cools_down(self):
        routing.set_override(self.root, 'openai_subscription', 'gpt-6.1-sol', 'switch', time.time()+3600)
        self.agent.run_turn_openai.side_effect = routing.Unavailable('quota', 3600, quota=True)
        self.assertEqual(routing.run(self.agent, [], 1), 'Claude')
        self.assertIn('Continuing through your configured fallback', self.agent.send_message.call_args.args[1])
        cooldown = routing.read(self.root/'task_state/route_openai_subscription.json')
        self.assertEqual(cooldown['model'], 'gpt-6.1-sol')
        self.agent.run_turn_openai.reset_mock(side_effect=True)
        self.assertEqual(routing.run(self.agent, [], 1), 'Claude')   # cooled-down override is skipped
        self.agent.run_turn_openai.assert_not_called()

    def test_expired_invalid_or_corrupt_override_is_ignored_without_raising(self):
        bad = [{'kind': 'openai_subscription', 'model': 'gpt-6.1-sol', 'reason': '', 'set': 1, 'expires': time.time()-1},
               {'kind': 'openai_subscription', 'model': 'claude-wrong', 'reason': '', 'set': 1, 'expires': None},
               {'kind': 'nobody', 'model': 'gpt-6.1-sol', 'reason': '', 'set': 1, 'expires': None},
               {'kind': 'openai_api', 'model': 'gpt-6.1-sol', 'reason': '', 'set': 1, 'expires': 'tomorrow'},
               ['not', 'an', 'object']]
        for value in bad:
            routing.atomic_json(self.file(), value)
            self.assertIsNone(routing.override(self.root))
            self.assertEqual(routing.effective_routes(self.root), self.routes)
        self.file().write_text('{not json', encoding='utf-8')
        self.assertEqual(routing.effective_routes(self.root), self.routes)
        self.assertEqual(routing.run(self.agent, [], 1), 'Claude')
        self.assertEqual(self.run_claude.call_args.args[3], 'claude-perm')

    def test_expiry_lapses_back_to_permanent_order(self):
        routing.set_override(self.root, 'openai_subscription', 'gpt-6.1-sol', 'switch', time.time()+60)
        self.assertIsNotNone(routing.override(self.root))
        self.assertIsNone(routing.override(self.root, now=time.time()+61))

    def test_set_and_clear_never_touch_routing_json(self):
        before = (self.root/'routing.json').read_bytes()
        stored = routing.set_override(self.root, 'openai_subscription', 'gpt-6.1-sol', 'switch')
        self.assertEqual(routing.read(self.file()), stored)
        self.assertIsNone(stored['expires'])
        self.assertEqual((self.root/'routing.json').read_bytes(), before)
        self.assertEqual(routing.config(self.root)['routes'], self.routes)
        routing.clear_override(self.root)
        routing.clear_override(self.root)   # clearing twice is harmless
        self.assertFalse(self.file().exists())
        self.assertEqual((self.root/'routing.json').read_bytes(), before)
        self.assertEqual(routing.effective_routes(self.root), self.routes)

    def test_set_rejects_bad_values_and_writes_nothing(self):
        for args in [('openai_subscription', 'claude-x', ''), ('unknown', 'gpt-x', ''),
                     ('openai_api', 'gpt-x', None), ('openai_api', 'gpt-x', '', time.time()-5), ('openai_api', 'gpt-x', '', True)]:
            self.assertRaises(ValueError, routing.set_override, self.root, *args)
        self.assertFalse(self.file().exists())

    def test_label_names_the_end(self):
        self.assertEqual(routing.override_label({'kind': 'openai_subscription', 'model': 'gpt-6.1-sol', 'expires': None}),
                         'Temporary override: gpt-6.1-sol \u00b7 ChatGPT subscription (until cleared)')
        self.assertIn('(until 20', routing.override_label({'kind': 'openai_api', 'model': 'gpt-x', 'expires': time.time()+60}))


class ClaudeBridge(unittest.TestCase):
    def test_only_owned_tools_and_durable_receipts(self):
        from tabularium.models import subscription_runtime as bridge
        import claude_agent_sdk as sdk
        with tempfile.TemporaryDirectory() as folder:
            messages=[{'role':'user','content':'Do the task'}]
            agent=NS(AGENT_DIR=Path(folder),RUNTIME_DIR=Path(folder),SYSTEM_PROMPT='Own persona',
                MAX_TOOL_ITERATIONS=4,_abort_requested={},get_tools=lambda _: [{'name':'read_memory','description':'read','input_schema':{'type':'object','properties':{}}}],
                _background_boundary=Mock(return_value=[]),_prepare_request_context=lambda m,c:m,
                _sanitise_tool_history=lambda m:m,trim_history=lambda m,c,attach=True:m,
                save_conversation=Mock(),execute_tool=Mock(return_value='Completed, receipt 123'),
                _inbox=NS(progress=Mock(),record_event=Mock()),_background=NS(newest=lambda c: 0, activated_since=lambda c, t: False),BACKGROUND_TASK_ID='')
            captured={}
            def server(name,version,tools):
                captured['tools']=tools
                return {}
            async def query(prompt,options):
                captured['options']=options
                await captured['tools'][0].handler({})
                yield sdk.ResultMessage(subtype='success',duration_ms=1,duration_api_ms=1,is_error=False,num_turns=1,session_id='fake',result='{"reply": "Done"}',structured_output={'reply':'Done'})
            with patch.object(bridge,'find_cli',return_value='fake.exe'),patch.object(bridge,'auth_status',return_value={'loggedIn':True,'authMethod':'claude.ai'}),patch.object(sdk,'create_sdk_mcp_server',side_effect=server),patch.object(sdk,'query',side_effect=query):
                self.assertEqual(bridge.run_claude(agent,messages,1,'claude-test'),'Done')
            self.assertEqual(captured['options'].tools,[])
            self.assertEqual(captured['options'].output_format['schema']['required'],['reply', 'modality', 'work', 'task_outcome', 'question', 'decision_task_id', 'decision_id', 'status_claims', 'correction', 'answers', 'request', 'not_correction', 'citations'])   # declared reply field
            self.assertEqual(captured['options'].env['ANTHROPIC_API_KEY'],'')
            self.assertEqual(captured['options'].allowed_tools,['mcp__agent__read_memory'])
            self.assertEqual(messages[1]['content'][0]['id'],messages[2]['content'][0]['tool_use_id'])
            self.assertEqual(messages[2]['content'][0]['content'],'Completed, receipt 123')
            agent.execute_tool.assert_called_once()
            self.assertEqual(agent.save_conversation.call_count,2)  # receipts persisted; final draft waits for verification

    def test_api_login_is_not_accepted_as_subscription(self):
        from tabularium.models import subscription_runtime as bridge
        agent=NS()
        with patch.object(bridge,'find_cli',return_value='fake.exe'),patch.object(bridge,'long_lived_token',return_value=''),\
             patch.object(bridge,'auth_status',return_value={'loggedIn':True,'authMethod':'api_key'}):   # no long-lived token on this machine either
            with self.assertRaises(routing.Unavailable):
                bridge.run_claude(agent,[],1,'claude-test')


if __name__=='__main__':
    unittest.main()
