"""Voice shares the coordinator's durable inbox and never executes an agent tool itself."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from tabularium.channels.voice import VoiceGate, VoiceBridge, spoken_telegram_notice


class VoiceChannel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        agent = self.home / 'coordinator'
        agent.mkdir()
        from tabularium.core.agent_runtime import DurableInbox
        from tabularium.records.outbox import Outbox
        self.inbox = DurableInbox(agent, lambda *a: None)
        self.outbox = Outbox(agent, lambda: self.fail('Voice must never call Telegram directly'))
        (self.home / 'dashboard').mkdir()
        (self.home / 'dashboard/csrf_token').write_text('fixture-only')
        self.bridge = VoiceBridge(self.home)
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID
        self.owner = OWNER_CHAT_ID

    def receive(self, value):
        self.assertEqual(value['agent'], 'coordinator')
        return self.inbox.accept_dashboard(
            value['client_id'], value['text'], value.get('decision_id'),
            channel=value.get('channel', 'voice'),
        )

    def test_background_speech_is_ignored_until_local_activation(self):
        now = [0]
        gate = VoiceGate(clock=lambda: now[0], idle_seconds=10, followup_seconds=180)
        self.assertIsNone(gate.heard('Buy something'))
        gate.wake()
        self.assertEqual(gate.heard('what is running?'), 'what is running?')
        # One wake carries one request.
        self.assertIsNone(gate.heard('Background speech after unverified question'))
        gate.wake()
        now[0] = 11
        self.assertFalse(gate.active)

    def test_one_wake_carries_one_request_and_the_microphone_stays_closed_while_the_coordinator_works(self):
        now = [0]
        gate = VoiceGate(clock=lambda: now[0], idle_seconds=25, followup_seconds=8)
        gate.wake()
        gate.utterance_accepted()
        self.assertFalse(gate.active)       # nothing more is captured while it is transcribed
        self.assertEqual(gate.heard('Pull up the equity basket returns.'), 'Pull up the equity basket returns.')
        # The owner turns to someone else in the room while the coordinator works, however long that takes.
        for later in (3, 20, 133):
            now[0] = later
            self.assertFalse(gate.active)
            self.assertIsNone(gate.heard('Did you buy the flowers?'))
        # The spoken reply reopens it for one follow-up, for seconds.
        gate.reply_finished()
        self.assertTrue(gate.active)
        gate.utterance_accepted()
        self.assertEqual(gate.heard('And exclude the small caps.'), 'And exclude the small caps.')
        self.assertFalse(gate.active)
        gate.reply_finished()
        now[0] += 9
        self.assertFalse(gate.active)

    def test_an_utterance_that_was_not_a_request_leaves_the_same_window_open(self):
        now = [0]
        gate = VoiceGate(clock=lambda: now[0], idle_seconds=25, followup_seconds=8)
        gate.wake()
        now[0] = 5
        gate.utterance_accepted()
        gate.utterance_dropped()            # a filler, noise, or the wake phrase alone
        self.assertTrue(gate.active)
        self.assertEqual(gate.until, 30)
        gate.utterance_accepted()
        gate.heard('The request')
        gate.reply_finished()
        gate.utterance_accepted()
        gate.utterance_dropped()
        self.assertEqual(gate.until, 13)

    def test_playback_never_opens_the_microphone_or_renews_capture(self):
        gate = VoiceGate()
        gate.speaking = True
        self.assertFalse(gate.active)
        self.assertIsNone(gate.heard('Background television'))
        gate.wake()
        self.assertEqual(gate.heard('The actual question'), 'The actual question')
        self.assertFalse(gate.active)
        self.assertIsNone(gate.heard('Another background sentence'))

    def test_durable_receipt_reconciles_a_lost_http_ack_without_posting_again(self):
        self.bridge.enqueue('Already accepted, acknowledgment lost')
        entry = dict(self.bridge.state.data['pending'][0])
        self.assertEqual(entry['channel'], 'voice')
        receipt = self.receive(entry)

        def unavailable(value):
            raise AssertionError('Do not repost accepted work just to obtain an acknowledgment')

        self.bridge.flush(unavailable)
        self.assertEqual(self.bridge.state.data['pending'], [])
        self.assertEqual(self.bridge.state.data['last_receipt']['job'], receipt['job'])

    def test_flush_is_backward_compatible_with_dashboard_channel_receipts(self):
        self.bridge.enqueue('Works with live pre-upgrade dashboard process too')
        entry = dict(self.bridge.state.data['pending'][0])
        # Simulate older dashboard storing channel='dashboard' by rewriting payload channel in inbox
        receipt = self.inbox.accept_dashboard(entry['client_id'], entry['text'], channel='dashboard')
        db = sqlite3.connect(self.inbox.database)
        try:
            raw = json.loads(db.execute('SELECT payload FROM jobs WHERE id=?', (receipt['job'],)).fetchone()[0])
            raw['channel'] = 'dashboard'
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(raw), receipt['job']))
            db.commit()
        finally:
            db.close()
        self.bridge.flush(lambda value: receipt)
        self.assertEqual(self.bridge.state.data['pending'], [])

    def test_empty_transcript_and_dismissal_do_not_create_requests(self):
        gate = VoiceGate()
        gate.wake()
        self.assertIsNone(gate.heard(''))
        self.assertIsNone(gate.heard('Stop listening'))
        self.assertFalse(gate.active)
        self.assertIsNone(gate.heard('continue'))
        gate.wake()
        self.assertEqual(gate.heard('检查之前的任务'), '检查之前的任务')

    def test_transcript_enters_existing_inbox_with_voice_channel_and_handler(self):
        self.bridge.enqueue('Check the task we discussed on Telegram')
        self.bridge.flush(self.receive)
        db = sqlite3.connect(self.inbox.database)
        try:
            row = db.execute('SELECT handler,payload,status FROM jobs').fetchone()
        finally:
            db.close()
        payload = json.loads(row[1])
        self.assertEqual(row[0], 'handle_message')
        self.assertEqual(payload['channel'], 'voice')
        self.assertEqual(payload['text'], 'Check the task we discussed on Telegram')
        self.assertEqual(row[2], 'pending')
        self.assertEqual(self.bridge.state.data['pending'], [])

    def test_lost_acknowledgment_and_process_restart_cannot_duplicate_request(self):
        self.bridge.enqueue('Continue the same task')

        def lost_ack(value):
            self.receive(value)
            raise ConnectionError('response lost after accepting')

        self.assertRaises(ConnectionError, self.bridge.flush, lost_ack)
        recovered = VoiceBridge(self.home)
        recovered.flush(self.receive)
        db = sqlite3.connect(self.inbox.database)
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
        finally:
            db.close()
        self.assertEqual(recovered.state.data['pending'], [])

    def test_interruption_changes_playback_only_and_never_cancels_agent_work(self):
        self.bridge.enqueue('Keep working on the task')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner, ['The task is running'], channel='voice', original='The task is running', job=1, modality='voice')
        reply = self.bridge.replies()[0]
        self.bridge.begin_playback(reply)
        self.bridge.end_playback('interrupted')
        recovered = VoiceBridge(self.home)
        self.assertEqual(recovered.replies(), [])
        self.assertEqual(recovered.state.data['playback']['status'], 'interrupted')
        db = sqlite3.connect(self.inbox.database)
        try:
            self.assertEqual(db.execute('SELECT status FROM jobs').fetchone()[0], 'pending')
        finally:
            db.close()

    def test_crash_during_speech_does_not_claim_completed_playback(self):
        self.bridge.enqueue('A question')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner, ['Saved in the same conversation'], channel='voice', original='Saved in the same conversation', job=1, modality='voice')
        self.bridge.begin_playback(self.bridge.replies()[0])
        recovered = VoiceBridge(self.home)
        self.assertEqual(recovered.state.data['playback']['status'], 'interrupted')
        self.assertEqual(recovered.replies(), [])

    def test_previous_history_and_telegram_notifications_are_not_spoken_unsolicited(self):
        self.outbox.put(self.owner, ['Old response'], channel='voice', original='Old response', job=1, modality='voice')
        fresh_state = self.home / 'fresh-state.json'
        fresh = VoiceBridge(self.home, state_path=fresh_state)
        db = sqlite3.connect(self.outbox.path)
        try:
            db.execute("INSERT INTO outbox(chat,text,first,channel,original,job,created) VALUES (1,'Other notification',1,'telegram','Other notification',2,0)")
            db.commit()
        finally:
            db.close()
        self.assertEqual(fresh.replies(), [])

    def test_external_endpoint_cannot_receive_dashboard_credentials(self):
        self.assertRaises(ValueError, VoiceBridge, self.home, url='https://example.com')

    def test_replies_from_another_chat_cannot_be_spoken(self):
        self.bridge.enqueue('A question')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner + 1, ['Not for this owner'], channel='voice', original='Not for this owner', job=9)
        self.assertEqual(self.bridge.replies(), [])

    def test_an_unrelated_inbox_receipt_cannot_acknowledge_a_voice_request(self):
        self.bridge.enqueue('The actual request')
        other = self.inbox.accept_dashboard('unrelated', 'Something else')
        self.assertRaises(ValueError, self.bridge.flush, lambda value: other)
        self.assertEqual(len(self.bridge.state.data['pending']), 1)

    def test_yes_binds_only_to_a_question_that_finished_playing(self):
        self.bridge.enqueue('Ask me')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner, ['Run the parked action?'], decision=42, channel='voice',
                        original='Run the parked action?', job=1, modality='voice')
        self.bridge.begin_playback(self.bridge.replies()[0])
        self.bridge.end_playback('spoken')
        self.bridge.enqueue('Yes.')
        self.bridge.flush(self.receive)
        db = sqlite3.connect(self.inbox.database)
        try:
            payload = json.loads(db.execute('SELECT payload FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0])
        finally:
            db.close()
        self.assertEqual(payload.get('decision_id'), 42)

    def test_interrupted_question_cannot_authorize_an_action(self):
        self.bridge.enqueue('Ask me')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner, ['Run the parked action?'], decision=42, channel='voice',
                        original='Run the parked action?', job=1, modality='voice')
        self.bridge.begin_playback(self.bridge.replies()[0])
        self.bridge.end_playback('interrupted')
        self.assertRaises(ValueError, self.bridge.enqueue, 'Yes')

    def test_unbound_approval_words_never_reach_the_agent(self):
        for text in ['yes', 'no', 'okay', 'go']:
            self.assertRaises(ValueError, self.bridge.enqueue, text)
        self.assertEqual(self.bridge.state.data['pending'], [])

    def test_silent_side_speech_settles_pending_turn_without_speaking(self):
        gate = VoiceGate(clock=lambda: 250)
        self.bridge.enqueue('Hey Honey pass the salt')
        self.bridge.flush(self.receive)
        self.outbox.put(self.owner, ['(unaddressed side speech)'], channel='voice',
                        original='(unaddressed side speech)', job=1, modality='silent')
        db = sqlite3.connect(self.inbox.database)
        try:
            db.execute("UPDATE jobs SET status='done'")
            db.commit()
        finally:
            db.close()
        reply = self.bridge.replies()[0]
        self.assertEqual(reply['modality'], 'silent')
        self.bridge.begin_playback(reply)
        self.bridge.end_playback('silent')
        self.assertFalse(self.bridge.can_play(gate))

    def test_spoken_telegram_notice_matches_reply_language(self):
        self.assertEqual(spoken_telegram_notice('NVDA 12.4%, MSFT 9.1%'), "I've sent that to your Telegram.")
        self.assertEqual(spoken_telegram_notice('以下是详细持仓表格：'), '已经发到你的 Telegram 了。')

    def test_reply_after_133_seconds_is_still_delivered_when_microphone_is_asleep(self):
        now = [0]
        gate = VoiceGate(clock=lambda: now[0])
        gate.wake()
        self.bridge.enqueue('What is two plus two?')
        self.bridge.flush(self.receive)
        now[0] = 250
        self.assertFalse(gate.active)
        self.outbox.put(self.owner, ['Four.'], channel='voice', original='Four.', job=1, modality='voice')
        self.assertTrue(self.bridge.can_play(gate))
        self.assertEqual(self.bridge.replies()[0]['text'], 'Four.')
        db = sqlite3.connect(self.inbox.database)
        try:
            db.execute("UPDATE jobs SET status='done'")
            db.commit()
        finally:
            db.close()
        self.bridge.begin_playback(self.bridge.replies()[0])
        self.bridge.end_playback('spoken')
        self.assertFalse(self.bridge.can_play(gate))

    def test_a_final_transcript_from_gated_audio_survives_capture_window_expiry(self):
        now = [0]
        gate = VoiceGate(clock=lambda: now[0])
        gate.wake()
        now[0] = 133
        self.assertFalse(gate.active)
        self.assertEqual(gate.heard('The fully transcribed question'), 'The fully transcribed question')

    def test_audio_recovery_cannot_start_a_second_concurrent_inbox_flush(self):
        import threading
        entered, release, overlap = threading.Event(), threading.Event(), threading.Event()
        calls, failures = [], []
        self.bridge.enqueue('One request across audio recovery')

        def post(value):
            calls.append(value['client_id'])
            if len(calls) == 1:
                entered.set()
                release.wait(2)
            else:
                overlap.set()
            return self.receive(value)

        def flush():
            try:
                self.bridge.flush(post)
            except Exception as exc:
                failures.append(exc)

        first, second = threading.Thread(target=flush), threading.Thread(target=flush)
        first.start()
        self.assertTrue(entered.wait(1))
        try:
            second.start()
            concurrent = overlap.wait(.2)
        finally:
            release.set()
            first.join(3)
            second.join(3)
        self.assertFalse(concurrent)
        self.assertEqual(failures, [])
        self.assertEqual(len(calls), 1)


class AudioSelection(unittest.TestCase):
    def test_saved_device_identity_survives_index_reordering(self):
        from tabularium.channels.voice import resolve_audio_devices
        apis = [{'name': 'Windows WASAPI'}]
        mic = dict(name='Desk microphone', hostapi=0, max_input_channels=2, max_output_channels=0)
        speaker = dict(name='Desk speaker', hostapi=0, max_input_channels=0, max_output_channels=2)
        saved = dict(input=dict(name='Desk microphone', api='Windows WASAPI'),
                     output=dict(name='Desk speaker', api='Windows WASAPI'))
        self.assertEqual(resolve_audio_devices(saved, [speaker, mic], apis), (1, 0))
        self.assertRaises(ValueError, resolve_audio_devices, saved, [speaker], apis)
        self.assertRaises(ValueError, resolve_audio_devices, saved, [mic, dict(mic), speaker], apis)

    def test_wrong_direction_and_cross_host_pairs_are_not_silently_used(self):
        from tabularium.channels.voice import resolve_audio_devices
        apis = [{'name': 'MME'}, {'name': 'Windows WASAPI'}]
        devices = [dict(name='Desk', hostapi=0, max_input_channels=1, max_output_channels=0),
                   dict(name='Screen', hostapi=1, max_input_channels=0, max_output_channels=2)]
        saved = dict(input=dict(name='Desk', api='MME'), output=dict(name='Screen', api='Windows WASAPI'))
        self.assertRaises(ValueError, resolve_audio_devices, saved, devices, apis)
        saved['output'] = dict(name='Desk', api='MME')
        self.assertRaises(ValueError, resolve_audio_devices, saved, devices, apis)

    def test_visual_text_classifier_separates_conversational_prose_from_tables_and_metrics(self):
        from tabularium.channels.voice import needs_visual_text
        # Conversational prose (even mentioning two clock times) should be spoken aloud, not hidden behind a notice.
        conversational = (
            'I hear this one, sir. "Can you hear me" and this message both came through as words. '
            'The two before them, at 22:21 and 22:24, did not. Say it again and I will pick it up.'
        )
        self.assertFalse(needs_visual_text(conversational))
        self.assertFalse(needs_visual_text('All three background jobs are running smoothly right now.'))
        # Structured / dense / visual content belongs on Telegram with a brief spoken notice.
        self.assertTrue(needs_visual_text('NVDA 12.4%\nMSFT 9.8%'))
        self.assertTrue(needs_visual_text('| Col | Type |\n| --- | --- |\n| id | int |'))
        self.assertTrue(needs_visual_text('- First item\n- Second item'))
        self.assertTrue(needs_visual_text('Run `pytest -q` in the repo root.'))
        self.assertTrue(needs_visual_text('See https://example.com/report for details.'))
        self.assertTrue(needs_visual_text('[Sent photo: chart.png]'))
