"""LiveKit local audio session. Optional dependencies live in a separate environment."""
import asyncio
import array
import collections
import html
import importlib.util
import logging
import math
import os
import queue
import re
import socket
import threading
from pathlib import Path

AVAILABLE = all(importlib.util.find_spec(name) is not None for name in ('livekit', 'sounddevice', 'sherpa_onnx'))

if AVAILABLE:
    import sounddevice
    import numpy as np
    import sherpa_onnx
    from livekit import rtc
    from livekit.agents import Agent, AgentSession, io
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


    class Microphone(io.AudioInput):
        def __init__(self, gate, wake, on_activate=None):
            super().__init__(label='Local wake-gated microphone')
            self.gate, self.wake = gate, wake
            self.on_activate = on_activate
            self.frames = queue.Queue(maxsize=200)
            self.preroll = collections.deque(maxlen=150)
            self.released = collections.deque()
            self.closed = False
            self.error = None

        async def __anext__(self):
            while not self.closed:
                if self.released:
                    pcm = self.released.popleft()
                    return rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2)
                try:
                    pcm = await asyncio.to_thread(self.frames.get, True, 0.5)
                except queue.Empty:
                    continue
                if pcm is None:
                    break
                if not self.gate.active:
                    self.preroll.append(pcm)
                    if self.wake.process(pcm):
                        self.gate.wake()
                        tail = b''.join(self.preroll)[-self.wake.tail_samples * 2:] if self.wake.tail_samples else b''
                        self.released.extend(tail[i:i + SAMPLES * 2] for i in range(0, len(tail), SAMPLES * 2))
                        self.preroll.clear()
                        if self.on_activate:
                            self.on_activate()
                        print('Listening. Say "stop listening" to dismiss.', flush=True)
                        continue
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
        def __init__(self, gate, wake_model=None, input_device=None, output_device=None, on_activate=None):
            self.cues = queue.SimpleQueue()
            self.gate, self.loop = gate, asyncio.get_running_loop()
            self.capture = queue.Queue(maxsize=200)
            self.failed = asyncio.Event()
            self.worker, self.running = None, False
            def activated():
                self.acknowledge()
                if on_activate:
                    on_activate()
            self.input = Microphone(gate, WakeWord(wake_model), activated)
            self.output = Speaker(asyncio.get_running_loop())
            self.apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True,
                                               high_pass_filter=True, auto_gain_control=True)
            self.apm.set_stream_delay_ms(50)
            self.devices = (input_device, output_device)
            self.stream = None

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
                    if status.input_overflow or getattr(status, 'output_underflow', False):
                        self._fail(AudioGap('Audio device lost frames. Unfinished input discarded.'))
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


    class VoiceAgent(Agent):
        def __init__(self, bridge, gate):
            super().__init__(instructions='Audio transport for the existing ' + listener().display + ' conversation. No independent reasoning.', llm=None)
            self.bridge, self.gate = bridge, gate

        async def on_enter(self):
            self.session.on('user_input_transcribed', self.on_transcript)
            self.session.on('user_state_changed', self.on_speech)

        async def on_exit(self):
            self.session.off('user_input_transcribed', self.on_transcript)
            self.session.off('user_state_changed', self.on_speech)

        def on_speech(self, event):
            if event.new_state == 'speaking':
                self.session.interrupt()

        def on_transcript(self, event):
            if not event.is_final or not event.transcript.strip():
                return
            print('Final transcript received (' + str(len(event.transcript)) + ' characters).', flush=True)
            if not self.gate.open:
                print('Ignored transcript from closed or interrupted audio.', flush=True)
                return
            text = self.gate.heard(event.transcript)
            if text:
                try:
                    client = self.bridge.enqueue(text)
                except ValueError as exc:
                    print(str(exc), flush=True)
                    self.session.say('I did not send that answer. Please answer the specific question in Messaging.',
                                     add_to_chat_ctx=False, allow_interruptions=True)
                    return
                print('Saved voice request ' + client + '; awaiting ' + listener().display + '.', flush=True)
            elif not self.gate.open:
                self.bridge.dismiss()
                self.session.interrupt()
                print('Asleep. Say "Hey ' + listener().display + '" to activate.', flush=True)


    def create_session():
        # AudioDevice owns AEC. LiveKit's generic warmup would replace the first
        # three seconds of user speech with silence during the first spoken reply.
        cast_terms = []
        try:
            from tabularium.core import roster
            c = roster.current()
            cast_terms = [c.owner, *(x for a in c.agents for x in (a.display, a.short))]
        except Exception:
            pass
        stt_prompt = ', '.join(dict.fromkeys([*cast_terms, 'Tabularium', 'FICC', 'EBITDA', '外资行', '波动率', '协整', '研报']))
        voice_name = os.environ.get(listener().name.upper() + '_OPENAI_VOICE') or 'ash'
        stt_kw = dict(model='gpt-4o-mini-transcribe', detect_language=True, use_realtime=False)
        try:
            stt_inst = openai.STT(**stt_kw, prompt=stt_prompt)
        except TypeError:
            stt_inst = openai.STT(**stt_kw)
        return AgentSession(stt=stt_inst,
                               tts=openai.TTS(model='gpt-4o-mini-tts', voice=voice_name, sample_rate=RATE),
                               vad=silero.VAD.load(), llm=None, aec_warmup_duration=None,
                               turn_handling={'turn_detection': 'manual',
                                              'interruption': {'resume_false_interruption': False}})


    async def _serve_session(args, bridge):
        gate = VoiceGate(idle_seconds=args.idle_seconds)
        model = args.wake_model or args.home / listener().name / 'voice/models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20'
        def activated():
            bridge.activate()
            print('Local wake confirmed; acknowledgment queued. Reading new replies only.', flush=True)
        device = AudioDevice(gate, model, args.input_device, args.output_device, on_activate=activated)
        session = create_session()
        speech_errors = []
        session.on('error', lambda event: speech_errors.append(type(event.error).__name__))
        session.input.audio, session.output.audio = device.input, device.output
        owner = asyncio.current_task()
        async def stop_failed_audio():
            await device.failed.wait()
            session.interrupt()
            owner.cancel()
        watcher = asyncio.create_task(stop_failed_audio())
        try:
            await session.start(agent=VoiceAgent(bridge, gate), record=False)
            device.start()
            print(listener().display + ' voice ready. Say "Hey ' + listener().display + '". Ctrl+C stops voice only.', flush=True)
            previous_error = None
            while True:
                if device.input.error:
                    raise device.input.error
                if not gate.active:
                    bridge.forget_question()
                try:
                    await asyncio.to_thread(bridge.flush)
                    previous_error = None
                except (OSError, ValueError) as exc:
                    label = type(exc).__name__
                    if label != previous_error:
                        print('Dashboard unavailable (' + label + '); requests remain saved and will retry with the same IDs.', flush=True)
                        previous_error = label
                if bridge.can_play(gate):
                    for reply in bridge.replies():
                        if not bridge.can_play(gate):
                            break
                        bridge.begin_playback(reply)
                        print('Speaking saved reply ' + str(reply['id']) + ' (' + str(len(reply['text'])) + ' characters).', flush=True)
                        gate.speaking = True
                        try:
                            text = html.unescape(re.sub(r'<[^>]+>', '', reply['text']))
                            before = device.output.captured_playout_segments
                            errors_before = len(speech_errors)
                            handle = session.say(text, allow_interruptions=True, add_to_chat_ctx=False)
                            await handle.wait_for_playout()
                            event = await device.output.wait_for_playout()
                            if handle.interrupted or event.interrupted:
                                outcome = 'interrupted'
                            elif (device.output.captured_playout_segments > before and event.playback_position > 0
                                  and len(speech_errors) == errors_before and not device.input.error):
                                outcome = 'spoken'
                            else:
                                outcome = 'failed'
                                print('Speech was not fully delivered. The full reply remains in ' + listener().display + ' Messaging.', flush=True)
                            bridge.end_playback(outcome)
                            print('Reply ' + str(reply['id']) + ': ' + outcome + ', played ' + str(round(event.playback_position, 2)) + ' seconds.', flush=True)
                        except Exception:
                            bridge.end_playback('failed')
                            print('Speech playback failed. The full reply remains in ' + listener().display + ' Messaging.', flush=True)
                            raise
                        finally:
                            gate.speaking = False
                            if gate.until:
                                gate.wake()
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            if (bridge.state.data.get('playback') or {}).get('status') == 'playing':
                bridge.end_playback('interrupted')
            if device.input.error is not None:
                raise device.input.error
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            try:
                device.close()
            finally:
                await session.aclose()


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
