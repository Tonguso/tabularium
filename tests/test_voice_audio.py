"""Optional integration tests against LiveKit's real local audio sink and WebRTC processing."""
import asyncio
import importlib.util
import os
import unittest

AVAILABLE = bool(importlib.util.find_spec('livekit') and importlib.util.find_spec('sherpa_onnx') and os.environ.get('COORDINATOR_VOICE_WAKE_MODEL'))


@unittest.skipUnless(AVAILABLE, 'Run in the isolated voice environment for LiveKit audio tests')
class VoiceAudio(unittest.IsolatedAsyncioTestCase):
    async def test_rendered_audio_finishes_only_after_playout(self):
        from livekit import rtc
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, RATE
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        pcm = b'\x00\x08' * 160
        await device.output.capture_frame(rtc.AudioFrame(pcm, RATE, 1, 160))
        device.output.flush()
        self.assertEqual(device.exchange(bytes(320)), pcm)
        event = await asyncio.wait_for(device.output.wait_for_playout(), 1)
        self.assertFalse(event.interrupted)
        self.assertGreater(event.playback_position, 0)

    async def test_interruption_discards_queued_audio_instead_of_replaying_it(self):
        from livekit import rtc
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, RATE
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        pcm = b'\x00\x08' * 160
        for i in range(5):
            await device.output.capture_frame(rtc.AudioFrame(pcm, RATE, 1, 160))
        self.assertEqual(device.exchange(bytes(320)), pcm)
        device.output.clear_buffer()
        event = await asyncio.wait_for(device.output.wait_for_playout(), 1)
        self.assertTrue(event.interrupted)
        self.assertEqual(device.exchange(bytes(320)), bytes(320))

    async def test_activation_audio_is_consumed_locally_not_forwarded_as_a_request(self):
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import Microphone
        class Wake:
            tail_samples, count = 160, 0
            def process(self, pcm):
                self.count += 1
                return self.count == 3
        gate = VoiceGate()
        mic = Microphone(gate, Wake())
        self.addCleanup(setattr, mic, 'closed', True)
        for sample in (1, 2, 3):
            mic.frames.put_nowait(bytes([sample, 0]) * 160)
        # While sleeping only silence reaches cloud STT. On activation the two
        # wake-word frames are consumed locally; the request frame is retained.
        self.assertEqual(bytes((await mic.__anext__()).data), bytes(320))
        self.assertEqual(bytes((await mic.__anext__()).data), bytes(320))
        self.assertEqual(bytes((await mic.__anext__()).data), b'\x03\x00' * 160)

    async def test_local_wake_has_audible_feedback_without_cloud_speech(self):
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        device.acknowledge()
        output = b''.join(device.exchange(bytes(320)) for _ in range(30))
        self.assertNotEqual(output, bytes(len(output)))
        self.assertEqual(device.output.captured_playout_segments, 0)

    async def test_only_final_transcript_events_enter_coordinator_and_empty_events_do_not_dismiss(self):
        from livekit.agents import AgentSession, UserInputTranscribedEvent
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import VoiceAgent
        class Bridge:
            def __init__(self): self.received, self.dismissals = [], 0
            def enqueue(self, text): self.received.append(text); return 'fixture'
            def dismiss(self): self.dismissals += 1
        gate = VoiceGate()
        gate.wake()
        bridge = Bridge()
        session = AgentSession(llm=None, turn_handling={'turn_detection': 'manual'})
        try:
            await session.start(agent=VoiceAgent(bridge, gate), record=False)
            session.emit('user_input_transcribed', UserInputTranscribedEvent(transcript='partial', is_final=False))
            session.emit('user_input_transcribed', UserInputTranscribedEvent(transcript='The actual question', is_final=True))
            session.emit('user_input_transcribed', UserInputTranscribedEvent(transcript='', is_final=True))
            self.assertEqual(bridge.received, ['The actual question'])
            self.assertEqual(bridge.dismissals, 0)
        finally:
            await session.aclose()

    async def test_hardware_callback_does_not_run_audio_processing(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        processed = threading.Event()
        threads = []
        class Processing:
            def set_stream_delay_ms(self, value): pass
            def process_reverse_stream(self, frame): pass
            def process_stream(self, frame):
                threads.append(threading.get_ident())
                processed.set()
        class Stream:
            latency = (.01, .01)
            def __init__(self, **kwargs): self.callback = kwargs['callback']
            def start(self): pass
            def stop(self): pass
            def close(self): pass
        device.apm = Processing()
        replacement = patch('sounddevice.RawStream', Stream)
        replacement.start()
        self.addCleanup(replacement.stop)
        device.start()
        callback_thread = threading.get_ident()
        device.stream.callback(bytes(320), bytearray(320), 160, None, SimpleNamespace(input_overflow=False))
        self.assertTrue(await asyncio.to_thread(processed.wait, 1))
        self.assertNotEqual(threads[0], callback_thread)

    async def test_an_audio_gap_reopens_only_the_voice_session(self):
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        calls = []
        async def session(args, bridge):
            calls.append((args, bridge))
            if len(calls) == 1:
                raise voice.AudioGap('Known input discontinuity')
            return 'recovered'
        replacement = patch.object(voice, '_serve_session', session)
        replacement.start()
        self.addCleanup(replacement.stop)
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        args = SimpleNamespace(home=Path(temporary.name))
        self.assertEqual(await voice.serve(args), 'recovered')
        self.assertEqual([call[0] for call in calls], [args, args])
        self.assertIs(calls[0][1], calls[1][1])

    async def test_input_overflow_cannot_dispatch_a_late_partial_transcript(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from livekit.agents import AgentSession, UserInputTranscribedEvent
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, VoiceAgent
        class Bridge:
            def __init__(self): self.received = []
            def enqueue(self, text): self.received.append(text); return 'fixture'
            def dismiss(self): pass
        class Stream:
            latency = (.01, .01)
            def __init__(self, **kwargs): self.callback = kwargs['callback']
            def start(self): pass
            def stop(self): pass
            def close(self): pass
        gate = VoiceGate()
        gate.wake()
        device = AudioDevice(gate)
        self.addCleanup(device.close)
        replacement = patch('sounddevice.RawStream', Stream)
        replacement.start()
        self.addCleanup(replacement.stop)
        device.start()
        device.stream.callback(bytes(320), bytearray(320), 160, None, SimpleNamespace(input_overflow=True))
        bridge = Bridge()
        session = AgentSession(llm=None, turn_handling={'turn_detection': 'manual'})
        try:
            await session.start(agent=VoiceAgent(bridge, gate), record=False)
            session.emit('user_input_transcribed', UserInputTranscribedEvent(transcript='An incomplete action', is_final=True))
            self.assertEqual(bridge.received, [])
        finally:
            await session.aclose()

    async def test_stopping_voice_is_not_treated_as_an_audio_recovery(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        started = asyncio.Event()
        async def session(args, bridge):
            started.set()
            await asyncio.Event().wait()
        replacement = patch.object(voice, '_serve_session', session)
        replacement.start()
        self.addCleanup(replacement.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        task = asyncio.create_task(voice.serve(SimpleNamespace(home=Path(temporary.name))))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            self.fail('Stopping voice must propagate cancellation')
