"""Continuous local voice audio engine (WASAPI + Sherpa ONNX + OpenAI STT + streaming PCM TTS)."""
import array
import asyncio
import collections
import importlib.util
import inspect
import io as _io
import logging
import math
import os
import queue
import re
import socket
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

AVAILABLE = all(importlib.util.find_spec(name) is not None for name in ('sounddevice', 'numpy', 'sherpa_onnx'))
_HAS_LIVEKIT_RTC = importlib.util.find_spec('livekit') is not None

_STT_JUNK_SUBSTRINGS = (
    'thank you for watching',
    'thanks for watching',
    'subtitles by',
    'amara.org',
    '请不吝点赞',
    '订阅 转发 打赏',
    '明镜与点点栏目',
    '字幕由',
    '字幕志愿者',
    '感谢观看',
    '谢谢观看',
    '请点赞订阅',
)
_STT_FILLERS = frozenset({
    'uh', 'um', 'hmm', 'hm', 'ah', 'oh', 'er', 'eh', 'mm', 'mhm',
    '嗯', '啊', '哦', '呃', '唔', '噢', '哈',
})


def is_stt_hallucination(text):
    if not text or not text.strip():
        return True
    cleaned = re.sub(r'[\s.,!?;:…—\-~。，！？；：、·"\'()（）\[\]【】]+', ' ', text).strip()
    if not cleaned:
        return True
    lowered = cleaned.casefold()
    if lowered in _STT_FILLERS:
        return True
    raw_lower = text.casefold()
    return any(junk.casefold() in raw_lower for junk in _STT_JUNK_SUBSTRINGS)


class SpeechServiceError(RuntimeError):
    """Configured speech service failed; never substitute an unauthorized voice."""


if AVAILABLE:
    import numpy as np
    import sherpa_onnx
    import sounddevice

    if _HAS_LIVEKIT_RTC:
        from livekit import rtc as _rtc
    else:
        _rtc = None

    from tabularium.channels.voice import (
        VoiceBridge, VoiceGate, listener, needs_visual_text, spoken_telegram_notice,
    )

    RATE, SAMPLES = 16000, 160
    MIN_SPEECH_SAMPLES = round(0.32 * RATE)  # 320 ms: accepts crisp short replies ("Yes", "No", "好的")
    # A request is one utterance, so a pause for thought inside it must not end it.
    END_SILENCE = 1.2
    END_QUIET_FRAMES = round(END_SILENCE * 100)

    class AudioGap(RuntimeError):
        """The current audio segment is incomplete; recreate voice, not agent work."""

    class AudioFrame:
        """Lightweight 16 kHz mono PCM frame."""
        __slots__ = ('data', 'sample_rate', 'num_channels', 'samples_per_channel')

        def __init__(self, data, sample_rate=RATE, num_channels=1, samples_per_channel=None):
            raw = bytes(data)
            self.data = raw
            self.sample_rate = sample_rate
            self.num_channels = num_channels
            self.samples_per_channel = (len(raw) // (2 * max(1, num_channels))) if samples_per_channel is None else samples_per_channel

    class PlayoutEvent:
        __slots__ = ('playback_position', 'interrupted')

        def __init__(self, playback_position, interrupted):
            self.playback_position = playback_position
            self.interrupted = interrupted

    class _PassThroughAPM:
        """DC / 80 Hz rumble high-pass filter without real-time AGC/NS dynamic-range destruction."""

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self._prev_x = 0.0
            self._prev_y = 0.0

        def set_stream_delay_ms(self, ms):
            pass

        def process_reverse_stream(self, frame):
            pass

        def process_stream(self, frame):
            raw = getattr(frame, 'data', b'')
            if not raw or len(raw) < 4:
                return
            arr = np.frombuffer(bytes(raw), dtype=np.int16).astype(np.float32)
            # Vectorized 1st-order 80 Hz high-pass at 16 kHz (alpha = 0.969) removes DC offset & desk rumble
            # while preserving 100% of near-field vs far-field amplitude ratio and plosive consonants.
            diff = np.empty_like(arr)
            diff[0] = arr[0] - self._prev_x
            diff[1:] = arr[1:] - arr[:-1]
            self._prev_x = float(arr[-1])
            alpha = 0.969
            y = np.empty_like(arr)
            prev = self._prev_y
            for i in range(len(arr)):
                prev = float(diff[i]) + alpha * prev
                y[i] = prev
            self._prev_y = prev
            out = np.clip(y, -32768.0, 32767.0).astype(np.int16).tobytes()
            if isinstance(frame.data, memoryview) or isinstance(frame.data, bytearray):
                frame.data[:] = out
            else:
                frame.data = out

    def _create_apm(echo_cancellation):
        if echo_cancellation and _rtc is not None:
            return _rtc.AudioProcessingModule(
                echo_cancellation=True,
                noise_suppression=True,
                high_pass_filter=True,
                auto_gain_control=True,
            )
        return _PassThroughAPM(echo_cancellation=echo_cancellation)

    def _resolve_vad_model(speaker_model_path):
        model_path = Path(speaker_model_path)
        sibling = model_path.parent / 'silero_vad.onnx'
        if sibling.is_file():
            return sibling
        env_vad = os.environ.get('VOICE_VAD_MODEL')
        if env_vad and Path(env_vad).is_file():
            return Path(env_vad)
        if importlib.util.find_spec('livekit.plugins.silero') is not None:
            from livekit.plugins import silero
            bundled = Path(silero.__file__).parent / 'resources/silero_vad.onnx'
            if bundled.is_file():
                return bundled
        raise FileNotFoundError(f'Missing silero_vad.onnx next to {model_path}')

    def _wake_aliases(wake_root):
        aliases = set()
        fused = set()
        try:
            coord = listener()
            for base in (coord.display, coord.short, coord.name):
                w = base.strip().casefold()
                if w:
                    aliases.add(w)
                    if len(w) >= 4:
                        fused.add('hey' + w)
                    if w.startswith('c'):
                        kw = 'k' + w[1:]
                        aliases.add(kw)
                        if len(kw) >= 4:
                            fused.add('hey' + kw)
                    if 't' in w and 'tt' not in w:
                        aliases.add(w.replace('t', 'tt', 1))
                        if w.startswith('c'):
                            aliases.add(('k' + w[1:]).replace('t', 'tt', 1))
        except Exception:
            pass
        if wake_root is not None:
            for candidate in (Path(wake_root).parent.parent / 'wake_aliases.txt', Path(wake_root) / 'wake_aliases.txt'):
                if candidate.is_file():
                    for line in candidate.read_text(encoding='utf-8').splitlines():
                        item = line.strip().casefold()
                        if not item or item.startswith('#'):
                            continue
                        if item.startswith('fused:'):
                            tok = item.partition(':')[2].strip()
                            if tok:
                                fused.add(tok)
                        else:
                            aliases.add(item)
        for a in list(aliases):
            if len(a) >= 4 and a.isascii() and ' ' not in a:
                fused.add('hey' + a)
                if a.startswith(('c', 'k')):
                    fused.add('he' + a)
        ordered = sorted(aliases, key=len, reverse=True) or ['coordinator']
        alt = '|'.join(re.escape(a).replace(r'\ ', r'\s+') for a in ordered)
        parts = [
            r'(?:^|[\s.,!?;:\'"()\-，。！？；：、])(?:hey|hi|hello|okay|ok|嘿|嗨)'
            r'[\s,.!?;:\-，。！？；：、]*(?:' + alt + r')(?![a-z0-9])'
        ]
        if fused:
            fused_alt = '|'.join(re.escape(f) for f in sorted(fused, key=len, reverse=True))
            parts.append(r'(?:^|[\s.,!?;:\'"()\-，。！？；：、])(?:' + fused_alt + r')(?![a-z0-9])')
        pattern = re.compile(r'(?:' + '|'.join(parts) + r')[\s,.!?;:\-，。！？；：、]*(.*)$', re.IGNORECASE | re.DOTALL)
        return pattern

    class WakeWord:
        def __init__(self, model_path=None):
            key = listener().name
            root = Path(model_path or os.environ[key.upper() + '_VOICE_WAKE_MODEL'])
            self.root = root
            self.wake_pattern = _wake_aliases(root)
            if (root / 'encoder-epoch-13-avg-2-chunk-16-left-64.onnx').is_file():
                enc = root / 'encoder-epoch-13-avg-2-chunk-16-left-64.onnx'
                dec = root / 'decoder-epoch-13-avg-2-chunk-16-left-64.onnx'
                joi = root / 'joiner-epoch-13-avg-2-chunk-16-left-64.onnx'
            else:
                enc = root / 'encoder-epoch-13-avg-2-chunk-8-left-64.int8.onnx'
                dec = root / 'decoder-epoch-13-avg-2-chunk-8-left-64.onnx'
                joi = root / 'joiner-epoch-13-avg-2-chunk-8-left-64.int8.onnx'
            self.spotter = sherpa_onnx.KeywordSpotter(
                tokens=str(root / 'tokens.txt'),
                encoder=str(enc),
                decoder=str(dec),
                joiner=str(joi),
                keywords_file=str(root / (key + '-keywords.txt')),
                keywords_score=1.7,
                keywords_threshold=0.16,
                num_threads=1,
            )
            self.stream = self.spotter.create_stream()
            self.samples, self.tail_samples = 0, 0

            sense_dir = root.parent / 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17'
            whisper_dir = root.parent / 'sherpa-onnx-whisper-base.en'
            self.sense_voice = None
            self.whisper_en = None
            if sense_dir.is_dir() and (sense_dir / 'model.int8.onnx').is_file():
                self.sense_voice = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(sense_dir / 'model.int8.onnx'),
                    tokens=str(sense_dir / 'tokens.txt'),
                    num_threads=2,
                    use_itn=True,
                )
            if whisper_dir.is_dir() and (whisper_dir / 'base.en-encoder.int8.onnx').is_file():
                self.whisper_en = sherpa_onnx.OfflineRecognizer.from_whisper(
                    encoder=str(whisper_dir / 'base.en-encoder.int8.onnx'),
                    decoder=str(whisper_dir / 'base.en-decoder.int8.onnx'),
                    tokens=str(whisper_dir / 'base.en-tokens.txt'),
                    num_threads=2,
                )
            self.whisper = self.sense_voice or self.whisper_en
            self._ring = collections.deque(maxlen=240)       # 2.4s sliding window
            self._peaks = collections.deque(maxlen=120)      # last 1.2s frame peaks
            self._rms_floor = collections.deque(maxlen=400)  # 4.0s ambient floor tracker
            self._frames_since_check = 0
            self._pending_whisper = None

        def pop_whisper_job(self):
            job, self._pending_whisper = self._pending_whisper, None
            return job

        def run_whisper_job(self, job):
            frames_bytes, spotted = job
            return self._check_whisper(frames_bytes, spotted)

        def _reset_local_buffers(self):
            self.stream = self.spotter.create_stream()
            self.samples = 0
            self._ring.clear()
            self._peaks.clear()
            self._frames_since_check = 0
            self._pending_whisper = None

        @staticmethod
        def _decode_offline(rec, samples):
            if rec is None or not len(samples):
                return ''
            pk = float(np.max(np.abs(samples)))
            if pk < 0.008:
                return ''
            norm = np.clip(samples * min(8.0, 0.65 / pk), -0.98, 0.98) if pk < 0.55 else samples
            padded = np.concatenate([np.zeros(3200, dtype=np.float32), norm[:round(2.6 * RATE)], np.zeros(6400, dtype=np.float32)])
            st = rec.create_stream()
            st.accept_waveform(RATE, padded)
            rec.decode_stream(st)
            return (st.result.text or '').strip()

        @staticmethod
        def _foreground_burst(arr):
            if len(arr) <= round(1.15 * RATE):
                return arr
            frames = [arr[i:i + 320] for i in range(0, len(arr) - 320 + 1, 320)]
            rms = np.array([float(np.sqrt(np.mean(f ** 2))) for f in frames])
            med = float(np.percentile(rms, 40))
            ref = float(np.percentile(rms, 95))
            thr = max(med * 1.25, ref * 0.45)
            hot = np.where(rms >= thr)[0]
            if len(hot) >= 2:
                pk_i = int(np.argmax(rms))
                pos = min(max(0, int(np.searchsorted(hot, pk_i))), len(hot) - 1)
                left = pos
                while left > 0 and hot[left] - hot[left - 1] <= 14:
                    left -= 1
                right = pos
                while right < len(hot) - 1 and hot[right + 1] - hot[right] <= 14:
                    right += 1
                s_i = max(0, int(hot[left]) - 6)
                e_i = min(len(frames), int(hot[right]) + 7)
                if e_i - s_i < len(frames) - 4:
                    return np.concatenate(frames[s_i:e_i])
            # Fallback: tight 1.1s window centered on peak energy so surrounding TV dialogue doesn't bias ASR LM.
            win_len = round(1.10 * RATE)
            step = 1600
            best_s, best_e_val = 0, -1.0
            for s in range(0, len(arr) - win_len + 1, step):
                val = float(np.mean(arr[s:s + win_len] ** 2))
                if val > best_e_val:
                    best_e_val, best_s = val, s
            return arr[best_s:best_s + win_len]

        def _check_whisper(self, frames_bytes, spotted):
            heard = []
            woke = self._confirm_wake(frames_bytes, heard)
            if spotted and not woke:
                print('Wake phrase candidate not confirmed; the local recognizer heard ' + repr(heard) + '.', flush=True)
            return woke

        def _confirm_wake(self, frames_bytes, heard):
            raw = b''.join(frames_bytes)
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            burst = self._foreground_burst(arr)
            full_rec = self.sense_voice or self.whisper
            if full_rec is not None:
                full_text = self._decode_offline(full_rec, arr)
                heard.append(full_text)
                if full_text:
                    m = self.wake_pattern.search(full_text)
                    if m is not None:
                        self.tail_samples = 0
                        self._reset_local_buffers()
                        print('Local ASR wake matched; listening.', flush=True)
                        return True
            burst_text = ''
            if self.sense_voice is not None and len(burst) < len(arr):
                burst_text = self._decode_offline(self.sense_voice, burst)
                heard.append(burst_text)
                if burst_text:
                    m = self.wake_pattern.search(burst_text)
                    if m is not None:
                        self.tail_samples = 0
                        self._reset_local_buffers()
                        print('Local ASR wake matched; listening.', flush=True)
                        return True
            # Run Whisper-base.en tiebreaker only when foreground energy stands out or SenseVoice saw a near-miss.
            if self.whisper_en is not None:
                arr_rms = float(np.sqrt(np.mean(arr ** 2))) if len(arr) else 0.0
                burst_rms = float(np.sqrt(np.mean(burst ** 2))) if len(burst) else 0.0
                low_b = burst_text.casefold()
                near_cue = any(tok in low_b for tok in ('ak', 'ek', 'hey', 'hi ', 'ka', 'ca', 'ke', 'to', 'ko'))
                if burst_rms >= max(0.015, arr_rms * 1.22) or near_cue or self.sense_voice is None:
                    wh_text = self._decode_offline(self.whisper_en, burst)
                    heard.append(wh_text)
                    if wh_text and self.wake_pattern.search(wh_text) is not None:
                        self.tail_samples = 0
                        self._reset_local_buffers()
                        print('Local ASR wake matched; listening.', flush=True)
                        return True
            return False

        def process(self, pcm, allow_asr=True):
            self.samples += len(pcm) // 2
            f32 = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            frame_peak = float(np.max(np.abs(f32))) if len(f32) else 0.0
            frame_rms = float(np.sqrt(np.mean(f32 ** 2))) if len(f32) else 0.0
            if allow_asr and self.whisper is not None:
                self._ring.append(pcm)
                self._peaks.append(frame_peak)
                self._rms_floor.append(frame_rms)
                self._frames_since_check += 1

            self.stream.accept_waveform(RATE, f32)
            while self.spotter.is_ready(self.stream):
                self.spotter.decode_stream(self.stream)
                result = self.spotter.keyword_spotter.get_result(self.stream)
                if result.keyword:
                    if not allow_asr or self.whisper is None:
                        end = result.timestamps[-1] + 0.08
                        self.tail_samples = max(0, self.samples - round(end * RATE))
                        self._reset_local_buffers()
                        return True
                    # Stage-2 guard: confirm phoneme KWS hits via SenseVoice / Whisper so Mandarin/English
                    # phoneme lookalikes in room conversation never false-wake the microphone.
                    self.stream = self.spotter.create_stream()
                    self.samples = 0
                    if len(self._ring) >= 35:
                        self._frames_since_check = 0
                        self._pending_whisper = (list(self._ring), True)
                    return False

            if not allow_asr or self.whisper is None:
                return False

            # Step every 0.60s over a 2.4s window whenever foreground energy appears in the last 1.2s.
            if self._frames_since_check >= 60:
                self._frames_since_check = 0
                floor_p = float(np.percentile(self._rms_floor, 50)) if len(self._rms_floor) >= 20 else 0.005
                gate_pk = max(0.018, min(0.18, floor_p * 2.2))
                recent_active = sum(1 for p in self._peaks if p >= gate_pk)
                if recent_active >= 8 and len(self._ring) >= 55 and self._pending_whisper is None:
                    self._pending_whisper = (list(self._ring), False)
            return False

        def is_wake_only_samples(self, samples):
            """True when a short utterance is solely the wake phrase with no trailing request."""
            for rec in (self.sense_voice, self.whisper_en, self.whisper):
                if rec is None:
                    continue
                txt = self._decode_offline(rec, samples)
                if not txt:
                    continue
                m = self.wake_pattern.search(txt)
                if m is not None:
                    rem = re.sub(r'[\s.,!?;:。，！？；：]+', '', m.group(1) or '')
                    return len(rem) == 0
            return False

    class SpeakerCheck:
        """Near-field adaptive endpointing + sliding-window CAM++ speaker diarization.

        1. Tracks the continuous 6s room/media background floor so far-field audio never glues
           onto the front of near-field speech or traps Silero VAD open for 45 seconds.
        2. Slides 1.2s CAM++ verification windows (0.4s step) across multi-speaker segments,
           slicing out only the enrolled speaker's span (`verified_samples`) for cloud STT while
           keeping pure TV/movie/room chatter strictly local.
        """

        LONG_THRESHOLD = 0.46
        SHORT_THRESHOLD = 0.39
        WINDOW_THRESHOLD = 0.43

        def __init__(self, model, vad_model=None, owner=None):
            self.owner = owner      # the owner's enrolled voice; None: the first voice after a wake is the speaker
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=1, provider='cpu')
            self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            vad_cfg = sherpa_onnx.VadModelConfig()
            vad_cfg.silero_vad.model = str(vad_model or _resolve_vad_model(model))
            vad_cfg.silero_vad.min_silence_duration = END_SILENCE
            vad_cfg.silero_vad.max_speech_duration = 30
            self.vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=36)
            self.reference = owner
            self.pending_reference = None
            self.reference_locked = owner is not None
            self.score = None
            self.reject_reason = None
            self.verified_samples = None
            self._preroll = collections.deque(maxlen=35)     # 0.35s clean pre-roll
            self._all_rms = collections.deque(maxlen=600)    # 6.0s rolling room/media floor
            self._recent_rms = collections.deque(maxlen=12)  # 120ms syllable envelope
            self._utt_frames = []
            self._fg_active = False
            self._fg_peak_rms = 0.0
            self._quiet_frames = 0

        @property
        def in_speech(self):
            return self._fg_active

        def clear_segment(self):
            self.vad.reset()
            self._preroll.clear()
            self._utt_frames.clear()
            self._fg_active = False
            self._fg_peak_rms = 0.0
            self._quiet_frames = 0

        def reset(self):
            self.reference = self.owner
            self.pending_reference = None
            self.reference_locked = self.owner is not None
            self.score = None
            self.reject_reason = None
            self.verified_samples = None
            self.clear_segment()

        def commit_pending(self, vector=None, sample_count=RATE):
            cand = vector if vector is not None else self.pending_reference
            if cand is None or self.owner is not None:
                self.pending_reference = None
                return
            if self.reference is not None and self.reference_locked:
                if sample_count >= RATE and float(cand @ self.reference) >= 0.38:
                    blended = 0.70 * self.reference + 0.30 * cand
                    self.reference = blended / np.linalg.norm(blended)
            else:
                self.reference = cand
                self.reference_locked = sample_count >= round(0.75 * RATE)
            self.pending_reference = None

        def _ambient(self):
            if len(self._all_rms) < 8:
                return 0.005
            return max(0.004, min(0.080, float(np.percentile(self._all_rms, 55))))

        @staticmethod
        def _normalize_clip(samples):
            if not len(samples):
                return samples
            pk = float(np.max(np.abs(samples)))
            if 0.008 <= pk < 0.55:
                return np.clip(samples * min(6.0, 0.65 / pk), -0.98, 0.98)
            return samples

        def _extract_foreground_island(self, samples, ambient):
            if len(samples) >= 3200:
                frames = [samples[i:i + 320] for i in range(0, len(samples) - 320 + 1, 320)]
                rms = np.array([float(np.sqrt(np.mean(f ** 2))) for f in frames])
                ref = float(np.percentile(rms, 95))
                thr = max(0.008, ambient * 1.40, ref * 0.34)
                hot = np.where(rms >= thr)[0]
                bridge = END_QUIET_FRAMES // 2 + 5      # 20 ms frames: a pause that did not end the utterance stays inside it
                if len(hot) >= 2:
                    pk_i = int(np.argmax(rms))
                    pos = min(max(0, int(np.searchsorted(hot, pk_i))), len(hot) - 1)
                    left = pos
                    while left > 0 and hot[left] - hot[left - 1] <= bridge:
                        left -= 1
                    right = pos
                    while right < len(hot) - 1 and hot[right + 1] - hot[right] <= bridge:
                        right += 1
                    s_idx = max(0, int(hot[left]) - 9)
                    e_idx = min(len(frames), int(hot[right]) + 10)
                    samples = np.concatenate(frames[s_idx:e_idx])
            return self._normalize_clip(samples)

        def segment(self, pcm, raw_rms=None):
            samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            r = float(np.sqrt(np.mean(samples ** 2))) if raw_rms is None else float(raw_rms)
            self._recent_rms.append(r)
            sm_r = float(np.mean(self._recent_rms))
            if not self._fg_active or r <= self._ambient() * 1.35:
                self._all_rms.append(r)
            ambient = self._ambient()

            vad_in = np.clip(samples * 2.8, -0.98, 0.98) if ambient < 0.012 else samples
            self.vad.accept_waveform(vad_in)
            if not self.vad.empty():
                out = np.array(self.vad.front.samples, copy=True)
                self.vad.pop()
                if self._fg_active and self._utt_frames:
                    raw_out = np.concatenate(self._utt_frames)
                    self.clear_segment()
                    return self._extract_foreground_island(raw_out, ambient)
                self.clear_segment()
                if ambient < 0.015:
                    return self._extract_foreground_island(out, ambient)
                return None

            if not self._fg_active:
                self._preroll.append((samples, r))
                onset_thr = max(0.010, ambient * 1.68)
                above = sum(1 for _, pr in list(self._preroll)[-12:] if pr >= onset_thr * 0.85)
                if (ambient < 0.010 and self.vad.is_speech_detected()) or (sm_r >= onset_thr and above >= 4):
                    self._fg_active = True
                    self._utt_frames = [f for f, _ in self._preroll]
                    self._fg_peak_rms = max(sm_r, onset_thr)
                    self._quiet_frames = 0
                return None

            self._utt_frames.append(samples)
            if sm_r > self._fg_peak_rms:
                self._fg_peak_rms = 0.65 * self._fg_peak_rms + 0.35 * sm_r
            cont_thr = max(ambient * 1.32, self._fg_peak_rms * 0.35)
            if sm_r < cont_thr:
                self._quiet_frames += 1
                if self._quiet_frames >= END_QUIET_FRAMES:
                    trim = END_QUIET_FRAMES - 20
                    keep = self._utt_frames[:-trim] if len(self._utt_frames) > trim + 32 else list(self._utt_frames)
                    raw_out = np.concatenate(keep) if keep else None
                    self.clear_segment()
                    if raw_out is not None and len(raw_out) >= MIN_SPEECH_SAMPLES:
                        return self._extract_foreground_island(raw_out, ambient)
            elif sm_r >= max(ambient * 1.55, self._fg_peak_rms * 0.48):
                self._quiet_frames = 0

            if len(self._utt_frames) >= 2200:
                raw_out = np.concatenate(self._utt_frames)
                self.clear_segment()
                return self._extract_foreground_island(raw_out, ambient)
            return None

        @staticmethod
        def _active_speech_frames(samples):
            frames = [samples[i:i + 320] for i in range(0, len(samples) - 320 + 1, 320)]
            if len(frames) < 4:
                return samples
            rms_vals = np.array([float(np.sqrt(np.mean(f ** 2))) for f in frames])
            ref_rms = float(np.percentile(rms_vals, 90))
            keep = [frames[i] for i, rv in enumerate(rms_vals) if rv >= max(0.008, ref_rms * 0.30)]
            return np.concatenate(keep) if keep else samples

        def _embedding(self, samples):
            normed = self._normalize_clip(samples)
            voiced = self._active_speech_frames(normed)
            if len(voiced) < RATE:
                repeats = (RATE + len(voiced) - 1) // len(voiced)
                voiced = np.tile(voiced, repeats)[:RATE]
            stream = self.extractor.create_stream()
            stream.accept_waveform(RATE, voiced)
            stream.input_finished()
            if not self.extractor.is_ready(stream):
                return None
            vector = np.asarray(self.extractor.compute(stream))
            norm = np.linalg.norm(vector)
            return vector / norm if np.isfinite(norm) and norm > 0 else None

        def _diarize_against_reference(self, samples):
            """Locate the enrolled speaker's sub-span inside a multi-speaker segment."""
            whole_vec = self._embedding(samples)
            if whole_vec is None:
                return None, None, samples
            whole_score = float(whole_vec @ self.reference)
            win = round(1.20 * RATE)
            step = round(0.40 * RATE)
            if len(samples) <= win + step // 2:
                return whole_score, whole_vec, self._normalize_clip(samples)
            windows = []
            for start in range(0, len(samples) - win + 1, step):
                v = self._embedding(samples[start:start + win])
                if v is not None:
                    windows.append((start, start + win, float(v @ self.reference), v))
            if not windows or windows[-1][1] < len(samples):
                v = self._embedding(samples[-win:])
                if v is not None:
                    windows.append((len(samples) - win, len(samples), float(v @ self.reference), v))
            if not windows:
                return whole_score, whole_vec, self._normalize_clip(samples)
            best_idx = max(range(len(windows)), key=lambda idx: windows[idx][2])
            best_score = windows[best_idx][2]
            best_vec = windows[best_idx][3]
            if best_score < self.WINDOW_THRESHOLD and whole_score < self.WINDOW_THRESHOLD:
                return max(whole_score, best_score), best_vec, samples
            # Expand contiguous matching span around best_idx (bridging 1 intermediate window for short pauses)
            left = best_idx
            while left > 0 and (windows[left - 1][2] >= self.WINDOW_THRESHOLD or (left >= 2 and windows[left - 2][2] >= self.WINDOW_THRESHOLD)):
                left -= 1
            right = best_idx
            while right + 1 < len(windows) and (windows[right + 1][2] >= self.WINDOW_THRESHOLD or (right + 2 < len(windows) and windows[right + 2][2] >= self.WINDOW_THRESHOLD)):
                right += 1
            s_sample = max(0, windows[left][0] - round(0.16 * RATE))
            e_sample = min(len(samples), windows[right][1] + round(0.16 * RATE))
            sliced = self._normalize_clip(samples[s_sample:e_sample])
            sliced_vec = self._embedding(sliced)
            if sliced_vec is None:
                sliced_vec = best_vec
            final_score = max(whole_score, float(sliced_vec @ self.reference))
            return final_score, sliced_vec, sliced

        def accept(self, samples, enrol=False, defer_commit=False):
            self.verified_samples = None
            if len(samples) > 44 * RATE:
                samples = samples[:44 * RATE]
            n = len(samples)
            if n < MIN_SPEECH_SAMPLES:
                self.score = None
                self.reject_reason = f'too_short({n / RATE:.2f}s)'
                return False
            raw_voiced = self._active_speech_frames(samples)
            raw_rms = float(np.sqrt(np.mean(raw_voiced ** 2))) if len(raw_voiced) else 0.0
            if not np.isfinite(raw_rms) or raw_rms < 0.006:
                self.score = None
                self.reject_reason = f'low_rms({raw_rms:.4f})'
                return False
            if not enrol and self.reference is None:
                self.score = None
                self.reject_reason = 'no_reference'
                return False
            if enrol:
                normed = self._normalize_clip(samples)
                vector = self._embedding(normed)
                if vector is None:
                    self.score = None
                    self.reject_reason = 'no_embedding'
                    return False
                if self.reference is not None and self.reference_locked:
                    score, best_vec, sliced = self._diarize_against_reference(samples)
                    self.score = score
                    th = self.LONG_THRESHOLD if len(sliced) >= RATE else self.SHORT_THRESHOLD
                    if score is None or score < th:
                        self.reject_reason = f'barge_score({(score or 0.0):.2f}<{th})'
                        return False
                    self.verified_samples = sliced
                    if defer_commit:
                        self.pending_reference = best_vec
                    else:
                        self.commit_pending(best_vec, len(sliced))
                    self.reject_reason = None
                    return True
                self.score = 1.0
                self.reject_reason = None
                self.verified_samples = normed
                if defer_commit:
                    self.pending_reference = vector
                else:
                    self.commit_pending(vector, n)
                return True

            score, best_vec, sliced = self._diarize_against_reference(samples)
            if score is None:
                self.score = None
                self.reject_reason = 'no_embedding'
                return False
            self.score = score
            threshold = self.LONG_THRESHOLD if len(sliced) >= RATE else self.SHORT_THRESHOLD
            if self.score < threshold:
                self.reject_reason = f'score({self.score:.2f}<{threshold})'
                return False
            self.reject_reason = None
            self.verified_samples = sliced
            self.pending_reference = best_vec
            if not self.reference_locked and len(sliced) >= RATE:
                self.reference = best_vec
                self.reference_locked = True
            return True

    class Microphone:
        def __init__(self, gate, wake, on_activate=None, conversation=None):
            self.gate, self.wake, self.conversation = gate, wake, conversation
            self.on_activate = on_activate
            self.frames = queue.Queue(maxsize=1200)
            self.raw_rms_frames = queue.SimpleQueue()
            self.preroll = collections.deque(maxlen=200)    # 2 s: the wake phrase and what followed it in one breath
            self.released = collections.deque()
            self.closed = False
            self.error = None
            self.epoch = gate.epoch
            self.on_utterance = None
            self.mute_frames = 0
            self.wake_busy = False
            self.after_wake = False
            self._tasks = set()

        @property
        def transcription(self):
            for t in list(self._tasks):
                if not t.done():
                    return t
            return None

        def cancel_transcriptions(self):
            for t in list(self._tasks):
                if not t.done():
                    t.cancel()
            self._tasks.clear()

        def prepare_followup(self):
            self.after_wake = False
            self.released.clear()
            self.preroll.clear()
            while True:
                try:
                    self.frames.get_nowait()
                except queue.Empty:
                    break
            while True:
                try:
                    self.raw_rms_frames.get_nowait()
                except queue.Empty:
                    break
            if self.conversation:
                self.conversation.clear_segment()
                # Without a voice to compare against, a follow-up would be anyone's: it needs the wake phrase.
                if self.conversation.reference is not None:
                    self.gate.reply_finished()

        async def _chime(self):
            if self.on_activate:
                activated = self.on_activate()
                if inspect.isawaitable(activated):
                    await activated

        async def _hear(self, pcm, raw_rms=None):
            """One captured frame. A finished utterance is the wake phrase alone, a request, or not the speaker."""
            segment = self.conversation.segment(pcm, raw_rms=raw_rms)
            if segment is None:
                return
            after_wake, self.after_wake = self.after_wake, False
            epoch = self.gate.epoch
            if (len(segment) <= round(2.2 * RATE) and hasattr(self.wake, 'is_wake_only_samples')
                    and await asyncio.to_thread(self.wake.is_wake_only_samples, segment)):
                self.conversation.clear_segment()
                if epoch == self.gate.epoch:
                    self.gate.utterance_dropped()
                    if not after_wake:      # the wake that opened this window has already chimed
                        await self._chime()
                    print('Wake phrase alone; still listening.', flush=True)
                return
            enrol = self.conversation.reference is None
            accepted = await asyncio.to_thread(self.conversation.accept, segment, enrol, True)
            if epoch != self.gate.epoch:
                return
            if not accepted:
                reason = getattr(self.conversation, 'reject_reason', None) or 'rejected'
                print(f'Local speaker check filtered audio ({reason}, {len(segment)/RATE:.2f}s).', flush=True)
                return
            clean_seg = getattr(self.conversation, 'verified_samples', None)
            if clean_seg is None:
                clean_seg = segment
            cand = self.conversation.pending_reference
            self.gate.utterance_accepted()
            if self.on_utterance:
                task = asyncio.create_task(self.on_utterance(clean_seg, epoch, cand))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                self.conversation.commit_pending(cand, len(clean_seg))
                data = (np.clip(clean_seg, -1, 1) * 32767).astype(np.int16).tobytes() + bytes(RATE * 2)
                self.released.extend(data[i:i + SAMPLES * 2] for i in range(0, len(data), SAMPLES * 2))
            self.conversation.clear_segment()
            score_txt = f' (score={self.conversation.score:.2f}, {len(clean_seg)/RATE:.2f}s)' if self.conversation.score is not None else ''
            print('Local speaker check accepted utterance' + score_txt + '; transcribing.', flush=True)

        def __aiter__(self):
            return self

        async def __anext__(self):
            while not self.closed:
                if self.gate.epoch != self.epoch:
                    self.epoch = self.gate.epoch
                    self.released.clear()
                    if not self.gate.open and self.conversation:
                        self.conversation.reset()
                if self.released:
                    pcm = self.released.popleft()
                    return AudioFrame(pcm, RATE, 1, len(pcm) // 2)
                try:
                    pcm = await asyncio.to_thread(self.frames.get, True, 0.5)
                except queue.Empty:
                    continue
                if pcm is None:
                    break
                try:
                    raw_rms = self.raw_rms_frames.get_nowait()
                except queue.Empty:
                    raw_rms = None
                continuing = bool(self.conversation and self.gate.until and getattr(self.conversation, 'in_speech', False))
                if self.gate.until and self.gate.clock() >= self.gate.until and not continuing and not self.gate.speaking:
                    self.gate.sleep()
                    self.epoch = self.gate.epoch
                    if self.conversation:
                        self.conversation.reset()
                    print('Nothing more was said; asleep.', flush=True)
                capturing = self.gate.active or (continuing and not self.gate.speaking and self.gate.error is None)
                if not capturing:
                    self.preroll.append(pcm)
                    woke = self.wake.process(pcm)
                    if not woke and hasattr(self.wake, 'pop_whisper_job'):
                        w_job = self.wake.pop_whisper_job()
                        if w_job is not None:
                            self.wake_busy = True
                            try:
                                woke = await asyncio.to_thread(self.wake.run_whisper_job, w_job)
                            finally:
                                self.wake_busy = False
                    if woke:
                        was_barge_in = self.gate.speaking
                        self.cancel_transcriptions()
                        self.gate.wake()
                        self.epoch = self.gate.epoch
                        spoken = list(self.preroll)
                        self.preroll.clear()
                        await self._chime()
                        if self.conversation:
                            self.conversation.reset()
                            if was_barge_in:
                                # The room still carries the interrupted playback: let it ring down unheard.
                                self.mute_frames = 35
                            else:
                                # A request in the same breath as the wake phrase began before the wake was
                                # confirmed: hear it from the start. The wake phrase itself is taken off the transcript.
                                self.mute_frames = 0
                                self.after_wake = True
                                for frame in spoken:
                                    await self._hear(frame)
                        else:
                            tail_samples = getattr(self.wake, 'tail_samples', 0)
                            tail = b''.join(spoken)[-tail_samples * 2:] if tail_samples else b''
                            self.released.extend(tail[i:i + SAMPLES * 2] for i in range(0, len(tail), SAMPLES * 2))
                        print('Listening for one request.', flush=True)
                        continue
                elif self.conversation:
                    if self.mute_frames > 0:
                        self.mute_frames -= 1
                    else:
                        await self._hear(pcm, raw_rms)
                else:
                    return AudioFrame(pcm, RATE, 1, len(pcm) // 2)
                return AudioFrame(bytes(len(pcm)), RATE, 1, len(pcm) // 2)
            raise StopAsyncIteration

    class Speaker:
        """Thread-safe streaming 16 kHz mono PCM output buffer with instant barge-in clear."""

        def __init__(self, loop):
            self.loop = loop
            self.lock = threading.Lock()
            self.buffer = bytearray()
            self.epoch, self.played = 0, 0
            self.flushed = False
            self.scheduled = False
            self.underruns = 0
            self.latency = 0.04
            self.captured_playout_segments = 0
            self._waiters = []

        def _resolve_waiters(self, event):
            waiters, self._waiters = list(self._waiters), []
            for fut in waiters:
                if not fut.done():
                    fut.set_result(event)

        async def wait_for_playout(self):
            self.lock.acquire()
            try:
                already_done = self.flushed and not self.buffer and not self.scheduled and self.played == 0
            finally:
                self.lock.release()
            if already_done:
                return PlayoutEvent(0.0, False)
            fut = self.loop.create_future()
            self._waiters.append(fut)
            return await fut

        async def push_pcm(self, raw_bytes):
            if not raw_bytes:
                return
            epoch = self.epoch
            while len(self.buffer) > RATE * 4:
                await asyncio.sleep(0.01)
                if epoch != self.epoch:
                    return
            self.lock.acquire()
            try:
                if epoch != self.epoch:
                    return
                self.flushed = False
                self.buffer.extend(raw_bytes)
                self.captured_playout_segments += 1
            finally:
                self.lock.release()

        async def capture_frame(self, frame):
            if frame.sample_rate != RATE or frame.num_channels != 1:
                raise ValueError('Speaker requires resampled 16 kHz mono audio')
            await self.push_pcm(bytes(frame.data))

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
            self.lock.acquire()
            try:
                done = self.flushed and not self.buffer
                seconds = self.played / RATE
                if done:
                    self.played = 0
            finally:
                self.lock.release()
            if done:
                self._resolve_waiters(PlayoutEvent(seconds, False))

        def flush(self):
            self.lock.acquire()
            try:
                self.flushed = True
                empty = not self.buffer
            finally:
                self.lock.release()
            if empty:
                self.schedule_finish()

        def clear_buffer(self):
            self.lock.acquire()
            try:
                self.buffer.clear()
                self.epoch += 1
                self.flushed, self.scheduled = False, False
                seconds = self.played / RATE
                self.played = 0
            finally:
                self.lock.release()
            self.loop.call_soon_threadsafe(self._resolve_waiters, PlayoutEvent(seconds, True))

    class AudioDevice:
        def __init__(self, gate, wake_model=None, input_device=None, output_device=None,
                     on_activate=None, echo_cancellation=True, speaker_check=None):
            if type(echo_cancellation) is not bool:
                raise ValueError('Audio echo_cancellation must be a boolean.')
            self.echo_cancellation = echo_cancellation
            self.cues = queue.SimpleQueue()
            self.gate, self.loop = gate, asyncio.get_running_loop()
            self.capture = queue.Queue(maxsize=1200)
            self.failed = asyncio.Event()
            self.worker, self.running = None, False

            def activated():
                self.acknowledge()
                if on_activate:
                    return on_activate()

            self.input = Microphone(gate, WakeWord(wake_model), activated, speaker_check)
            self.output = Speaker(self.loop)
            self.apm = _create_apm(echo_cancellation)
            if self.echo_cancellation:
                self.apm.set_stream_delay_ms(50)
            self.devices = (input_device, output_device)
            self.stream = None
            self.peak_seen = 0

        async def listen(self, transport):
            self.input.on_utterance = transport.transcribe
            try:
                async for _frame in self.input:
                    pass
            except Exception as exc:
                self._fail(exc)

        def acknowledge(self):
            # 80 ms sub-audible DAC wake primer + two-note rising chime (587 Hz -> 880 Hz, 400 ms total).
            primer = SAMPLES * 5
            n1 = SAMPLES * 8
            n2 = SAMPLES * 12
            samples = [round(120 * math.sin(2 * math.pi * 440 * n / RATE)) for n in range(primer)]
            samples.extend(
                round(11500 * math.sin(2 * math.pi * 587.33 * n / RATE) * min(1.0, n / 120, (n1 - 1 - n) / 160))
                for n in range(n1)
            )
            samples.extend(
                round(12500 * math.sin(2 * math.pi * 880.0 * n / RATE) * min(1.0, n / 120, (n2 - 1 - n) / 240))
                for n in range(n2)
            )
            tone = array.array('h', samples).tobytes()
            for i in range(0, len(tone), SAMPLES * 2):
                self.cues.put(tone[i:i + SAMPLES * 2])

        def acknowledge_sent(self):
            # Subtle 140 ms soft confirmation tone (659 Hz E5) when a request is accepted into inbox.
            self.input.mute_frames = max(self.input.mute_frames, 20)
            n = SAMPLES * 9
            tone = array.array(
                'h',
                (round(7500 * math.sin(2 * math.pi * 659.25 * i / RATE) * min(1.0, i / 100, (n - 1 - i) / 200))
                 for i in range(n)),
            ).tobytes()
            for i in range(0, len(tone), SAMPLES * 2):
                self.cues.put(tone[i:i + SAMPLES * 2])

        def _render(self, size):
            try:
                return self.cues.get_nowait().ljust(size, b'\0')[:size]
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
            raw_f32 = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            raw_rms = float(np.sqrt(np.mean(raw_f32 ** 2))) if len(raw_f32) else 0.0
            if _rtc is not None and isinstance(self.apm, _rtc.AudioProcessingModule):
                self.apm.process_reverse_stream(_rtc.AudioFrame(render, RATE, 1, SAMPLES))
                capture = _rtc.AudioFrame(pcm, RATE, 1, SAMPLES)
                self.apm.process_stream(capture)
                processed = bytes(capture.data)
            else:
                self.apm.process_reverse_stream(AudioFrame(render, RATE, 1, SAMPLES))
                capture = AudioFrame(pcm, RATE, 1, SAMPLES)
                self.apm.process_stream(capture)
                processed = bytes(capture.data)
            try:
                self.input.raw_rms_frames.put_nowait(raw_rms)
                self.input.frames.put_nowait(processed)
            except queue.Full:
                self._fail(AudioGap('Microphone processing fell behind. Unfinished input discarded.'))

        def exchange(self, pcm):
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

        def _stream_config(self):
            channels = 1
            extra = None
            in_idx, out_idx = self.devices
            try:
                if in_idx is not None and out_idx is not None:
                    in_dev = sounddevice.query_devices(in_idx)
                    out_dev = sounddevice.query_devices(out_idx)
                    if (isinstance(in_dev, dict) and isinstance(out_dev, dict)
                            and in_dev.get('max_input_channels', 1) >= 2
                            and out_dev.get('max_output_channels', 1) >= 2):
                        channels = 2
                    apis = sounddevice.query_hostapis()
                    if (hasattr(sounddevice, 'WasapiSettings') and isinstance(in_dev, dict)
                            and 'hostapi' in in_dev and apis[in_dev['hostapi']]['name'] == 'Windows WASAPI'):
                        ws = sounddevice.WasapiSettings(auto_convert=True)
                        extra = (ws, ws)
            except Exception:
                pass
            return channels, extra

        def start(self):
            channels, extra = self._stream_config()

            def callback(indata, outdata, frames, timing, status):
                try:
                    mono_bytes = frames * 2
                    render_mono = self._render(mono_bytes)
                    if channels == 2:
                        out_arr = np.repeat(np.frombuffer(render_mono, dtype=np.int16), 2)
                        outdata[:] = out_arr.tobytes()
                    else:
                        outdata[:] = render_mono
                    if getattr(status, 'output_underflow', False):
                        self.output.underruns += 1
                    if status.input_overflow:
                        self._fail(AudioGap('Microphone lost frames. Unfinished input discarded.'))
                        return
                    raw_in = bytes(indata)
                    if channels == 2:
                        in_arr = np.frombuffer(raw_in, dtype=np.int16).reshape(-1, 2)
                        mono_in_arr = ((in_arr[:, 0].astype(np.int32) + in_arr[:, 1].astype(np.int32)) // 2).astype(np.int16)
                        peak = int(np.max(np.abs(mono_in_arr))) if len(mono_in_arr) else 0
                        mono_in = mono_in_arr.tobytes()
                    else:
                        in_arr = np.frombuffer(raw_in, dtype=np.int16)
                        peak = int(np.max(np.abs(in_arr))) if len(in_arr) else 0
                        mono_in = raw_in
                    if peak > self.peak_seen:
                        self.peak_seen = peak
                    self.capture.put_nowait((mono_in, render_mono))
                except queue.Full:
                    self._fail(AudioGap('Audio processing queue lost frames. Unfinished input discarded.'))
                except Exception as exc:
                    outdata[:] = bytes(len(outdata))
                    self._fail(RuntimeError('Audio callback failed: ' + type(exc).__name__))

            kwargs = dict(samplerate=RATE, blocksize=SAMPLES, channels=channels, dtype='int16',
                          device=self.devices, callback=callback)
            if extra is not None:
                kwargs['extra_settings'] = extra
            self.stream = sounddevice.RawStream(**kwargs)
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

    OWNER_VOICE = 'owner_voice.npy'

    def load_owner_voice(path):
        if not Path(path).is_file():
            return None
        vector = np.asarray(np.load(path, allow_pickle=False), dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if vector.ndim != 1 or not np.isfinite(norm) or norm <= 0:
            raise ValueError("The owner's enrolled voice is unreadable; enrol again.")
        return vector / norm

    def owner_voice_from(check, samples):
        """One voiceprint from a recording of one person. Refused when it is too short or not one voice."""
        voiced = check._active_speech_frames(check._normalize_clip(samples))
        piece = 2 * RATE
        pieces = [voiced[i:i + piece] for i in range(0, len(voiced) - piece + 1, piece)]
        if len(pieces) < 4:
            raise ValueError('Too little speech was recorded (%.0f seconds of it). Speak for the whole recording.'
                             % (len(voiced) / RATE))
        vectors = [v for v in (check._embedding(p) for p in pieces) if v is not None]
        mean = np.mean(vectors, axis=0)
        mean = mean / np.linalg.norm(mean)
        # Pieces of one voice agree with each other (0.75 and up when measured); two voices do not (under 0.2).
        if min(float(a @ b) for i, a in enumerate(vectors) for b in vectors[i + 1:]) < 0.40:
            raise ValueError('The recording does not sound like one voice throughout (another voice or loud background). '
                             'Enrol again in a quiet room.')
        return mean.astype(np.float32)

    def _pcm_to_wav(pcm_bytes):
        buf = _io.BytesIO()
        with wave.open(buf, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(RATE)
            wf.writeframes(pcm_bytes)
        buf.seek(0)
        return buf

    class OpenAITranscriber:
        """Direct OpenAI STT client without LiveKit plugin wrappers."""

        def __init__(self, prompt=''):
            import openai
            self.client = openai.OpenAI(timeout=30.0, max_retries=1)
            self.prompt = prompt

        def _transcribe_sync(self, pcm_bytes):
            wav_buf = _pcm_to_wav(pcm_bytes)
            kwargs = {'model': 'gpt-4o-mini-transcribe', 'file': ('speech.wav', wav_buf, 'audio/wav')}
            if self.prompt and len(pcm_bytes) >= RATE * 2:
                kwargs['prompt'] = self.prompt
            result = self.client.audio.transcriptions.create(**kwargs)
            text = (getattr(result, 'text', '') or '').strip()
            # Guard against OpenAI STT echoing the vocabulary prompt on low-SNR audio.
            if self.prompt and text:
                prompt_terms = [t.strip().casefold() for t in self.prompt.split(',') if len(t.strip()) >= 3]
                low_text = text.casefold()
                if text.strip() == self.prompt.strip() or sum(1 for t in prompt_terms if t in low_text) >= 4:
                    text = ''
            return SimpleNamespace(alternatives=[SimpleNamespace(text=text)])

        async def recognize(self, frame):
            return await asyncio.to_thread(self._transcribe_sync, bytes(frame.data))

        async def aclose(self):
            try:
                await asyncio.to_thread(self.client.close)
            except Exception:
                pass

    def create_stt(home_dir=None):
        cast_terms = []
        try:
            from tabularium.core import roster
            c = roster.current()
            cast_terms = [c.owner, *(x for a in c.agents for x in (a.display, a.short))]
        except Exception:
            pass
        extra_terms = []
        if home_dir is not None:
            vocab_file = Path(home_dir) / listener().name / 'voice/vocabulary.txt'
            if vocab_file.is_file():
                extra_terms = [w.strip() for w in vocab_file.read_text(encoding='utf-8').splitlines() if w.strip() and not w.startswith('#')]
        stt_prompt = ', '.join(dict.fromkeys([*cast_terms, 'Tabularium', *extra_terms]))
        return OpenAITranscriber(prompt=stt_prompt)

    class VoiceAgent:
        def __init__(self, bridge, gate, stt_client=None, wake_root=None, speaker_check=None, on_accepted=None):
            self.bridge, self.gate, self.transcriber = bridge, gate, stt_client
            self.speaker_check = speaker_check
            self.on_accepted = on_accepted
            self.wake_pattern = _wake_aliases(wake_root)
            self._inflight_epochs = set()

        async def transcribe(self, samples, epoch, candidate_ref=None):
            key = (epoch, id(samples))
            if epoch != self.gate.epoch or not self.gate.open or self.gate.error:
                return
            if not self.gate.transcribing:
                return
            if key in self._inflight_epochs:
                return
            self._inflight_epochs.add(key)
            data = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
            try:
                client = self.transcriber or create_stt()
                event = await client.recognize(AudioFrame(data, RATE, 1, len(samples)))
            except Exception as exc:
                if epoch == self.gate.epoch:
                    self.gate.utterance_dropped()
                print('Speech transcription failed (' + type(exc).__name__ + '); no request sent. Say it again.', flush=True)
                return
            finally:
                self._inflight_epochs.discard(key)
            if epoch != self.gate.epoch or self.gate.error or not self.gate.open:
                print('Discarded transcription belonging to a closed audio turn.', flush=True)
                return
            text = event.alternatives[0].text.strip() if getattr(event, 'alternatives', None) else ''
            # Strip leading wake phrase ("Hey <Coordinator>, ...") when same-breath wake forwarded the full utterance.
            m = self.wake_pattern.search(text)
            if m is not None and m.start() <= 24:
                text = (m.group(1) or '').strip()
                if not text:
                    self.gate.utterance_dropped()
                    print('Wake phrase alone; still listening.', flush=True)
                    return
            if is_stt_hallucination(text):
                self.gate.utterance_dropped()
                print('Ignored non-speech/filler audio; still listening.', flush=True)
                return
            print('Final transcript received (' + str(len(text)) + ' characters).', flush=True)
            if self.speaker_check is not None and candidate_ref is not None:
                self.speaker_check.commit_pending(candidate_ref, len(samples))
            text = self.gate.heard(text)
            if text:
                try:
                    client_id = self.bridge.enqueue(text)
                except ValueError as exc:
                    print(str(exc), flush=True)
                    return
                if self.on_accepted:
                    self.on_accepted()
                print('Saved voice request ' + client_id + '; awaiting ' + listener().display + '.', flush=True)
            elif not self.gate.open:
                self.bridge.dismiss()
                print('Asleep. Say "Hey ' + listener().display + '" to activate.', flush=True)

    class ConfiguredSpeech:
        """Streaming 16 kHz PCM speech synthesizer bound strictly to the coordinator's voice profile."""

        def __init__(self, profile):
            self.profile = profile

        @property
        def provider(self):
            return self.profile.tts

        def iter_pcm_chunks(self, text, cancel_check=None):
            from tabularium.core import speech
            cleaned = speech.speech_plain_text(text)
            if not cleaned:
                return
            if self.profile.tts == 'elevenlabs':
                request = speech.elevenlabs_request(self.profile, cleaned, output_format='pcm_16000', stream=True)
                try:
                    response = speech.requests.post(**request)
                except speech.requests.RequestException:
                    raise SpeechServiceError('Configured ElevenLabs speech service is unavailable') from None
                try:
                    if response.status_code != 200:
                        raise SpeechServiceError('Configured speech service returned HTTP ' + str(response.status_code))
                    content_type = response.headers.get('Content-Type', '').partition(';')[0].lower()
                    if content_type not in ('audio/pcm', 'audio/x-pcm', 'application/octet-stream'):
                        raise SpeechServiceError('Configured speech service did not return 16 kHz PCM audio')
                    carry = b''
                    emitted = 0
                    iterator = response.iter_content(chunk_size=3200) if hasattr(response, 'iter_content') else [response.content]
                    for chunk in iterator:
                        if cancel_check and cancel_check():
                            return
                        if not chunk:
                            continue
                        buf = carry + chunk
                        even = len(buf) & ~1
                        carry = buf[even:]
                        if even:
                            emitted += even
                            yield buf[:even]
                    if carry or emitted == 0:
                        raise SpeechServiceError('Configured speech service returned incomplete PCM stream')
                finally:
                    response.close()
                return
            if self.profile.tts == 'openai' and self.profile.tts_voice:
                import openai
                client = openai.OpenAI(timeout=30.0, max_retries=1)
                try:
                    kwargs = {'model': speech.OPENAI_TTS_MODEL, 'voice': self.profile.tts_voice,
                              'input': cleaned, 'response_format': 'pcm'}
                    if self.profile.tts_instructions:
                        kwargs['instructions'] = self.profile.tts_instructions
                    with client.audio.speech.with_streaming_response.create(**kwargs) as response:
                        # OpenAI raw PCM is 24 kHz 16-bit mono; resample cleanly to 16 kHz.
                        carry = b''
                        for chunk in response.iter_bytes(chunk_size=4800):
                            if cancel_check and cancel_check():
                                return
                            if not chunk:
                                continue
                            buf = carry + chunk
                            usable = (len(buf) // 6) * 6  # multiples of 3 samples (24k -> 16k = 3:2)
                            carry = buf[usable:]
                            if usable:
                                src = np.frombuffer(buf[:usable], dtype=np.int16).astype(np.float32)
                                dst_len = (len(src) * 2) // 3
                                idx = np.linspace(0, len(src) - 1, dst_len, endpoint=False)
                                resampled = np.interp(idx, np.arange(len(src)), src).astype(np.int16).tobytes()
                                yield resampled
                finally:
                    client.close()
                return
            raise SpeechServiceError('Coordinator speech provider is not configured')

    def configured_speech():
        from tabularium.core.speech import coordinator_profile
        from tabularium.paths import home
        profile = coordinator_profile(home() / listener().name, listener().name)
        if profile.tts == 'elevenlabs':
            if not os.environ.get('ELEVENLABS_API_KEY'):
                raise ValueError('The configured ElevenLabs speech key is missing; no alternate voice will be substituted.')
            return ConfiguredSpeech(profile)
        if profile.tts == 'openai' and profile.tts_voice:
            if not os.environ.get('OPENAI_API_KEY'):
                raise ValueError('The configured OpenAI speech key is missing; no alternate voice will be substituted.')
            return ConfiguredSpeech(profile)
        raise ValueError('The coordinator speech provider or voice is not configured correctly.')

    async def _play_speech(synthesizer, device, text):
        before_segments = device.output.captured_playout_segments
        underruns_before = device.output.underruns
        play_epoch = device.output.epoch
        device.gate.speaking = True
        pump_error = []

        def cancelled():
            return device.output.epoch != play_epoch or device.input.closed or device.input.error is not None

        def produce_queue(out_q):
            try:
                for chunk in synthesizer.iter_pcm_chunks(text, cancel_check=cancelled):
                    if cancelled():
                        break
                    out_q.put(chunk)
            except Exception as exc:
                pump_error.append(exc)
            finally:
                out_q.put(None)

        chunk_q = queue.Queue(maxsize=32)
        producer = threading.Thread(target=produce_queue, args=(chunk_q,), name='VoiceTTSStream', daemon=True)
        producer.start()
        try:
            while True:
                if cancelled():
                    return 'interrupted', 0.0
                try:
                    chunk = await asyncio.to_thread(chunk_q.get, True, 0.25)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                await device.output.push_pcm(chunk)
            if pump_error:
                print('TTS stream error: ' + str(pump_error[0]), flush=True)
                device.output.clear_buffer()
                return 'failed', 0.0
            if cancelled():
                return 'interrupted', 0.0
            device.output.flush()
            event = await device.output.wait_for_playout()
            if event.interrupted or device.output.epoch != play_epoch:
                outcome = 'interrupted'
            elif (device.output.captured_playout_segments > before_segments and event.playback_position > 0
                  and not device.input.error):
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
                saved, sounddevice.query_devices(), sounddevice.query_hostapis()
            )
            echo_cancellation = saved.get('echo_cancellation', True)
        in_info = sounddevice.query_devices(input_device, 'input')
        out_info = sounddevice.query_devices(output_device, 'output')
        apis = sounddevice.query_hostapis()
        api_name = apis[in_info['hostapi']]['name'] if isinstance(in_info, dict) and 'hostapi' in in_info else 'default'
        print('Microphone: ' + in_info['name'] + ' (' + api_name + ')', flush=True)
        print('Speaker: ' + out_info['name'] + ' (' + api_name + ')', flush=True)
        print('Software echo cancellation: ' + str(echo_cancellation), flush=True)

        followup_seconds = getattr(args, 'followup_seconds', 8)
        gate = VoiceGate(idle_seconds=args.idle_seconds, followup_seconds=followup_seconds)
        model = args.wake_model or args.home / listener().name / 'voice/models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20'
        speaker_model = args.home / listener().name / 'voice/models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx'

        device_holder = {}

        def activated():
            bridge.activate()
            dev = device_holder.get('device')
            if dev is not None:
                dev.output.clear_buffer()
            print('Wake word detected; listening.', flush=True)

        owner_file = args.home / listener().name / 'task_state/voice' / OWNER_VOICE
        owner_seen = owner_file.stat().st_mtime if owner_file.is_file() else None
        owner = load_owner_voice(owner_file)
        speaker_check = SpeakerCheck(speaker_model, owner=owner)
        print("Owner's voice: " + ('enrolled; requests are checked against it.' if owner is not None else
              'not enrolled; the first voice after each wake is taken as the speaker. Run the enrolment once.'), flush=True)
        device = AudioDevice(
            gate, model, input_device, output_device,
            on_activate=activated, echo_cancellation=echo_cancellation,
            speaker_check=speaker_check,
        )
        device_holder['device'] = device
        synthesizer = configured_speech()
        transport = VoiceAgent(
            bridge, gate, stt_client=create_stt(args.home),
            wake_root=model, speaker_check=speaker_check,
            on_accepted=getattr(device, 'acknowledge_sent', None),
        )
        owner = asyncio.current_task()

        async def stop_failed_audio():
            await device.failed.wait()
            device.output.clear_buffer()
            owner.cancel()

        watcher = asyncio.create_task(stop_failed_audio())
        reader = asyncio.create_task(device.listen(transport))
        last_mode = None
        last_health_at = 0.0
        try:
            device.start()
            print(listener().display + ' voice ready. Say "Hey ' + listener().display + '" and your request.', flush=True)
            previous_error = None
            while True:
                if device.input.error:
                    raise device.input.error
                now_ts = asyncio.get_running_loop().time()
                mode = ('speaking' if gate.speaking else
                        'thinking' if bridge.state.data.get('awaiting_reply') and not gate.active else
                        'followup' if gate.followup and gate.active else
                        'listening' if gate.active else 'sleeping')
                if mode != last_mode or now_ts - last_health_at >= 15.0:
                    peak_snapshot, device.peak_seen = getattr(device, 'peak_seen', 0), 0
                    try:
                        bridge.write_health(
                            mode, input_device=in_info['name'], output_device=out_info['name'],
                            api=api_name, mic_peak=peak_snapshot,
                        )
                    except OSError:
                        pass
                    last_mode, last_health_at = mode, now_ts
                    seen = owner_file.stat().st_mtime if owner_file.is_file() else None
                    if seen != owner_seen and not gate.open:
                        owner_seen = seen
                        speaker_check.owner = load_owner_voice(owner_file)
                        speaker_check.reset()
                        print("Owner's voice " + ('enrolled.' if speaker_check.owner is not None else 'removed.'), flush=True)

                if not gate.active and not gate.transcribing:
                    bridge.forget_question()
                try:
                    await asyncio.to_thread(bridge.flush)
                    previous_error = None
                except (OSError, ValueError) as exc:
                    label = type(exc).__name__
                    if label != previous_error:
                        print('Dashboard unavailable (' + label + '); requests remain saved and will retry.', flush=True)
                        previous_error = label

                if bridge.can_play(gate):
                    batch = bridge.replies()
                    voice_jobs_in_batch = {r.get('job') for r in batch if r.get('modality') == 'voice'}
                    for reply in batch:
                        if not bridge.can_play(gate):
                            break
                        if reply.get('modality') == 'silent':
                            bridge.begin_playback(reply)
                            bridge.end_playback('silent')
                            gate.sleep()
                            if hasattr(speaker_check, 'reset'):
                                speaker_check.reset()
                            print('Side-speech turn settled silently; asleep.', flush=True)
                            continue
                        if reply['modality'] == 'text':
                            if reply['channel'] == 'telegram' and reply['status'] == 'pending':
                                break
                            bridge.begin_playback(reply)
                            if reply['status'] == 'sent':
                                reply_body = reply.get('text') or ''
                                is_media_log = str(reply_body).startswith('[Sent ')
                                if reply['channel'] == 'telegram' and not is_media_log and reply.get('job') not in voice_jobs_in_batch:
                                    if needs_visual_text(reply_body):
                                        notice = spoken_telegram_notice(reply_body)
                                        outcome, _ = await _play_speech(synthesizer, device, notice)
                                        print('Telegram text reply ' + str(reply['id']) + ' delivered (' + outcome + ' notice).', flush=True)
                                    else:
                                        outcome, seconds = await _play_speech(synthesizer, device, reply_body)
                                        print('Conversational reply ' + str(reply['id']) + ' also spoken aloud (' + outcome + ', ' + str(round(seconds, 2)) + 's).', flush=True)
                                bridge.end_playback('text')
                                device.input.prepare_followup()
                            else:
                                bridge.end_playback('failed')
                            continue
                        bridge.begin_playback(reply)
                        print('Streaming reply ' + str(reply['id']) + ' (' + str(len(reply['text'])) + ' characters).', flush=True)
                        try:
                            outcome, seconds = await _play_speech(synthesizer, device, reply['text'])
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
                await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            if (bridge.state.data.get('playback') or {}).get('status') == 'playing':
                bridge.end_playback('interrupted')
            if device.input.error is not None:
                raise device.input.error
            raise
        finally:
            watcher.cancel()
            reader.cancel()
            device.input.cancel_transcriptions()
            await asyncio.gather(watcher, reader, return_exceptions=True)
            try:
                device.close()
            finally:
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


class _Stamped:
    """The log says when: every line carries its time."""

    def __init__(self, handle):
        self.handle, self.fresh = handle, True

    def write(self, text):
        for part in text.splitlines(True):
            if self.fresh:
                self.handle.write(time.strftime('%Y-%m-%d %H:%M:%S '))
            self.handle.write(part)
            self.fresh = part.endswith('\n')
        return len(text)

    def flush(self):
        self.handle.flush()


def enrol(args):
    """Record the owner once. The listener picks the voiceprint up by itself; no audio is kept."""
    from tabularium.channels.voice import VoiceBridge, listener, resolve_audio_devices
    if not AVAILABLE:
        raise RuntimeError('Voice needs the isolated audio environment.')
    home = Path(args.home).resolve()
    state = VoiceBridge(home).state
    device = args.input_device
    saved = state.data.get('audio')
    if device is None and saved:
        device = resolve_audio_devices(saved, sounddevice.query_devices(), sounddevice.query_hostapis())[0]
    info = sounddevice.query_devices(device, 'input')
    extra = None
    if hasattr(sounddevice, 'WasapiSettings') and sounddevice.query_hostapis(info['hostapi'])['name'] == 'Windows WASAPI':
        extra = sounddevice.WasapiSettings(auto_convert=True)
    channels = min(2, info['max_input_channels'])
    seconds = args.enrol_seconds
    print('Microphone: ' + info['name'])
    print('Talk normally for %d seconds, from where you usually sit, in the languages you use. Nobody else should speak.' % seconds)
    for n in (3, 2, 1):
        print(str(n) + '...', flush=True)
        time.sleep(1)
    print('Recording. Talk now.', flush=True)
    recorded = sounddevice.rec(round(seconds * RATE), samplerate=RATE, channels=channels, dtype='int16',
                               device=device, extra_settings=extra)
    sounddevice.wait()
    samples = recorded.astype(np.float32).mean(axis=1) / 32768.0
    check = SpeakerCheck(home / listener().name / 'voice/models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx')
    try:
        vector = owner_voice_from(check, samples)
    except ValueError as exc:
        raise SystemExit('Not enrolled. ' + str(exc))
    target = home / listener().name / 'task_state/voice' / OWNER_VOICE
    np.save(target, vector, allow_pickle=False)
    print('Enrolled. ' + listener().display + ' now takes requests only in this voice. To undo, delete ' + str(target))


def run(args):
    import sys
    from tabularium.channels.voice import listener
    if not AVAILABLE:
        raise RuntimeError('Voice needs the isolated audio environment. Use Start ' + listener().display + ' Voice.vbs or install the voice extra.')
    if args.devices:
        print(sounddevice.query_devices())
        return
    log_path = getattr(args, 'log_file', None)
    if log_path is None and (sys.stdout is None or Path(sys.executable).stem.lower() == 'pythonw'):
        log_path = Path(args.home).resolve() / 'logs' / (listener().name + '-voice.log')
    log_handle = None
    if log_path is not None:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(log_path, 'a', encoding='utf-8', buffering=1)     # appended to, never cleared
        sys.stdout = sys.stderr = _Stamped(log_handle)
    lock = socket.socket()
    try:
        lock.bind(('127.0.0.1', 8222))
        logging.basicConfig(level=logging.WARNING)
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        print('Voice stopped. ' + listener().display + ' tasks and messaging continue normally.', flush=True)
    finally:
        lock.close()
        if log_handle is not None:
            log_handle.flush()
