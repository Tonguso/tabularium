import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import test_lesson_a4bfe39cbb59c56e as lesson


class StagedActions(unittest.TestCase):
    def setUp(self):
        case = lesson.StagedDependentOnStoppedUpstreamTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.store, self.tid = case.store, case.tid
        self.agent = lesson.make_agent('coordinator', Path(case.tmp.name) / 'coordinator')
        self.agent._background = self.store
        self.store.record_submission('up-1', self.tid, 'cal', 'research', 1000, lesson.WORK)
        self.store.status_checker = lambda agent, rid: 'partial'
        self.store.refresh_delegations(self.tid)

    def act(self, action):
        return json.loads(self.agent.tool_delegate(action=action, agent='cal', chat_id=1, task_id=self.tid, request_id='down-1', _runner=self.fail))

    def test_resume_submits_with_inputs_once(self):
        requests = []
        def capture(argv):
            self.assertEqual(argv[3:5], ['cal', 'submit'])
            requests.append(json.loads(Path(argv[-1]).read_text(encoding='utf-8')))
            return SimpleNamespace(returncode=0)
        self.store._chain_runner = capture
        self.assertEqual(self.act('resume')['status'], 'submitted')
        self.assertFalse(self.store.force_dispatch_staged(self.tid, 'down-1'))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['upstream_inputs'][0]['request_id'], 'up-1')
        self.assertEqual(self.store.delegations(self.tid)[-1]['status'], 'submitted')

    def test_cancel_drops_staged_request_locally(self):
        self.assertEqual(self.act('cancel')['status'], 'cancelled')
        self.assertEqual(self.store.delegations(self.tid)[-1]['status'], 'cancelled')

    def test_blocked_upstream_cancels(self):
        self.store.status_checker = lambda agent, rid: 'blocked'
        self.store.refresh_delegations(self.tid)
        self.assertEqual(self.store.delegations(self.tid)[-1]['status'], 'cancelled')
