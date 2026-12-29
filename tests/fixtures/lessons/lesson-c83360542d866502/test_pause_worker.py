import json
from unittest.mock import MagicMock, patch

from tabularium.core.engine import AgentRuntime, RunawayStop
from tabularium.records import background_runtime, lifecycle, task_cost


def test_pause_before_tool_and_resume(tmp_path):
    store = background_runtime.TaskStore(tmp_path)
    with store.db() as db:
        ident = lifecycle.born(db, 1, 'test', 'starting', '')
    folder = store.directory(ident)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'context.json').write_text(json.dumps({'contract': {'budget_effective_tokens': 100}}), encoding='utf-8')
    store.checkpoint(1, ident, 'first step', 'second step', ['proof.txt'])
    agent = MagicMock(BACKGROUND_TASK_ID=ident, RunawayStop=RunawayStop, SYSTEM_PROMPT='')
    agent.load_conversation.return_value = []
    agent.run_turn.side_effect = lambda messages, chat: AgentRuntime.execute_tool(agent, 'read_file', {}, chat)
    usage = dict(input_total=200, output=0, estimated_effective_tokens=200, estimate_incomplete=False, pending_tools=0)
    with patch('tabularium.agents.build', return_value=agent), patch.object(task_cost, 'spend', return_value=usage):
        background_runtime.worker(ident, tmp_path, store.role)
        assert store.get(ident)['status'] == 'capped'
        text = (folder / 'result.txt').read_text(encoding='utf-8')
        for part in ('first step', 'second step', 'proof.txt', '[Budget paused]', '"estimated_effective_tokens": 200'):
            assert part in text
        task_cost.set_target(folder, 300)
        assert task_cost.phase(folder) == 'work'
        assert store.move(ident, 'resume', 'queued')
