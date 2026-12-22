import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tabularium.core.self_checks import SelfChecks


class LessonDigestStaysOffTelegram(unittest.TestCase):
    def test_digest_not_sent_to_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_dir = Path(tmp) / 'coordinator'
            (agent_dir / 'task_state').mkdir(parents=True)
            fake = SimpleNamespace(AGENT_DIR=agent_dir, config=SimpleNamespace(role=SimpleNamespace(learns=True)), send_message=mock.Mock(return_value=True))
            with mock.patch('tabularium.learning.learning.awaiting_go', return_value='2 skill edit(s) await your go.'):
                SelfChecks.run_lesson_digest(fake)
            fake.send_message.assert_not_called()
            record = json.loads((agent_dir / 'task_state' / 'lesson_digest.json').read_text(encoding='utf-8'))
            self.assertFalse(record['sent'])


if __name__ == '__main__':
    unittest.main()
