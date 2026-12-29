import tempfile
import unittest
from pathlib import Path

from tabularium.core.context_window import wire_size
from tabularium.core.request_context import RequestContext


class _Agent(RequestContext):
    STEP_CEILING_BYTES = 60_000

    def __init__(self, root):
        self.AGENT_DIR = Path(root)
        self._episode_reads = {}

    def _episode_state(self, chat_id):
        return self._episode_reads.setdefault(chat_id, {"seq": 0, "spans": {}, "skills": {}, "instructed": set()})


def _pair(n, size=4_000):
    use = {"role": "assistant", "content": [{"type": "tool_use", "id": f"t{n}", "name": "read_file", "input": {"path": f"p{n}"}}]}
    result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{n}", "content": f"r{n} " + "x" * size}]}
    return [use, result]


class BoundRequestKeepsItsCut(unittest.TestCase):
    def test_second_step_extends_the_first_cut(self):
        with tempfile.TemporaryDirectory() as root:
            agent = _Agent(root)
            skill = [{"role": "assistant", "content": [{"type": "tool_use", "id": "s1", "name": "skill", "input": {"name": "m"}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "s1", "content": "rule " * 16_000}]}]
            messages = [{"role": "user", "content": "brief"}, {"role": "assistant", "content": "ok"}] + skill
            for n in range(20):
                messages += _pair(n)
            first = agent._bound_request(messages, 1)
            self.assertGreater(wire_size(first), agent.STEP_CEILING_BYTES)
            step = list(first) + _pair(100) + _pair(101)
            second = agent._bound_request(step, 1)
            self.assertEqual(second[:len(first)], first)


if __name__ == "__main__":
    unittest.main()
