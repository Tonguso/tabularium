"""Voice is a first-class third platform alongside Telegram and Dashboard, sharing one conversation."""
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tabularium.channels.voice import VoiceGate
from tabularium.channels.voice_livekit import is_stt_hallucination


class ConversationTurns(unittest.TestCase):
    def test_a_followup_is_one_utterance_in_a_short_window_after_the_reply(self):
        now = [1]
        gate = VoiceGate(clock=lambda: now[0], followup_seconds=8)
        gate.wake()
        self.assertEqual(gate.heard('First question'), 'First question')
        self.assertFalse(gate.active)
        gate.reply_finished()
        self.assertTrue(gate.active)
        self.assertTrue(gate.followup)
        self.assertEqual(gate.heard('The follow-up'), 'The follow-up')
        self.assertIsNone(gate.heard('A second sentence, said to someone else'))
        gate.reply_finished()
        now[0] += 9
        self.assertFalse(gate.active)

    def test_speaking_mutes_capture_and_explicit_dismissal_closes_session(self):
        gate = VoiceGate()
        gate.reply_finished()
        gate.speaking = True
        self.assertFalse(gate.active)
        self.assertIsNone(gate.heard('Background while speaking'))
        gate.speaking = False
        self.assertIsNone(gate.heard('Stop listening'))
        self.assertFalse(gate.active)
        self.assertFalse(gate.followup)

    def test_stt_hallucination_filter_drops_junk_and_fillers_but_keeps_short_answers(self):
        for junk in ('', '   ', '...', 'uh', 'um', '嗯', '啊', 'Thank you for watching.',
                     'Subtitles by Amara.org community', '请不吝点赞 订阅 转发 打赏'):
            self.assertTrue(is_stt_hallucination(junk), junk)
        for real in ('Yes', 'No', 'Okay', '好的', '继续', 'Check NVDA'):
            self.assertFalse(is_stt_hallucination(real), real)


class VoiceDelivery(unittest.TestCase):
    def setUp(self):
        from tests.agent_harness import make_agent
        from tabularium.core.agent_runtime import DurableInbox
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.agent = make_agent('coordinator', self.root)
        self.agent.bot = Mock()
        self.agent.bot.send_message.return_value.message_id = 123
        self.agent._inbox = DurableInbox(self.agent.RUNTIME_DIR, Mock())
        self.chat = OWNER_CHAT_ID

    def address(self, client='voice-test', text='Explain the chart', channel=None):
        ch = channel or ('voice' if client.startswith('voice-') else 'dashboard')
        receipt = self.agent._inbox.accept_dashboard(client, text, channel=ch)
        self.agent._inbox.local.job = receipt['job']
        self.agent._inbox.local.message_id = receipt['message_id']
        self.agent._inbox.local.turn_messages = [(receipt['message_id'], text)]
        return receipt

    def row(self):
        db = sqlite3.connect(self.agent.outbox().path)
        db.row_factory = sqlite3.Row
        try:
            return dict(db.execute('SELECT * FROM outbox ORDER BY id DESC LIMIT 1').fetchone())
        finally:
            db.close()

    def test_chart_attachment_goes_to_telegram_and_records_in_dashboard_voice_log(self):
        from PIL import Image
        from tabularium.channels.messaging import conversation
        self.address(text='Show the chart and its exact data')
        path = self.root / 'chart.png'
        Image.new('RGB', (40, 30), 'white').save(path)
        outcome = self.agent.tool_send_photo(self.chat, path=str(path), caption='Routing test chart')
        self.assertEqual(outcome, 'Photo sent.')
        self.agent.bot.send_photo.assert_called_once()
        row = self.row()
        self.assertEqual(row['channel'], 'voice')
        self.assertEqual(row['modality'], 'text')
        self.assertIn('chart.png', row['original'])
        msgs = conversation(self.agent.RUNTIME_DIR, self.chat)['messages']
        out_msgs = [m for m in msgs if m['role'] == 'assistant']
        self.assertEqual(out_msgs[-1]['channel'], 'voice')

    def test_declared_text_from_voice_goes_to_telegram_AND_is_visible_on_dashboard(self):
        from tabularium.core.reply_envelope import Reply
        from tabularium.channels.messaging import conversation
        self.address(text='Give me the exact basket weights table')
        self.agent.send_message(self.chat, Reply('NVDA 12.4%\nMSFT 9.8%\nAVGO 7.1%', modality='text'))
        row = self.row()
        self.assertEqual((row['channel'], row['modality'], row['status']), ('telegram', 'text', 'sent'))
        self.agent.bot.send_message.assert_called_once()
        # Crucially: also projected onto Dashboard Messaging as voice -> telegram!
        msgs = conversation(self.agent.RUNTIME_DIR, self.chat)['messages']
        assistant_msgs = [m for m in msgs if m['role'] == 'assistant']
        self.assertEqual(len(assistant_msgs), 1)
        self.assertEqual(assistant_msgs[0]['channel'], 'voice')
        self.assertEqual(assistant_msgs[0]['delivered_to'], 'telegram')
        self.assertIn('NVDA 12.4%', assistant_msgs[0]['text'])

    def test_conversational_reply_is_saved_as_voice_for_pc_without_telegram_spam(self):
        from tabularium.core.reply_envelope import Reply
        from tabularium.channels.messaging import conversation
        self.address(text='How are things looking?')
        self.agent.send_message(self.chat, Reply('All tasks are green right now.', modality='voice'))
        row = self.row()
        self.assertEqual((row['channel'], row['modality'], row['status']), ('voice', 'voice', 'sent'))
        self.agent.bot.send_message.assert_not_called()
        msgs = conversation(self.agent.RUNTIME_DIR, self.chat)['messages']
        assistant_msgs = [m for m in msgs if m['role'] == 'assistant']
        self.assertEqual(assistant_msgs[0]['channel'], 'voice')
        self.assertIsNone(assistant_msgs[0]['delivered_to'])

    def test_silent_modality_stays_off_telegram_and_dashboard_transcript(self):
        from tabularium.core.reply_envelope import reply
        from tabularium.channels.messaging import conversation
        self.address(text='Coffee please, no sugar')
        parsed = reply({'reply': '', 'modality': 'silent', 'answers': [-1]})
        self.assertEqual(parsed.modality, 'silent')
        self.agent.send_message(self.chat, parsed)
        self.agent.bot.send_message.assert_not_called()
        msgs = conversation(self.agent.RUNTIME_DIR, self.chat)['messages']
        assistant_msgs = [m for m in msgs if m['role'] == 'assistant']
        self.assertEqual(assistant_msgs, [])

    def test_dashboard_text_stays_dashboard_and_is_not_a_voice_request(self):
        from tabularium.core.reply_envelope import Reply
        self.address('dashboard-test', channel='dashboard')
        self.agent.send_message(self.chat, Reply('A readable table', modality='text'))
        self.assertEqual(self.row()['channel'], 'dashboard')
        self.agent.bot.send_message.assert_not_called()

    def test_voice_telegram_dashboard_share_history_platform_tags_and_recall(self):
        from tabularium.channels.messaging import decode, conversation
        from tabularium.core.reply_envelope import Reply
        self.agent._run_turn_with_guard = Mock(return_value=Reply('I remember across all three platforms.', modality='voice'))
        self.agent.maybe_speak = Mock()
        from telebot.types import Message
        telegram = Message.de_json({
            'message_id': 7001, 'date': 1700000000,
            'chat': {'id': self.chat, 'type': 'private'},
            'from': {'id': self.chat, 'is_bot': False, 'first_name': 'Owner'},
            'text': 'The project is Orchard.',
        })
        self.agent._inbox.local.message_id = 7001
        self.agent._inbox.local.turn_messages = [(7001, telegram.text)]
        self.agent.handle_message(telegram)
        for client, ch, text in [
            ('voice-second', 'voice', 'Its budget is twelve.'),
            ('dashboard-third', 'dashboard', 'Keep the same project.'),
        ]:
            receipt = self.address(client, text, channel=ch)
            db = sqlite3.connect(self.agent._inbox.database)
            try:
                payload = json.loads(db.execute('SELECT payload FROM jobs WHERE id=?', (receipt['job'],)).fetchone()[0])
            finally:
                db.close()
            self.agent.handle_message(decode(payload))
        history = self.agent.load_conversation(self.chat)
        saved = json.dumps(history)
        # All three platforms share one conversation history with explicit origin tags!
        self.assertIn('[Incoming message 7001]', saved)
        self.assertIn('[Incoming voice message -', saved)
        self.assertIn('[Incoming dashboard message -', saved)
        self.assertIn('The project is Orchard.', saved)
        self.assertIn('Its budget is twelve.', saved)
        self.assertIn('Keep the same project.', saved)
        self.assertNotIn('Choose `modality`', saved)
        self.assertIn('twelve', json.dumps(self.agent._recall.search(self.chat, 'twelve')))
        rows = conversation(self.agent.RUNTIME_DIR, self.chat)['messages']
        voice_in = [r for r in rows if r.get('client_id') == 'voice-second']
        dash_in = [r for r in rows if r.get('client_id') == 'dashboard-third']
        self.assertEqual(len(voice_in), 1)
        self.assertEqual(voice_in[0]['channel'], 'voice')
        self.assertEqual(dash_in[0]['channel'], 'dashboard')
        # Telegram .ogg voice note synthesis ran ONLY for the Telegram message, never for voice or dashboard!
        self.agent.maybe_speak.assert_called_once()

    def test_telegram_retry_keeps_declared_modality_without_copying_the_transcript(self):
        from tabularium.core.reply_envelope import Reply
        self.address(text='This is my private spoken question')
        self.agent.bot.send_message.side_effect = [ConnectionError('offline'), Mock(message_id=123)]
        self.agent.send_message(self.chat, Reply('The chart is attached.', modality='text'))
        row = self.row()
        self.assertEqual((row['modality'], row['status']), ('text', 'pending'))
        self.agent.outbox().flush()
        self.assertEqual(self.row()['status'], 'sent')
        for call in self.agent.bot.send_message.call_args_list:
            self.assertNotIn('private spoken question', call.kwargs['text'])

    def test_full_telegram_message_remains_pending_when_a_later_chunk_has_failed(self):
        from tabularium.channels.voice import VoiceBridge
        home = self.root / 'voice-fixture'
        agent_root = home / 'coordinator'
        agent_root.mkdir(parents=True)
        from tabularium.records.outbox import Outbox
        box = Outbox(agent_root, lambda: self.agent.bot)
        self.agent.bot.send_message.side_effect = [Mock(message_id=123), ConnectionError('offline')]
        box.put(self.chat, ['first chunk', 'last chunk'], channel='telegram', original='Full table', modality='text')
        bridge = VoiceBridge(home)
        bridge.state.data['cursor'] = 0
        bridge.state.data['last_receipt'] = {'chat': self.chat}
        self.assertEqual(bridge.replies()[0]['status'], 'pending')
        self.agent.bot.send_message.side_effect = None
        box.flush()
        self.assertEqual(bridge.replies()[0]['status'], 'sent')


@unittest.skipUnless(importlib.util.find_spec('sherpa_onnx') and os.environ.get('VOICE_SPEAKER_MODEL'),
                     'Requires optional local speaker model')
class LocalSpeaker(unittest.TestCase):
    def test_silence_cannot_enrol_or_match_and_reset_erases_reference(self):
        import numpy as np
        from tabularium.channels.voice_livekit import SpeakerCheck
        check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
        self.assertFalse(check.accept(np.zeros(32000, dtype=np.float32), enrol=True))
        self.assertFalse(check.accept(np.zeros(32000, dtype=np.float32)))
        self.assertIsNone(check.reference)
        check.reference = np.ones(192)
        check.reset()
        self.assertIsNone(check.reference)


@unittest.skipUnless(importlib.util.find_spec('sherpa_onnx') and importlib.util.find_spec('sounddevice'),
                     'Requires voice audio dependencies')
class TranscriptionOwnership(unittest.IsolatedAsyncioTestCase):
    async def test_late_transcript_cannot_belong_to_a_new_wake(self):
        import asyncio
        import numpy as np
        from types import SimpleNamespace
        from tabularium.channels.voice_livekit import VoiceAgent
        gate = VoiceGate()
        gate.wake()
        epoch = gate.epoch
        gate.utterance_accepted()
        release = asyncio.Event()

        async def recognize(buffer):
            await release.wait()
            return SimpleNamespace(alternatives=[SimpleNamespace(text='Old action')])

        bridge = SimpleNamespace(enqueue=Mock(), dismiss=Mock())
        agent = VoiceAgent(bridge, gate, stt_client=SimpleNamespace(recognize=recognize))
        task = asyncio.create_task(agent.transcribe(np.ones(16000, dtype=np.float32), epoch))
        await asyncio.sleep(0)
        gate.wake()
        release.set()
        await task
        bridge.enqueue.assert_not_called()

    async def test_one_local_utterance_has_one_request_and_audio_error_invalidates_it(self):
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from tabularium.channels.voice_livekit import VoiceAgent
        gate = VoiceGate()
        gate.wake()
        gate.utterance_accepted()
        bridge = SimpleNamespace(enqueue=Mock(return_value='voice-test'), dismiss=Mock())
        client = SimpleNamespace(recognize=AsyncMock(return_value=SimpleNamespace(alternatives=[SimpleNamespace(text='The real question')])))
        agent = VoiceAgent(bridge, gate, stt_client=client)
        samples = np.ones(16000, dtype=np.float32)
        await agent.transcribe(samples, gate.epoch)
        await agent.transcribe(samples, gate.epoch)
        bridge.enqueue.assert_called_once_with('The real question')
        gate.wake()
        gate.utterance_accepted()
        gate.error = RuntimeError('lost audio')
        await agent.transcribe(np.ones(16000, dtype=np.float32), gate.epoch)
        self.assertEqual(bridge.enqueue.call_count, 1)


class SignedMessageCoverage(unittest.TestCase):
    def test_dict_and_json_provider_replies_cover_native_message_ids(self):
        from tabularium.core.reply_envelope import reply, answered, unanswered
        value = {'reply': 'Both received.', 'modality': 'text', 'answers': [-31, 71]}
        turn = [(-31, 'Voice request'), (71, 'Telegram follow-up')]
        for payload in (value, json.dumps(value)):
            result = reply(payload)
            self.assertEqual(result.answers, (-31, 71))
            self.assertEqual(answered(result, turn), turn)
            self.assertEqual(unanswered(result, turn), [])

    def test_declared_voice_answer_keeps_its_route_after_a_dashboard_followup(self):
        from tabularium.core.reply_envelope import Reply
        fixture = VoiceDelivery()
        fixture.setUp()
        try:
            voice = fixture.address()
            other = fixture.agent._inbox.accept_dashboard('later-dashboard', 'An unrelated request', channel='dashboard')
            fixture.agent._inbox.local.turn_messages = [
                (voice['message_id'], 'Voice data'),
                (other['message_id'], 'An unrelated request'),
            ]
            fixture.agent.send_message(fixture.chat, Reply('Exact value: 10.25', modality='text', answers=[voice['message_id']]))
            self.assertEqual(fixture.row()['channel'], 'telegram')
        finally:
            fixture.doCleanups()
