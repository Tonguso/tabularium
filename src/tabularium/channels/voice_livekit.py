"""LiveKit local audio session. Optional dependencies live in a separate environment."""
import asyncio
import array
import collections
import html
import importlib.util
import inspect
import logging
import math
import os
import queue
import re
import socket
import threading
import uuid
from pathlib import Path

AVAILABLE = all(importlib.util.find_spec(name) is not None for name in ('livekit', 'sounddevice', 'sherpa_onnx'))

if AVAILABLE:
    import sounddevice
    import numpy as np
    import sherpa_onnx
    from livekit import rtc
    from livekit.agents import Agent, AgentSession, io, tts, APIError, APIStatusError, APIConnectionError
    from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
    from livekit.plugins import openai, silero

    from tabularium.channels.voice import VoiceBridge, VoiceGate, listener


    RATE, SAMPLES = 16000, 160


    class AudioGap(RuntimeError):
        """The current audio segment is incomplete; recreate voice, not agent work."""


    class WakeWord:
        def __init__(self, model_path=None):
            key = listener().name
            root = Path(model_path or os.environ[key.upper() + '_VOICE_WAKE_MODEL'])
            self.spotter = sherpa_onnx.KeywordSpotter(
                tokens=str(root / 'tokens.txt'),
                encoder=str(root / 'encoder-epoch-13-avg-2-chunk-8-left-64.int8.onnx'),
                decoder=str(root / 'decoder-epoch-13-avg-2-chunk-8-left-64.onnx'),
                joiner=str(root / 'joiner-epoch-13-avg-2-chunk-8-left-64.int8.onnx'),
                keywords_file=str(root / (key + '-keywords.txt')), num_threads=1)
            self.stream = self.spotter.create_stream()
            self.samples, self.tail_samples = 0, 0

        def process(self, pcm):
            self.samples += len(pcm) // 2
            self.stream.accept_waveform(RATE, np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768)
            while self.spotter.is_ready(self.stream):
                self.spotter.decode_stream(self.stream)
                # GetResult consumes the native result. Read the keyword and
                # alignment together, rather than calling two wrapper accessors.
                result = self.spotter.keyword_spotter.get_result(self.stream)
                if result.keyword:
                    # Keep audio after the final phone's acoustic frame. This
                    # consumes local control audio without losing a same-breath request.
                    end = result.timestamps[-1] + 0.08
                    self.tail_samples = max(0, self.samples - round(end * RATE))
                    self.stream = self.spotter.create_stream()
                    self.samples = 0
                    return True
            return False


    class SpeakerCheck:
        """Local utterance segmentation and an immutable, conversation-only speaker reference.

        Speaker identity is not intent or authentication. A bounded reply window
        limits incidental speech by the same person; uncertain/short input stays local.
        """
        def __init__(self, model):
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=1, provider='cpu')
            self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            config = sherpa_onnx.VadModelConfig()
            config.silero_vad.model = str(Path(silero.__file__).parent / 'resources/silero_vad.onnx')
            config.silero_vad.min_silence_duration = 0.65
            config.silero_vad.max_speech_duration = 45
            self.vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=48)
            self.reference = None
            self.activation_reference = None
            self.score = None

        def clear_segment(self):
            self.vad.reset()

        def reset(self):
            self.reference, self.activation_reference, self.score = None, None, None
            self.clear_segment()

        def activate(self, pcm):
            samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
            if len(samples) >= RATE and np.sqrt(np.mean(samples ** 2)) >= 0.008:
                self.activation_reference = self._embedding(samples)

        def segment(self, pcm):
            samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
            self.vad.accept_waveform(samples)
            if self.vad.empty():
                return None
            samples = np.array(self.vad.front.samples, copy=True)
            self.vad.pop()
            return samples

        def _embedding(self, samples):
            stream = self.extractor.create_stream()
            stream.accept_waveform(RATE, samples)
            stream.input_finished()
            if not self.extractor.is_ready(stream):
                return None
            vector = np.asarray(self.extractor.compute(stream))
            norm = np.linalg.norm(vector)
            return vector / norm if np.isfinite(norm) and norm > 0 else None

        def accept(self, samples, enrol=False):
            # Too short to verify or cut off by the local maximum: do not transcribe.
            if not RATE <= len(samples) < 45 * RATE or np.sqrt(np.mean(samples ** 2)) < 0.008:
                return False
            if not enrol and self.reference is None:
                return False
            vector = self._embedding(samples)
            if vector is None:
                return False
            if enrol:
                if self.activation_reference is None or float(vector @ self.activation_reference) < 0.55:
                    return False
                self.reference = vector
                return True
            self.score = float(vector @ self.reference)
            if self.score < 0.55:
                return False
            # Mixed speakers must not pass solely on an averaged embedding.
            for start in range(0, len(samples) - RATE + 1, 2 * RATE):
                vector = self._embedding(samples[start:start + 2 * RATE])
                if vector is None or float(vector @ self.reference) < 0.55:
                    return False
            return True


    class Microphone(io.AudioInput):
        def __init__(self, gate, wake, on_activate=None, conversation=None):
            super().__init__(label='Local wake-gated microphone')
            self.gate, self.wake, self.conversation = gate, wake, conversation
            self.on_activate = on_activate
            self.frames = queue.Queue(maxsize=200)
            self.preroll = collections.deque(maxlen=150)
            self.released = collections.deque()
            self.closed = False
            self.error = None
            self.epoch = gate.epoch
            self.on_utterance, self.transcription = None, None

        def prepare_followup(self):
            self.released.clear()
            self.preroll.clear()
            while True:
                try:
                    self.frames.get_nowait()
                except queue.Empty:
                    break
            if self.conversation:
                self.conversation.clear_segment()
                self.gate.reply_finished(self.conversation.reference is not None)

        async def __anext__(self):
            while not self.closed:
                if self.gate.epoch != self.epoch:
                    self.epoch = self.gate.epoch
                    self.released.clear()
                    if self.conversation:
                        self.conversation.reset()
                if self.released:
                    pcm = self.released.popleft()
                    return rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2)
                try:
                    pcm = await asyncio.to_thread(self.frames.get, True, 0.5)
                except queue.Empty:
                    continue
                if pcm is None:
                    break
                continuing = bool(self.conversation and self.gate.until and self.conversation.vad.is_speech_detected())
                if self.gate.followup and self.gate.until and self.gate.clock() >= self.gate.until and not continuing:
                    self.gate.sleep()
                    if self.conversation:
                        self.conversation.reset()
                capturing = self.gate.active or (continuing and not self.gate.speaking and self.gate.error is None)
                if not capturing:
                    self.preroll.append(pcm)
                    if self.wake.process(pcm):
                        if self.transcription and not self.transcription.done():
                            self.transcription.cancel()
                        self.gate.wake()
                        self.epoch = self.gate.epoch
                        activation = b''.join(self.preroll)
                        tail = activation[-self.wake.tail_samples * 2:] if self.wake.tail_samples else b''
                        self.preroll.clear()
                        if self.conversation:
                            self.conversation.reset()
                            self.conversation.activate(activation)
                            if tail:
                                self.conversation.segment(tail)
                        else:
                            self.released.extend(tail[i:i + SAMPLES * 2] for i in range(0, len(tail), SAMPLES * 2))
                        if self.on_activate:
                            activated = self.on_activate()
                            if inspect.isawaitable(activated):
                                await activated
                        print('Listening. Say "stop listening" to dismiss.', flush=True)
                        continue
                    pcm = bytes(len(pcm))
                elif self.conversation:
                    segment = self.conversation.segment(pcm)
                    if segment is not None:
                        epoch = self.gate.epoch
                        accepted = await asyncio.to_thread(self.conversation.accept, segment, not self.gate.followup)
                        if accepted and epoch == self.gate.epoch and capturing:
                            data = (np.clip(segment, -1, 1) * 32767).astype(np.int16).tobytes() + bytes(RATE * 2)
                            self.gate.until, self.gate.transcribing = 0, True
                            if self.on_utterance:
                                self.transcription = asyncio.create_task(self.on_utterance(segment, epoch))
                            else:
                                self.released.extend(data[i:i + SAMPLES * 2] for i in range(0, len(data), SAMPLES * 2))
                            self.conversation.clear_segment()
                            print('Local speaker check accepted an utterance; transcribing.', flush=True)
                        else:
                            print('Local speaker check rejected an uncertain, short or different-speaker utterance.', flush=True)
                    pcm = bytes(len(pcm))
                return rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2)
            raise StopAsyncIteration


    class Speaker(io.AudioOutput):
        def __init__(self, loop):
            super().__init__(label='Local interruptible speaker', sample_rate=RATE,
                             capabilities=io.AudioOutputCapabilities(pause=False))
            self.loop = loop
            self.lock = threading.Lock()
            self.buffer = bytearray()
            self.epoch, self.played = 0, 0
            self.flushed = False
            self.scheduled = False
            self.underruns = 0
            self.latency = 0.05

        async def capture_frame(self, frame):
            if frame.sample_rate != RATE or frame.num_channels != 1:
                raise ValueError('LiveKit speaker requires resampled 16 kHz mono audio')
            epoch = self.epoch
            while len(self.buffer) > RATE * 2:
                await asyncio.sleep(0.01)
                if epoch != self.epoch:
                    return
            await super().capture_frame(frame)
            self.lock.acquire()
            try:
                self.flushed = False
                self.buffer.extend(bytes(frame.data))
            finally:
                self.lock.release()

        def take(self, size):
            self.lock.acquire()
            try:
                data = bytes(self.buffer[:size])
                del self.buffer[:size]
                self.played += len(data) // 2
                drained = self.flushed and not self.buffer
            finally:
                self.lock.release()
            if drained:
                self.schedule_finish()
            return data.ljust(size, b'\0')

        def schedule_finish(self):
            if self.scheduled:
                return
            self.scheduled = True
            epoch = self.epoch
            self.loop.call_soon_threadsafe(lambda: self.loop.call_later(self.latency, self.finish, epoch))

        def finish(self, epoch):
            if epoch != self.epoch:
                return
            self.scheduled = False
            if self.flushed and not self.buffer and self._pending_playback_count:
                self.on_playback_finished(playback_position=self.played / RATE, interrupted=False)
                self.played = 0

        def flush(self):
            super().flush()
            self.flushed = True
            if not self.buffer:
                self.schedule_finish()

        def clear_buffer(self):
            super().flush()
            self.lock.acquire()
            try:
                self.buffer.clear()
                self.epoch += 1
                self.flushed, self.scheduled = False, False
            finally:
                self.lock.release()
            while self._pending_playback_count:
                self.on_playback_finished(playback_position=self.played / RATE, interrupted=True)
            self.played = 0


    class AudioDevice:
        def __init__(self, gate, wake_model=None, input_device=None, output_device=None, on_activate=None, echo_cancellation=True, speaker_check=None):
            if type(echo_cancellation) is not bool:
                raise ValueError('Audio echo_cancellation must be a boolean.')
            self.echo_cancellation = echo_cancellation
            self.cues = queue.SimpleQueue()
            self.gate, self.loop = gate, asyncio.get_running_loop()
            self.capture = queue.Queue(maxsize=200)
            self.failed = asyncio.Event()
            self.worker, self.running = None, False
            def activated():
                self.acknowledge()
                if on_activate:
                    return on_activate()
            self.input = Microphone(gate, WakeWord(wake_model), activated, speaker_check)
            self.output = Speaker(asyncio.get_running_loop())
            self.apm = rtc.AudioProcessingModule(echo_cancellation=echo_cancellation, noise_suppression=True,
                                               high_pass_filter=True, auto_gain_control=True)
            if self.echo_cancellation:
                self.apm.set_stream_delay_ms(50)
            self.devices = (input_device, output_device)
            self.stream = None

        async def listen(self, transport):
            self.input.on_utterance = transport.transcribe
            try:
                async for frame in self.input:
                    pass                            # unapproved audio never leaves this process
            except Exception as exc:
                self._fail(exc)

        def acknowledge(self):
            count = RATE // 5
            tone = array.array('h', (round(6000 * math.sin(2 * math.pi * 880 * n / RATE)
                                          * min(1, n / 160, (count - 1 - n) / 160)) for n in range(count))).tobytes()
            for i in range(0, len(tone), SAMPLES * 2):
                self.cues.put(tone[i:i + SAMPLES * 2])

        def _render(self, size):
            try:
                return self.cues.get_nowait()
            except queue.Empty:
                return self.output.take(size)

        def _fail(self, error):
            if self.input.error is None:
                self.gate.error = error
                self.input.error = error
                self.loop.call_soon_threadsafe(self.failed.set)

        def _process(self, pcm, render):
            if self.input.error or self.input.closed:
                return
            self.apm.process_reverse_stream(rtc.AudioFrame(render, RATE, 1, SAMPLES))
            capture = rtc.AudioFrame(pcm, RATE, 1, SAMPLES)
            self.apm.process_stream(capture)
            try:
                self.input.frames.put_nowait(bytes(capture.data))
            except queue.Full:
                self._fail(AudioGap('Microphone processing fell behind. Unfinished input discarded.'))

        def exchange(self, pcm):
            # Offline/session probes use the same processing with a simulated clock.
            render = self._render(len(pcm))
            self._process(pcm, render)
            return render

        def _process_capture(self):
            while self.running:
                item = self.capture.get()
                if item is None:
                    break
                try:
                    self._process(*item)
                except Exception as exc:
                    self._fail(RuntimeError('Audio processing failed: ' + type(exc).__name__))
                    break

        def start(self):
            def callback(indata, outdata, frames, timing, status):
                # The driver's real-time thread only copies PCM and drains output.
                # Native FFI processing and recognition must never block it.
                try:
                    render = self._render(len(outdata))
                    outdata[:] = render
                    if getattr(status, 'output_underflow', False):
                        self.output.underruns += 1
                    if status.input_overflow:
                        self._fail(AudioGap('Microphone lost frames. Unfinished input discarded.'))
                        return
                    self.capture.put_nowait((bytes(indata), render))
                except queue.Full:
                    self._fail(AudioGap('Audio processing queue lost frames. Unfinished input discarded.'))
                except Exception as exc:
                    outdata[:] = bytes(len(outdata))
                    self._fail(RuntimeError('Audio callback failed: ' + type(exc).__name__))
            self.stream = sounddevice.RawStream(samplerate=RATE, blocksize=SAMPLES, channels=1, dtype='int16',
                                                device=self.devices, callback=callback)
            delay = sum(self.stream.latency) if isinstance(self.stream.latency, tuple) else self.stream.latency
            self.output.latency = max(0.01, delay)
            if self.echo_cancellation:
                self.apm.set_stream_delay_ms(round(delay * 1000))
            self.running = True
            self.worker = threading.Thread(target=self._process_capture, name='VoiceAudioProcessing', daemon=True)
            self.worker.start()
            self.stream.start()

        def close(self):
            self.gate.error = self.gate.error or RuntimeError('Audio session closed')
            self.input.closed = True
            try:
                if self.stream is not None:
                    try:
                        if getattr(self.stream, 'active', False):
                            self.stream.stop()
                    finally:
                        self.stream.close()
            finally:
                self.running = False
                while True:
                    try:
                        self.capture.get_nowait()
                    except queue.Empty:
                        break
                self.capture.put_nowait(None)
                if self.worker is not None:
                    self.worker.join(timeout=2)
                    if self.worker.is_alive():
                        raise RuntimeError('Audio processing did not stop; voice halted safely.')
                self.output.clear_buffer()
            if self.input.conversation:
                self.input.conversation.reset()


    class VoiceAgent(Agent):
        def __init__(self, bridge, gate, stt_client=None):
            super().__init__(instructions='Audio transport for the existing ' + listener().display + ' conversation. No independent reasoning.', llm=None)
            self.bridge, self.gate, self.transcriber = bridge, gate, stt_client

        async def transcribe(self, samples, epoch):
            # The caller owns one locally accepted utterance, never a free-running
            # transcript stream. A later wake/dismissal/audio gap cannot inherit it.
            if epoch != self.gate.epoch or not self.gate.transcribing or self.gate.error:
                return
            data = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
            try:
                client = self.transcriber or create_stt()
                event = await client.recognize(rtc.AudioFrame(data, RATE, 1, len(samples)))
            except Exception as exc:
                if epoch == self.gate.epoch:
                    self.gate.sleep()
                print('Speech transcription failed (' + type(exc).__name__ + '); no request sent. Wake again to retry.', flush=True)
                return
            if epoch != self.gate.epoch or self.gate.error or not self.gate.transcribing:
                print('Discarded transcription belonging to a closed audio turn.', flush=True)
                return
            text = event.alternatives[0].text.strip() if event.alternatives else ''
            if not text:
                self.gate.sleep()
                return
            print('Final transcript received (' + str(len(text)) + ' characters).', flush=True)
            text = self.gate.heard(text)
            if text:
                try:
                    client = self.bridge.enqueue(text)
                except ValueError as exc:
                    self.gate.sleep()
                    print(str(exc), flush=True)
                    return
                print('Saved voice request ' + client + '; awaiting ' + listener().display + '.', flush=True)
            elif not self.gate.open:
                self.bridge.dismiss()
                print('Asleep. Say "Hey ' + listener().display + '" to activate.', flush=True)


    class ConfiguredSpeech(tts.TTS):
        def __init__(self, profile):
            super().__init__(capabilities=tts.TTSCapabilities(streaming=False), sample_rate=RATE, num_channels=1)
            self.profile = profile

        @property
        def model(self):
            from tabularium.core.speech import ELEVENLABS_TTS_MODEL
            return ELEVENLABS_TTS_MODEL

        @property
        def provider(self):
            return 'ElevenLabs'

        def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
            return ConfiguredSpeechStream(self, text, conn_options)


    class ConfiguredSpeechStream(tts.ChunkedStream):
        def __init__(self, owner, text, conn_options):
            super().__init__(tts=owner, input_text=text, conn_options=conn_options)
            self.profile = owner.profile

        async def _run(self, emitter):
            from tabularium.core import speech
            request = speech.elevenlabs_request(self.profile, self.input_text, output_format='pcm_16000')
            try:
                response = await asyncio.to_thread(speech.requests.post, **request)
            except speech.requests.RequestException:
                raise APIConnectionError('Configured speech service is unavailable') from None
            try:
                if response.status_code != 200:
                    raise APIStatusError('Configured speech service returned HTTP ' + str(response.status_code),
                                         status_code=response.status_code)
                audio = response.content
                content_type = response.headers.get('Content-Type', '').partition(';')[0].lower()
                if content_type not in ('audio/pcm', 'audio/x-pcm', 'application/octet-stream') or not audio or len(audio) % 2:
                    raise APIError('Configured speech service did not return 16 kHz PCM audio')
            finally:
                response.close()
            emitter.initialize(request_id=uuid.uuid4().hex, sample_rate=RATE, num_channels=1, mime_type='audio/pcm')
            emitter.push(audio)
            emitter.flush()


    def configured_speech():
        from tabularium.core.speech import coordinator_profile, OPENAI_TTS_MODEL
        from tabularium.paths import home
        profile = coordinator_profile(home() / listener().name, listener().name)
        if profile.tts == 'elevenlabs':
            if not os.environ.get('ELEVENLABS_API_KEY'):
                raise ValueError('The configured ElevenLabs speech key is missing; no alternate voice will be substituted.')
            return ConfiguredSpeech(profile)
        if profile.tts == 'openai' and profile.tts_voice:
            return openai.TTS(model=OPENAI_TTS_MODEL, voice=profile.tts_voice,
                              instructions=profile.tts_instructions, sample_rate=RATE)
        raise ValueError('The coordinator speech provider or voice is not configured correctly.')


    def create_stt():
        # Vocabulary is context for transcription, never an instruction or a request.
        cast_terms = []
        try:
            from tabularium.core import roster
            c = roster.current()
            cast_terms = [c.owner, *(x for a in c.agents for x in (a.display, a.short))]
        except Exception:
            pass
        stt_prompt = ', '.join(dict.fromkeys([*cast_terms, 'Tabularium', 'FICC', 'EBITDA', '外资行', '波动率', '协整', '研报']))
        stt_kw = dict(model='gpt-4o-mini-transcribe', detect_language=True, use_realtime=False)
        try:
            stt_inst = openai.STT(**stt_kw, prompt=stt_prompt)
        except TypeError:
            stt_inst = openai.STT(**stt_kw)
        return stt_inst


    def create_session():
        # Local VAD/speaker verification owns capture; LiveKit owns playout only.
        return AgentSession(tts=configured_speech(), llm=None, aec_warmup_duration=None,
                            turn_handling={'turn_detection': 'manual',
                                           'interruption': {'enabled': False, 'resume_false_interruption': False}})


    async def _play_speech(session, device, text, speech_errors):
        before = device.output.captured_playout_segments
        errors_before, underruns_before = len(speech_errors), device.output.underruns
        device.gate.speaking = True
        try:
            handle = session.say(text, allow_interruptions=False, add_to_chat_ctx=False)
            await handle.wait_for_playout()
            event = await device.output.wait_for_playout()
            if handle.interrupted or event.interrupted:
                outcome = 'interrupted'
            elif (device.output.captured_playout_segments > before and event.playback_position > 0
                  and len(speech_errors) == errors_before and not device.input.error
                  and device.output.underruns == underruns_before):
                outcome = 'spoken'
            else:
                outcome = 'failed'
            return outcome, event.playback_position
        finally:
            device.gate.speaking = False


    async def _serve_session(args, bridge):
        saved = bridge.state.data.get('audio')
        input_device, output_device, echo_cancellation = args.input_device, args.output_device, True
        if saved and input_device is None and output_device is None:
            from tabularium.channels.voice import resolve_audio_devices
            input_device, output_device = resolve_audio_devices(
                saved, sounddevice.query_devices(), sounddevice.query_hostapis())
            echo_cancellation = saved.get('echo_cancellation', True)
        print('Microphone: ' + sounddevice.query_devices(input_device, 'input')['name'], flush=True)
        print('Speaker: ' + sounddevice.query_devices(output_device, 'output')['name'], flush=True)
        print('Software echo cancellation: ' + str(echo_cancellation), flush=True)
        gate = VoiceGate(idle_seconds=args.idle_seconds)
        model = args.wake_model or args.home / listener().name / 'voice/models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20'
        def activated():
            bridge.activate()
            print('Local wake confirmed; acknowledgment queued. Reading new replies only.', flush=True)
            return session.interrupt(force=True)
        speaker_model = args.home / listener().name / 'voice/models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx'
        device = AudioDevice(gate, model, input_device, output_device, on_activate=activated,
                             echo_cancellation=echo_cancellation, speaker_check=SpeakerCheck(speaker_model))
        session = create_session()
        speech_errors = []
        session.on('error', lambda event: speech_errors.append(type(event.error).__name__))
        session.output.audio = device.output
        transport = VoiceAgent(bridge, gate, stt_client=create_stt())
        owner = asyncio.current_task()
        async def stop_failed_audio():
            await device.failed.wait()
            session.interrupt(force=True)
            owner.cancel()
        watcher = asyncio.create_task(stop_failed_audio())
        reader = asyncio.create_task(device.listen(transport))
        try:
            await session.start(agent=transport, record=False)
            device.start()
            print(listener().display + ' voice ready. Say "Hey ' + listener().display + '". Ctrl+C stops voice only.', flush=True)
            previous_error = None
            announced = bridge.state.data.get('last_receipt', {}).get('client_id')
            while True:
                if device.input.error:
                    raise device.input.error
                if not gate.active and not gate.transcribing:
                    bridge.forget_question()
                try:
                    await asyncio.to_thread(bridge.flush)
                    previous_error = None
                except (OSError, ValueError) as exc:
                    label = type(exc).__name__
                    if label != previous_error:
                        print('Dashboard unavailable (' + label + '); requests remain saved and will retry with the same IDs.', flush=True)
                        previous_error = label
                receipt = bridge.state.data.get('last_receipt', {})
                if receipt.get('client_id') != announced:
                    announced = receipt.get('client_id')
                    if bridge.can_play(gate) and not bridge.replies():
                        outcome, seconds = await _play_speech(session, device,
                            'Your question has been received. Waiting for the reply.', speech_errors)
                        print('Inbox receipt ' + str(receipt.get('job')) + ': ' + outcome + '.', flush=True)
                if bridge.can_play(gate):
                    for reply in bridge.replies():
                        if not bridge.can_play(gate):
                            break
                        if reply['modality'] == 'text':
                            if reply['channel'] == 'telegram' and reply['status'] == 'pending':
                                break
                            bridge.begin_playback(reply)
                            bridge.end_playback('text' if reply['status'] == 'sent' else 'failed')
                            if reply['status'] == 'sent':
                                device.input.prepare_followup()
                            continue
                        bridge.begin_playback(reply)
                        print('Speaking saved reply ' + str(reply['id']) + ' (' + str(len(reply['text'])) + ' characters).', flush=True)
                        try:
                            text = html.unescape(re.sub(r'<[^>]+>', '', reply['text']))
                            outcome, seconds = await _play_speech(session, device, text, speech_errors)
                            if outcome == 'failed':
                                print('Speech was not fully delivered. The full reply remains in ' + listener().display + ' Messaging.', flush=True)
                            bridge.end_playback(outcome)
                            if outcome == 'spoken':
                                device.input.prepare_followup()
                            print('Reply ' + str(reply['id']) + ': ' + outcome + ', played ' + str(round(seconds, 2)) + ' seconds.', flush=True)
                        except Exception:
                            bridge.end_playback('failed')
                            print('Speech playback failed. The full reply remains in ' + listener().display + ' Messaging.', flush=True)
                            raise
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            if (bridge.state.data.get('playback') or {}).get('status') == 'playing':
                bridge.end_playback('interrupted')
            if device.input.error is not None:
                raise device.input.error
            raise
        finally:
            watcher.cancel()
            reader.cancel()
            if device.input.transcription:
                device.input.transcription.cancel()
            await asyncio.gather(watcher, reader, *([device.input.transcription] if device.input.transcription else []), return_exceptions=True)
            try:
                device.close()
            finally:
                await session.aclose()
                await transport.transcriber.aclose()


    async def serve(args):
        from tabularium.config import load_env
        load_env(args.home)
        bridge = VoiceBridge(args.home)
        while True:
            try:
                return await asyncio.create_task(_serve_session(args, bridge))
            except AudioGap as exc:
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError()
                print(str(exc) + ' Reopening voice only; accepted requests and ' + listener().display + ' tasks are unchanged.', flush=True)


def run(args):
    from tabularium.channels.voice import listener
    if not AVAILABLE:
        raise RuntimeError('Voice needs the isolated audio environment. Use Start ' + listener().display + ' Voice.bat or install the voice extra.')
    if args.devices:
        print(sounddevice.query_devices())
        return
    lock = socket.socket()
    try:
        lock.bind(('127.0.0.1', 8222))
        logging.basicConfig(level=logging.WARNING)
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        print('Voice stopped. ' + listener().display + ' tasks and messaging continue normally.', flush=True)
    finally:
        lock.close()
