"""Integration tests for the streaming local audio engine, VAD, and CAM++ speaker verification."""
import asyncio
import importlib.util
import os
import unittest

AVAILABLE = bool(
    importlib.util.find_spec('sounddevice')
    and importlib.util.find_spec('sherpa_onnx')
    and os.environ.get('COORDINATOR_VOICE_WAKE_MODEL')
)


@unittest.skipUnless(AVAILABLE, 'Run in the isolated voice environment for ONNX + audio stream tests')
class VoiceAudio(unittest.IsolatedAsyncioTestCase):
    async def test_rendered_audio_finishes_only_after_playout(self):
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, AudioFrame, RATE
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        pcm = b'\x00\x08' * 160
        await device.output.capture_frame(AudioFrame(pcm, RATE, 1, 160))
        device.output.flush()
        self.assertEqual(device.exchange(bytes(320)), pcm)
        event = await asyncio.wait_for(device.output.wait_for_playout(), 1)
        self.assertFalse(event.interrupted)
        self.assertGreater(event.playback_position, 0)

    async def test_interruption_discards_queued_audio_instead_of_replaying_it(self):
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, AudioFrame, RATE
        device = AudioDevice(VoiceGate())
        self.addCleanup(device.close)
        pcm = b'\x00\x08' * 160
        for _ in range(5):
            await device.output.capture_frame(AudioFrame(pcm, RATE, 1, 160))
        waiter = asyncio.create_task(device.output.wait_for_playout())
        await asyncio.sleep(0)
        self.assertEqual(device.exchange(bytes(320)), pcm)
        device.output.clear_buffer()
        event = await asyncio.wait_for(waiter, 1)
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

    async def test_streaming_speech_yields_aligned_16khz_pcm_and_strips_markdown(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        from tabularium.core import speech
        calls = []

        class StreamingResponse:
            status_code = 200
            headers = {'Content-Type': 'audio/pcm'}
            closed = False
            def iter_content(self, chunk_size=3200):
                # Deliberately yield odd-length network chunks to prove int16 alignment!
                yield b'\x01\x00\x02'
                yield b'\x00\x03\x00'
            def close(self):
                self.closed = True

        resp = StreamingResponse()
        def post(**request):
            calls.append(request)
            return resp

        profile = SimpleNamespace(tts='elevenlabs', voice_env='FIXTURE_VOICE', tts_voice='fallback', tts_instructions='')
        replacements = [
            patch.object(speech.requests, 'post', post),
            patch.object(speech, 'coordinator_profile', return_value=profile),
            patch.dict('os.environ', {'ELEVENLABS_API_KEY': 'fixture-key', 'FIXTURE_VOICE': 'usual-voice'}),
        ]
        for r in replacements:
            r.start()
            self.addCleanup(r.stop)
        provider = voice.configured_speech()
        chunks = list(provider.iter_pcm_chunks('Check **[dashboard](https://example.com)** `status`'))
        self.assertTrue(all(len(c) % 2 == 0 for c in chunks))
        self.assertEqual(b''.join(chunks), b'\x01\x00\x02\x00\x03\x00')
        self.assertTrue(resp.closed)
        self.assertTrue(calls[0]['url'].endswith('/usual-voice/stream'))
        self.assertEqual(calls[0]['params'], {'output_format': 'pcm_16000'})
        self.assertEqual(calls[0]['json']['text'], 'Check dashboard status')

    async def test_configured_voice_error_never_substitutes_a_different_voice(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tabularium.channels import voice_livekit as voice
        from tabularium.core import speech

        class BadResponse:
            status_code = 403
            def close(self): pass

        with patch.object(speech.requests, 'post', return_value=BadResponse()):
            provider = voice.ConfiguredSpeech(SimpleNamespace(tts='elevenlabs', voice_env='', tts_voice='usual-voice'))
            with patch.dict('os.environ', {'ELEVENLABS_API_KEY': 'fixture-key'}):
                with self.assertRaises(voice.SpeechServiceError) as ctx:
                    list(provider.iter_pcm_chunks('Hello'))
                self.assertIn('403', str(ctx.exception))

    async def test_telegram_text_reply_speaks_brief_notice_and_reopens_followup(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from tabularium.channels import voice_livekit as voice

        spoken_texts = []

        class Device:
            def __init__(self, gate, *args, **kwargs):
                self.gate = gate
                self.input = SimpleNamespace(
                    error=None,
                    cancel_transcriptions=lambda: None,
                    prepare_followup=lambda: gate.reply_finished(),
                )
                self.output = SimpleNamespace(clear_buffer=lambda: None)
                self.failed = asyncio.Event()
            def start(self): pass
            def close(self): pass
            async def listen(self, transport): await asyncio.Event().wait()

        class Bridge:
            def __init__(self):
                self.state = SimpleNamespace(data={})
                self.done = asyncio.Event()
                self.delivered = False
            def write_health(self, *a, **kw): pass
            def flush(self): pass
            def forget_question(self): pass
            def can_play(self, gate):
                if self.delivered:
                    self.followup_open = gate.active and gate.followup
                    self.done.set()
                    return False
                return True
            def replies(self):
                return [dict(id=7, text='NVDA 12.4%\nMSFT 9.8%', job=1, decision=0, modality='text', channel='telegram', status='sent')]
            def begin_playback(self, reply): pass
            def end_playback(self, status):
                self.final_status = status
                self.delivered = True

        async def fake_play(synth, dev, text):
            spoken_texts.append(text)
            return 'spoken', 0.9

        replacements = [
            patch.object(voice, 'create_stt', lambda *a: SimpleNamespace(aclose=AsyncMock())),
            patch.object(voice, 'SpeakerCheck', lambda model, owner=None: object()),
            patch.object(voice, 'AudioDevice', Device),
            patch.object(voice, 'configured_speech', lambda: object()),
            patch.object(voice, '_play_speech', fake_play),
            patch.object(voice.sounddevice, 'query_devices', lambda *args: {'name': 'Fixture', 'hostapi': 0}),
            patch.object(voice.sounddevice, 'query_hostapis', lambda: [{'name': 'Windows WASAPI'}]),
        ]
        for r in replacements:
            r.start()
            self.addCleanup(r.stop)
        args = SimpleNamespace(home=Path('.'), input_device=None, output_device=None, idle_seconds=45, followup_seconds=180, wake_model=Path('.'))
        bridge = Bridge()
        task = asyncio.create_task(voice._serve_session(args, bridge))
        try:
            await asyncio.wait_for(bridge.done.wait(), 2)
            self.assertEqual(spoken_texts, ["I've sent that to your Telegram."])
            self.assertEqual(bridge.final_status, 'text')
            self.assertTrue(bridge.followup_open)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @unittest.skipUnless(os.name == 'nt' and os.environ.get('VOICE_SPEAKER_MODEL'), 'Requires Windows System.Speech and speaker model')
    def test_real_campplus_enrolls_post_wake_accepts_short_yes_and_rejects_other_speaker(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from tabularium.channels.voice_livekit import SpeakerCheck

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = @($s.GetInstalledVoices() | ForEach-Object {{ $_.VoiceInfo.Name }})
if ($voices.Count -lt 2) {{ exit 2 }}
$s.SelectVoice($voices[0])
$s.SetOutputToWaveFile('{p / "owner_enroll.wav"}', $fmt)
$s.Speak('Check the equity basket performance from last week and send me the summary.')
$s.SetOutputToWaveFile('{p / "owner_short.wav"}', $fmt)
$s.Speak('Yes')
$s.SelectVoice($voices[1])
$s.SetOutputToWaveFile('{p / "other_speaker.wav"}', $fmt)
$s.Speak('Hey pass me the coffee mug from the kitchen table please.')
$s.SetOutputToNull()
$s.Dispose()
"""
            res = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            if res.returncode == 2:
                self.skipTest('Fewer than 2 installed TTS voices for multi-speaker test')
            self.assertEqual(res.returncode, 0, res.stderr)

            def load_speech(wav_path):
                with wave.open(str(wav_path), 'rb') as wf:
                    raw = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
                idx = np.where(np.abs(raw) > 0.015)[0]
                return raw[max(0, idx[0] - 320):min(len(raw), idx[-1] + 320)]

            owner_enroll = load_speech(p / 'owner_enroll.wav')
            owner_short = load_speech(p / 'owner_short.wav')
            other_speaker = load_speech(p / 'other_speaker.wav')

            check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
            # 1. Enrolls cleanly from post-wake speech without any pre-roll!
            self.assertTrue(check.accept(owner_enroll, enrol=True))
            self.assertTrue(check.reference_locked)
            # 2. Accepts short (<1s) follow-up "Yes" from the same speaker!
            self.assertLess(len(owner_short), 16000)
            self.assertTrue(check.accept(owner_short, enrol=False), f'Short same-speaker score={check.score}')
            # 3. Rejects background speech from a different speaker!
            self.assertFalse(check.accept(other_speaker, enrol=False), f'Other-speaker score={check.score}')

    @unittest.skipUnless(os.name == 'nt', 'Requires Windows System.Speech')
    async def test_wake_spotter_handles_quiet_desk_speech_and_accent_variants_without_false_positives(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile('{p / "cat_oh.wav"}', $fmt)
$s.Speak('Hey Cat-oh, what is running?')
$s.SetOutputToWaveFile('{p / "normal.wav"}', $fmt)
$s.Speak('Hey Cato')
$s.SetOutputToWaveFile('{p / "negative.wav"}', $fmt)
$s.Speak('Please take a look at the catalog tomorrow morning.')
$s.SetOutputToNull()
$s.Dispose()
"""
            res = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            def feed_clip(wav_path, scale=1.0):
                with wave.open(str(wav_path), 'rb') as wf:
                    arr = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
                scaled = bytes(9600) + np.clip(arr * scale, -32768, 32767).astype(np.int16).tobytes() + bytes(24000)
                return scaled

            async def count_wakes(pcm_bytes):
                gate = VoiceGate()
                wakes = []
                dev = AudioDevice(gate, on_activate=lambda: wakes.append(1), echo_cancellation=False)
                reader = asyncio.create_task(dev.listen(type('T', (), {'transcribe': staticmethod(lambda *a: asyncio.sleep(0))})()))
                try:
                    for i in range(0, len(pcm_bytes) - 320 + 1, 320):
                        dev.exchange(pcm_bytes[i:i + 320])
                    deadline = asyncio.get_running_loop().time() + 3.0
                    while (not dev.input.frames.empty() or dev.input.wake_busy) and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(0.05)
                finally:
                    reader.cancel()
                    dev.close()
                return len(wakes)

            self.assertEqual(await count_wakes(feed_clip(p / 'cat_oh.wav', 0.25)), 1)
            self.assertEqual(await count_wakes(feed_clip(p / 'normal.wav', 0.22)), 1)
            self.assertEqual(await count_wakes(feed_clip(p / 'negative.wav', 0.50)), 0)

    @unittest.skipUnless(os.name == 'nt' and os.environ.get('VOICE_SPEAKER_MODEL'), 'Requires Windows System.Speech and local Whisper model')
    async def test_local_whisper_wake_catches_accent_missed_by_kws_and_strips_wake_prefix(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, SpeakerCheck, VoiceAgent

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile('{p / "kahtoh_same_breath.wav"}', $fmt)
$s.Speak('Hey Kah-toh, check the basket summary.')
$s.SetOutputToNull()
$s.Dispose()
"""
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            with wave.open(str(p / 'kahtoh_same_breath.wav'), 'rb') as wf:
                arr = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
            pcm_bytes = arr.tobytes() + bytes(24000)  # 1.5s trailing silence

            gate = VoiceGate()
            wakes = []
            bridge = SimpleNamespace(enqueue=Mock(return_value='voice-1'), dismiss=Mock())
            stt = SimpleNamespace(
                recognize=AsyncMock(return_value=SimpleNamespace(alternatives=[SimpleNamespace(text='Hey Kato, check the basket summary.')]))
            )
            wake_root = Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL'])
            speaker_check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
            dev = AudioDevice(
                gate, wake_root, on_activate=lambda: wakes.append(1),
                echo_cancellation=False, speaker_check=speaker_check,
            )
            # Force phoneme spotter to miss 100% of frames so ONLY local Whisper wake can rescue it!
            dev.input.wake.spotter = SimpleNamespace(
                create_stream=lambda: SimpleNamespace(accept_waveform=lambda *a: None),
                is_ready=lambda s: False,
            )
            dev.input.wake.stream = dev.input.wake.spotter.create_stream()

            agent = VoiceAgent(bridge, gate, stt_client=stt, wake_root=wake_root, speaker_check=speaker_check)
            reader = asyncio.create_task(dev.listen(agent))
            try:
                for i in range(0, len(pcm_bytes) - 320 + 1, 320):
                    dev.exchange(pcm_bytes[i:i + 320])
                    if i % 3200 == 0:
                        await asyncio.sleep(0)
                deadline = asyncio.get_running_loop().time() + 3.0
                while (not dev.input.frames.empty() or dev.input.transcription is not None) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
            finally:
                reader.cancel()
                dev.close()

            self.assertEqual(len(wakes), 1)
            self.assertFalse(gate.active, 'One wake carries one request')
            bridge.enqueue.assert_called_once_with('check the basket summary.')

    @unittest.skipUnless(os.name == 'nt' and os.environ.get('VOICE_SPEAKER_MODEL'), 'Requires Windows System.Speech and speaker model')
    async def test_wake_chime_echo_cannot_poison_speaker_reference_before_real_question(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, SpeakerCheck, VoiceAgent

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = @($s.GetInstalledVoices() | ForEach-Object {{ $_.VoiceInfo.Name }})
$s.SelectVoice($voices[0])
$s.SetOutputToWaveFile('{p / "wake.wav"}', $fmt)
$s.Speak('Hey Cato')
$s.SetOutputToWaveFile('{p / "question.wav"}', $fmt)
$s.Speak('What tasks are running right now?')
if ($voices.Count -ge 2) {{ $s.SelectVoice($voices[1]) }}
$s.SetOutputToWaveFile('{p / "stranger.wav"}', $fmt)
$s.Speak('Hey pass the coffee from the kitchen please.')
$s.SetOutputToNull()
$s.Dispose()
"""
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            def load_pcm(name):
                with wave.open(str(p / name), 'rb') as wf:
                    return wf.readframes(wf.getnframes())

            wake_pcm = load_pcm('wake.wav') + bytes(16000)
            question_pcm = load_pcm('question.wav') + bytes(24000)
            stranger_pcm = load_pcm('stranger.wav') + bytes(24000)

            gate = VoiceGate()
            bridge = SimpleNamespace(enqueue=Mock(return_value='voice-q1'), dismiss=Mock())
            stt = SimpleNamespace(
                recognize=AsyncMock(return_value=SimpleNamespace(alternatives=[SimpleNamespace(text='What tasks are running right now?')]))
            )
            wake_root = Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL'])
            speaker_check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
            dev = AudioDevice(gate, wake_root, echo_cancellation=False, speaker_check=speaker_check)
            agent = VoiceAgent(bridge, gate, stt_client=stt, wake_root=wake_root, speaker_check=speaker_check, on_accepted=dev.acknowledge_sent)
            reader = asyncio.create_task(dev.listen(agent))
            try:
                # 1. Feed "Hey Cato"
                for i in range(0, len(wake_pcm) - 320 + 1, 320):
                    dev.exchange(wake_pcm[i:i + 320])
                while not dev.input.frames.empty():
                    await asyncio.sleep(0.01)
                # 2. Loop the actual speaker chime echo straight back into the mic!
                for _ in range(40):
                    rendered = dev._render(320)
                    dev._process(rendered, rendered)
                while not dev.input.frames.empty():
                    await asyncio.sleep(0.01)
                self.assertIsNone(speaker_check.reference, 'Chime echo must never enroll as speaker reference')

                # 3. Feed owner's real question 1 second later -> must enroll and enqueue!
                for i in range(0, len(question_pcm) - 320 + 1, 320):
                    dev.exchange(question_pcm[i:i + 320])
                deadline = asyncio.get_running_loop().time() + 3.0
                while (not dev.input.frames.empty() or dev.input.transcription is not None) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)

                bridge.enqueue.assert_called_once_with('What tasks are running right now?')
                self.assertIsNotNone(speaker_check.reference)
                self.assertFalse(gate.active, 'One wake carries one request')
            finally:
                reader.cancel()
                dev.close()

    @unittest.skipUnless(os.name == 'nt' and os.environ.get('VOICE_SPEAKER_MODEL'), 'Requires Windows System.Speech and speaker model')
    def test_nearfield_question_over_nonstop_background_speech_endpoints_fast_and_accepts(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from tabularium.channels.voice_livekit import SpeakerCheck

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = @($s.GetInstalledVoices() | ForEach-Object {{ $_.VoiceInfo.Name }})
$s.SelectVoice($voices[0])
$s.SetOutputToWaveFile('{p / "owner.wav"}', $fmt)
$s.Speak('How are my tasks looking right now?')
if ($voices.Count -ge 2) {{ $s.SelectVoice($voices[1]) }}
$s.SetOutputToWaveFile('{p / "bg_talk.wav"}', $fmt)
$s.Speak('As you know Americans have always had such a clear vision for doing good across every technical domain without pausing at all.')
$s.SetOutputToNull()
$s.Dispose()
"""
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            owner = np.frombuffer(wave.open(str(p / 'owner.wav'), 'rb').readframes(999999), dtype=np.int16).astype(np.float32) / 32768.0
            bg = np.frombuffer(wave.open(str(p / 'bg_talk.wav'), 'rb').readframes(999999), dtype=np.int16).astype(np.float32) / 32768.0

            # Build 7 seconds of nonstop background speech at 0.04 amplitude + owner speaking at 0.55 amplitude at [0.5s..2.5s]
            total = 7 * 16000
            raw_stream = np.resize(bg, total) * 0.04
            end_owner = min(total - 16000, 8000 + len(owner))
            raw_stream[8000:end_owner] = np.clip(raw_stream[8000:end_owner] + owner[:end_owner - 8000] * 0.70, -1.0, 1.0)
            # Simulate WebRTC AGC boosting quiet background speech up to 0.45 so Silero VAD alone never sees silence!
            agc_stream = np.tanh(raw_stream * 6.0) * 0.75

            check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
            emitted = None
            emitted_at_sec = None
            for i in range(0, total - 160 + 1, 160):
                raw_rms = float(np.sqrt(np.mean(raw_stream[i:i + 160] ** 2)))
                pcm_frame = (np.clip(agc_stream[i:i + 160], -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                seg = check.segment(pcm_frame, raw_rms=raw_rms)
                if seg is not None:
                    emitted = seg
                    emitted_at_sec = i / 16000.0
                    break

            self.assertIsNotNone(emitted, 'Must endpoint via relative raw-RMS drop without waiting 45s for background video to stop')
            self.assertLess(emitted_at_sec, 5.0)
            self.assertTrue(check.accept(emitted, enrol=True), f'Rejected with reason={check.reject_reason}')

    @unittest.skipUnless(os.name == 'nt' and os.environ.get('VOICE_SPEAKER_MODEL'), 'Requires Windows System.Speech and speaker model')
    async def test_diarization_slices_glued_movie_from_owner_followup_and_rewake_chimes_in_followup(self):
        import subprocess
        import tempfile
        import wave
        import numpy as np
        from pathlib import Path
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels.voice_livekit import AudioDevice, SpeakerCheck

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = @($s.GetInstalledVoices() | ForEach-Object {{ $_.VoiceInfo.Name }})
if ($voices.Count -lt 2) {{ exit 2 }}
$s.SelectVoice($voices[0])
$s.Volume = 100; $s.Rate = 2
$s.SetOutputToWaveFile('{p / "enrol_loud.wav"}', $fmt)
$s.Speak('What the heck, do you not hear me right now?')
$s.Volume = 75; $s.Rate = 0
$s.SetOutputToWaveFile('{p / "followup_casual.wav"}', $fmt)
$s.Speak('What tasks are you working on today?')
$s.Volume = 100; $s.Rate = 0
$s.SetOutputToWaveFile('{p / "wake.wav"}', $fmt)
$s.Speak('Hey Cato')
$s.SelectVoice($voices[-1])
$s.Volume = 100; $s.Rate = 1
$s.SetOutputToWaveFile('{p / "movie.wav"}', $fmt)
$s.Speak('For your order Mister Secretary, weapons locked and loaded, twenty seconds to target, brace for impact.')
$s.SetOutputToNull()
$s.Dispose()
"""
            res = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            if res.returncode == 2:
                self.skipTest('Fewer than 2 installed TTS voices')
            self.assertEqual(res.returncode, 0, res.stderr)

            def rd(name, peak):
                with wave.open(str(p / name), 'rb') as wf:
                    x = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
                idx = np.where(np.abs(x) > 0.015)[0]
                x = x[idx[0]:idx[-1] + 1]
                return x * (peak / max(1e-4, float(np.max(np.abs(x)))))

            enrol_u = rd('enrol_loud.wav', 0.80)
            casual_u = rd('followup_casual.wav', 0.28)
            wake_u = rd('wake.wav', 0.35)
            movie_u = rd('movie.wav', 0.14)

            check = SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
            # 1. Enrol on loud noisy speech, then feed a 5.8s segment with 2.5s leading movie + casual followup + trailing movie!
            noisy_enrol = np.clip(enrol_u + np.resize(movie_u, len(enrol_u)), -0.99, 0.99)
            self.assertTrue(check.accept(noisy_enrol, enrol=True))
            glued = np.resize(movie_u, int(5.8 * 16000)).copy()
            glued[40000:40000 + len(casual_u)] = np.clip(glued[40000:40000 + len(casual_u)] + casual_u, -0.99, 0.99)
            self.assertTrue(check.accept(glued, enrol=False), f'Glued followup rejected: {check.reject_reason}')
            self.assertIsNotNone(check.verified_samples)
            self.assertLess(len(check.verified_samples), len(glued) - 16000, 'Diarizer must trim glued movie audio')

            # 2. Pure loud movie without the owner must still be rejected locally!
            pure_movie = np.clip(np.resize(movie_u, int(5.5 * 16000)) * 1.8, -0.99, 0.99)
            self.assertFalse(check.accept(pure_movie, enrol=False), f'Pure movie falsely accepted: score={check.score}')

            # 3. Waking over simultaneous movie dialogue AND re-waking while already in followup both chime!
            gate = VoiceGate()
            wakes = []
            wake_root = Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL'])
            dev = AudioDevice(gate, wake_root, on_activate=lambda: wakes.append(1), echo_cancellation=False, speaker_check=check)
            reader = asyncio.create_task(dev.listen(type('T', (), {'transcribe': staticmethod(lambda *a: asyncio.sleep(0))})()))
            try:
                mix = np.resize(movie_u, 16000 * 4).copy()
                mix[16000:16000 + len(wake_u)] = np.clip(mix[16000:16000 + len(wake_u)] + wake_u, -0.99, 0.99)
                pcm_mix = (mix * 32767).astype(np.int16).tobytes()
                for i in range(0, len(pcm_mix) - 320 + 1, 320):
                    dev.exchange(pcm_mix[i:i + 320])
                deadline = asyncio.get_running_loop().time() + 6.0
                while (not dev.input.frames.empty() or dev.input.wake_busy) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
                self.assertGreaterEqual(len(wakes), 1, 'Must wake on Hey Cato over simultaneous movie dialogue')

                # Now enter verified followup and say "Hey Cato" again -> must chime again AND keep followup=True!
                self.assertTrue(check.accept(noisy_enrol, enrol=True))
                dev.input.prepare_followup()
                dev.input.mute_frames = 0
                wakes_before = len(wakes)
                rewake_pcm = bytes(6400) + (wake_u * 32767).astype(np.int16).tobytes() + bytes(48000)
                for i in range(0, len(rewake_pcm) - 320 + 1, 320):
                    dev.exchange(rewake_pcm[i:i + 320])
                deadline = asyncio.get_running_loop().time() + 3.0
                while (not dev.input.frames.empty() or dev.input.wake_busy) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
                self.assertGreater(len(wakes), wakes_before, 'Saying Hey Cato during followup must play audible wake chime')
                self.assertTrue(gate.active and gate.followup, 'The wake phrase alone keeps the follow-up window open')
            finally:
                reader.cancel()
                dev.close()

    @unittest.skipUnless(os.name == 'nt', 'Requires Windows System.Speech')
    async def test_false_kws_hit_is_vetoed_by_stage2_asr_and_a_reply_declared_silent_is_not_spoken(self):
        import subprocess
        import tempfile
        import wave
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from tabularium.channels.voice import VoiceGate
        from tabularium.channels import voice_livekit as voice

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ps_script = f"""
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile('{p / "room_chat.wav"}', $fmt)
$s.Speak('Hey kiddo, grab the kettle and say hey to Mister Secretary.')
$s.SetOutputToNull()
$s.Dispose()
"""
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps_script],
                check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            with wave.open(str(p / 'room_chat.wav'), 'rb') as wf:
                room_pcm = bytes(6400) + wf.readframes(wf.getnframes()) + bytes(16000)

            gate = VoiceGate()
            wakes = []
            wake_root = Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL'])
            dev = voice.AudioDevice(gate, wake_root, on_activate=lambda: wakes.append(1), echo_cancellation=False)
            # Force Stage-1 phoneme KWS to fire a false positive mid-sentence -> Stage-2 ASR MUST veto it!
            fired = [False]
            class FalseKWS:
                def create_stream(self): return SimpleNamespace(accept_waveform=lambda *a: None)
                def is_ready(self, s):
                    if not fired[0] and len(dev.input.wake._ring) >= 90:
                        fired[0] = True
                        return True
                    return False
                def decode_stream(self, s): pass
                keyword_spotter = SimpleNamespace(get_result=lambda s: SimpleNamespace(keyword='@HEY_COORDINATOR', timestamps=[0.2, 0.8]))

            dev.input.wake.spotter = FalseKWS()
            dev.input.wake.stream = dev.input.wake.spotter.create_stream()
            reader = asyncio.create_task(dev.listen(type('T', (), {'transcribe': staticmethod(lambda *a: asyncio.sleep(0))})()))
            try:
                for i in range(0, len(room_pcm) - 320 + 1, 320):
                    dev.exchange(room_pcm[i:i + 320])
                deadline = asyncio.get_running_loop().time() + 4.0
                while (not dev.input.frames.empty() or dev.input.wake_busy) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
                self.assertTrue(fired[0], 'Synthetic Stage-1 KWS false hit should have fired')
                self.assertEqual(len(wakes), 0, 'Stage-2 local ASR must veto non-wake room conversation')
                self.assertFalse(gate.active)
            finally:
                reader.cancel()
                dev.close()

        # Verify unaddressed side-speech reply is NOT spoken aloud and immediately puts the mic to sleep!
        spoken_texts = []
        class DummyDevice:
            def __init__(self, g, *a, **kw):
                self.gate = g
                g.reply_finished()
                self.input = SimpleNamespace(
                    error=None,
                    cancel_transcriptions=lambda: None,
                    prepare_followup=lambda: g.reply_finished(),
                )
                self.output = SimpleNamespace(clear_buffer=lambda: None)
                self.failed = asyncio.Event()
            def start(self): pass
            def close(self): pass
            async def listen(self, transport): await asyncio.Event().wait()

        class DummyBridge:
            def __init__(self):
                self.state = SimpleNamespace(data={})
                self.done = asyncio.Event()
                self.settled = False
            def write_health(self, *a, **kw): pass
            def flush(self): pass
            def forget_question(self): pass
            def can_play(self, g):
                if self.settled:
                    self.gate_after = (g.active, g.followup)
                    self.done.set()
                    return False
                return True
            def replies(self):
                return [dict(
                    id=99,
                    text='(unaddressed side speech)',
                    job=1, decision=0, modality='silent', channel='voice', status='sent',
                )]
            def begin_playback(self, reply): pass
            def end_playback(self, status):
                self.final_status = status
                self.settled = True

        async def fake_play(synth, dev, text):
            spoken_texts.append(text)
            return 'spoken', 2.0

        replacements = [
            patch.object(voice, 'create_stt', lambda *a: SimpleNamespace(aclose=AsyncMock())),
            patch.object(voice, 'SpeakerCheck', lambda model, owner=None: SimpleNamespace(reset=lambda: None)),
            patch.object(voice, 'AudioDevice', DummyDevice),
            patch.object(voice, 'configured_speech', lambda: object()),
            patch.object(voice, '_play_speech', fake_play),
            patch.object(voice.sounddevice, 'query_devices', lambda *args: {'name': 'Fixture', 'hostapi': 0}),
            patch.object(voice.sounddevice, 'query_hostapis', lambda: [{'name': 'Windows WASAPI'}]),
        ]
        for r in replacements:
            r.start()
            self.addCleanup(r.stop)
        args = SimpleNamespace(home=Path('.'), input_device=None, output_device=None, idle_seconds=25, followup_seconds=25, wake_model=Path('.'))
        bridge = DummyBridge()
        task = asyncio.create_task(voice._serve_session(args, bridge))
        try:
            await asyncio.wait_for(bridge.done.wait(), 2)
            self.assertEqual(spoken_texts, [], 'Unaddressed side-speech reply must never be spoken out loud')
            self.assertEqual(bridge.final_status, 'silent')
            self.assertEqual(bridge.gate_after, (False, False), 'Unaddressed side-speech must put the mic straight to sleep')
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)





