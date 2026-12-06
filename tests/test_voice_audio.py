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

    async def test_one_owned_transcript_enters_once_and_empty_input_is_not_a_request(self):
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import VoiceAgent
        class Bridge:
            def __init__(self): self.received, self.dismissals = [], 0
            def enqueue(self, text): self.received.append(text); return 'fixture'
            def dismiss(self): self.dismissals += 1
        gate = VoiceGate()
        gate.wake()
        gate.until, gate.transcribing = 0, True
        bridge = Bridge()
        client = SimpleNamespace(recognize=AsyncMock(return_value=SimpleNamespace(alternatives=[SimpleNamespace(text='The actual question')])))
        agent = VoiceAgent(bridge, gate, stt_client=client)
        await agent.transcribe(np.ones(16000, dtype=np.float32), gate.epoch)
        await agent.transcribe(np.ones(16000, dtype=np.float32), gate.epoch)
        self.assertEqual(bridge.received, ['The actual question'])
        client.recognize.assert_awaited_once()
        self.assertEqual(bridge.dismissals, 0)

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
        import numpy as np
        from unittest.mock import AsyncMock
        client = SimpleNamespace(recognize=AsyncMock())
        gate.transcribing = True
        await VoiceAgent(bridge, gate, stt_client=client).transcribe(np.ones(16000, dtype=np.float32), gate.epoch)
        self.assertEqual(bridge.received, [])
        client.recognize.assert_not_awaited()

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


    async def test_background_voice_activity_cannot_interrupt_the_saved_answer(self):
        from unittest.mock import patch
        from livekit.agents import AgentSession, UserStateChangedEvent
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import VoiceAgent
        class Bridge:
            def enqueue(self, text): raise AssertionError('No transcript expected')
        session = AgentSession(llm=None, turn_handling={'turn_detection': 'manual'})
        try:
            await session.start(agent=VoiceAgent(Bridge(), VoiceGate()), record=False)
            replacement = patch.object(session, 'interrupt')
            interrupted = replacement.start()
            try:
                session.emit('user_state_changed', UserStateChangedEvent(old_state='listening', new_state='speaking'))
                interrupted.assert_not_called()
            finally: replacement.stop()
        finally: await session.aclose()

    async def test_output_underrun_does_not_discard_valid_microphone_capture(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice
        class Stream:
            latency = (.01, .01)
            def __init__(self, **kwargs): self.callback = kwargs['callback']
            def start(self): pass
            def stop(self): pass
            def close(self): pass
        gate = VoiceGate(); gate.wake()
        device = AudioDevice(gate)
        self.addCleanup(device.close)
        replacement = patch('sounddevice.RawStream', Stream);replacement.start();self.addCleanup(replacement.stop)
        device.start()
        device.stream.callback(bytes(320), bytearray(320), 160, None, SimpleNamespace(input_overflow=False, output_underflow=True))
        self.assertIsNone(device.input.error)
        self.assertTrue(gate.active)
        self.assertEqual(device.output.underruns, 1)


    async def test_wake_during_playback_waits_for_interrupt_before_releasing_question_audio(self):
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import Microphone
        class Wake:
            tail_samples = 160
            def process(self, pcm): return True
        gate = VoiceGate(); gate.speaking = True
        entered, released = asyncio.Event(), asyncio.Event()
        async def interrupted():
            entered.set()
            await released.wait()
        mic = Microphone(gate, Wake(), interrupted)
        mic.frames.put_nowait(b'\x01\x00' * 160)
        task = asyncio.create_task(mic.__anext__())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(task.done())
            released.set()
            frame = await asyncio.wait_for(task, 1)
            self.assertEqual(bytes(frame.data), b'\x01\x00' * 160)
        finally:
            mic.closed = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


    async def test_spoken_status_and_reply_share_playout_proof_and_detect_output_gaps(self):
        from livekit import rtc
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels import voice_livekit as voice
        device = voice.AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        class Handle:
            interrupted = False
            async def wait_for_playout(self):
                await device.output.capture_frame(rtc.AudioFrame(b'\x01\x00' * 160, 16000, 1, 160))
                device.output.flush()
                device.exchange(bytes(320))
                if session.gap: device.output.underruns += 1
        class Session:
            gap = False
            def say(self, text, **kwargs):
                self.kwargs = kwargs
                return Handle()
        session = Session()
        outcome, seconds = await voice._play_speech(session, device, 'Received', [])
        self.assertEqual(outcome, 'spoken')
        self.assertGreater(seconds, 0)
        self.assertFalse(session.kwargs['allow_interruptions'])
        self.assertFalse(device.gate.active)
        session.gap = True
        outcome, seconds = await voice._play_speech(session, device, 'The actual reply', [])
        self.assertEqual(outcome, 'failed')


    async def test_fully_spoken_reply_opens_followup_only_with_local_speaker_reference(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        class Session:
            def __init__(self): self.input, self.output = SimpleNamespace(), SimpleNamespace()
            def on(self, *args): pass
            async def start(self, **kwargs): pass
            async def aclose(self): pass
        class Device:
            def __init__(self, gate, *args, **kwargs):
                self.gate, self.input, self.output = gate, SimpleNamespace(error=None, transcription=None, prepare_followup=lambda: gate.reply_finished(True)), object()
                self.failed = asyncio.Event()
            def start(self): pass
            def close(self): pass
            async def listen(self, transport): await asyncio.Event().wait()
        class Bridge:
            def __init__(self, decision):
                self.decision, self.state = decision, SimpleNamespace(data={})
                self.delivered, self.observed = False, asyncio.Event()
            def flush(self): pass
            def forget_question(self): pass
            def can_play(self, gate):
                if self.delivered:
                    self.open = gate.active
                    self.answer = gate.heard('Yes')
                    self.second = gate.heard('Background')
                    self.observed.set()
                    return False
                return True
            def replies(self): return [dict(id=1, text='Question', decision=self.decision, modality='voice')]
            def begin_playback(self, reply): pass
            def end_playback(self, outcome): self.delivered = True
        async def played(*args): return 'spoken', 1
        from unittest.mock import AsyncMock
        replacements = [patch.object(voice,'create_stt',lambda:SimpleNamespace(aclose=AsyncMock())),patch.object(voice,'SpeakerCheck',lambda model: object()),patch.object(voice,'AudioDevice',Device),patch.object(voice,'create_session',Session),
                        patch.object(voice,'_play_speech',played),patch.object(voice.sounddevice,'query_devices',lambda *args:{'name':'Fixture'})]
        for replacement in replacements: replacement.start();self.addCleanup(replacement.stop)
        args = SimpleNamespace(home=Path('.'), input_device=None, output_device=None, idle_seconds=45, wake_model=Path('.'))
        for decision in (0, 42):
            bridge = Bridge(decision)
            task = asyncio.create_task(voice._serve_session(args,bridge))
            try:
                await asyncio.wait_for(bridge.observed.wait(), 2)
                self.assertTrue(bridge.open)
                self.assertEqual(bridge.answer, 'Yes')
                self.assertIsNone(bridge.second)
            finally:
                task.cancel();await asyncio.gather(task,return_exceptions=True)


    async def test_a_device_profile_has_one_echo_owner_and_invalid_settings_fail(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice
        calls = []
        class Processing:
            def __init__(self, **kwargs): calls.append(kwargs)
            def set_stream_delay_ms(self, ms): raise AssertionError('No software AEC owns this device')
        class Stream:
            latency = (.01, .01)
            def __init__(self, **kwargs): pass
            def start(self): pass
            def stop(self): pass
            def close(self): pass
        replacements=[patch('livekit.rtc.AudioProcessingModule', Processing),patch('sounddevice.RawStream',Stream)]
        for replacement in replacements: replacement.start();self.addCleanup(replacement.stop)
        device = AudioDevice(VoiceGate(), echo_cancellation=False)
        try:
            device.start()
            self.assertFalse(calls[0]['echo_cancellation'])
        finally:device.close()
        self.assertRaises(ValueError, AudioDevice, VoiceGate(), echo_cancellation='false')


    async def test_configured_voice_adapter_uses_the_shared_request_and_emits_pcm(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        from tabularium.core import speech
        calls = []
        class Response:
            status_code = 200
            content = b'\x01\x00' * 1600
            headers = {'Content-Type':'audio/pcm'}
            closed = False
            def close(self): self.closed = True
        response = Response()
        def post(**request): calls.append(request);return response
        profile=SimpleNamespace(tts='elevenlabs',voice_env='FIXTURE_VOICE',tts_voice='fallback',tts_instructions='')
        replacements=[patch.object(speech.requests,'post',post),patch.object(speech,'coordinator_profile',return_value=profile),
                      patch.dict('os.environ',{'ELEVENLABS_API_KEY':'fixture-key','FIXTURE_VOICE':'usual-voice'})]
        for replacement in replacements:replacement.start();self.addCleanup(replacement.stop)
        provider=voice.configured_speech()
        self.assertIsInstance(provider,voice.ConfiguredSpeech)
        stream=provider.synthesize('Hello sir')
        try:frames=[chunk.frame async for chunk in stream]
        finally:await stream.aclose()
        decoded = b''.join(bytes(frame.data) for frame in frames)
        self.assertEqual(decoded[:len(response.content)], response.content)
        self.assertFalse(any(decoded[len(response.content):]))
        self.assertLessEqual(len(decoded)-len(response.content), 320)
        self.assertTrue(all(frame.sample_rate==16000 for frame in frames))
        self.assertTrue(response.closed)
        self.assertEqual(calls[0]['json'],speech.elevenlabs_request(profile,'Hello sir')['json'])
        self.assertEqual(calls[0]['params'],{'output_format':'pcm_16000'})
        self.assertTrue(calls[0]['url'].endswith('/usual-voice'))

    async def test_configured_voice_error_never_substitutes_a_different_voice(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from livekit.agents import APIConnectOptions, APIError
        from tabularium.channels import voice_livekit as voice
        from tabularium.core import speech
        class Response:
            status_code = 403
            def close(self): pass
        replacement=patch.object(speech.requests,'post',return_value=Response())
        replacement.start();self.addCleanup(replacement.stop)
        provider=voice.ConfiguredSpeech(SimpleNamespace(voice_env='',tts_voice='usual-voice'))
        stream=provider.synthesize('Hello',conn_options=APIConnectOptions(max_retry=0))
        try:
            try:
                async for chunk in stream:self.fail('Provider failure cannot produce audio')
            except APIError as exc:
                self.assertIn('403',str(exc))
            else:self.fail('Provider error must be explicit')
        finally:await stream.aclose()
