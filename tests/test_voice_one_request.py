"""One wake carries one request, in the owner's voice, heard from its first word.

Spoken audio (Windows System.Speech, two voices) goes through the real wake check, segmenter, speaker check and
gate on a virtual clock. The transcriber is the local recognizer, so the test hears what would have been sent.
"""
import asyncio
import importlib.util
import os
import queue
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

READY = bool(
    os.name == 'nt'
    and importlib.util.find_spec('sounddevice')
    and importlib.util.find_spec('sherpa_onnx')
    and os.environ.get('COORDINATOR_VOICE_WAKE_MODEL')
    and os.environ.get('VOICE_SPEAKER_MODEL')
)
LINES = {
    'wake': 'Hey Cato.',
    'same': 'Hey Cato, what is running right now?',
    'ask': 'What is running right now?',
    'more': 'And also check the calendar for Friday.',
    'side': 'Did you remember to buy the flowers for tomorrow?',
    'enrol': ('This is my normal speaking voice. I am reading a few sentences so the computer learns how I sound. '
              'The weather today is mild, the markets opened higher, and I would like a summary of the overnight '
              'news before the first meeting.'),
}
RATE = 16000


@unittest.skipUnless(READY, 'Run in the isolated voice environment with the wake and speaker models')
class OneRequestPerWake(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np
        from tabularium.channels import voice_livekit as voice
        cls.np, cls.voice = np, voice
        cls.folder = tempfile.TemporaryDirectory()
        script = ['Add-Type -AssemblyName System.Speech',
                  '$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,'
                  '[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,[System.Speech.AudioFormat.AudioChannel]::Mono)',
                  '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer']
        for person, name in (('owner', 'Microsoft David Desktop'), ('other', 'Microsoft Zira Desktop')):
            script.append(f"$s.SelectVoice('{name}')")
            for key, line in LINES.items():
                script.append(f"$s.SetOutputToWaveFile('{Path(cls.folder.name) / (person + '-' + key + '.wav')}', $f)")
                script.append(f"$s.Speak('{line}')")
        script.append('$s.SetOutputToNull(); $s.Dispose()')
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', '\n'.join(script)],
                       check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        cls.wake = voice.WakeWord(Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL']))
        cls.owner = voice.owner_voice_from(voice.SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL']),
                                           cls.said('owner', 'enrol') / 32768.0)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    @classmethod
    def said(cls, person, key):
        with wave.open(str(Path(cls.folder.name) / f'{person}-{key}.wav'), 'rb') as source:
            return cls.np.frombuffer(source.readframes(source.getnframes()), dtype=cls.np.int16).astype(cls.np.float32)

    def quiet(self, seconds):
        return self.np.zeros(int(seconds * RATE), self.np.float32)

    async def hear(self, parts, owner=None, reply_at=None):
        """Play the audio into the microphone; return [(second, words)] of what was sent to the coordinator."""
        np, voice = self.np, self.voice
        from tabularium.channels.voice import VoiceGate
        now = [0.0]
        gate = VoiceGate(clock=lambda: now[0])
        check = voice.SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'], owner=owner)
        self.wake._reset_local_buffers()
        self.wake._rms_floor.clear()
        microphone = voice.Microphone(gate, self.wake, conversation=check)
        sent = []

        class Local:
            async def recognize(inner, frame):
                samples = np.frombuffer(frame.data, dtype=np.int16).astype(np.float32) / 32768
                words = []
                for start in range(0, len(samples), 2 * RATE):          # the local recognizer takes short pieces
                    stream = self.wake.sense_voice.create_stream()
                    stream.accept_waveform(RATE, samples[start:start + 2 * RATE])
                    self.wake.sense_voice.decode_stream(stream)
                    words.append(stream.result.text.strip())
                return SimpleNamespace(alternatives=[SimpleNamespace(text=' '.join(words))])

        bridge = SimpleNamespace(enqueue=lambda text: sent.append((round(now[0]), text)) or 'voice-x', dismiss=lambda: None)
        agent = voice.VoiceAgent(bridge, gate, stt_client=Local(), wake_root=Path(os.environ['COORDINATOR_VOICE_WAKE_MODEL']),
                                 speaker_check=check)
        microphone.on_utterance = agent.transcribe

        class Counted(queue.Queue):
            taken = 0

            def get(inner, *a, **k):
                Counted.taken += 1
                return super().get(*a, **k)

        Counted.taken = 0
        microphone.frames = Counted()

        async def consume():
            async for _ in microphone:
                pass

        consumer = asyncio.create_task(consume())
        audio = np.clip(np.concatenate(parts), -32768, 32767).astype(np.int16)
        replied, fed = False, 0
        try:
            for i in range(0, len(audio) - 160 + 1, 160):
                now[0] = i / RATE
                if reply_at is not None and not replied and now[0] >= reply_at:
                    replied = True
                    microphone.prepare_followup()       # the coordinator has just finished speaking its reply
                microphone.frames.put(audio[i:i + 160].tobytes())
                fed += 1
                while Counted.taken <= fed or not microphone.frames.empty():
                    await asyncio.sleep(0)
                    if consumer.done():
                        consumer.result()
            for task in list(microphone._tasks):
                await task
        finally:
            microphone.closed = True
            consumer.cancel()
        return sent

    async def test_a_request_in_the_same_breath_as_the_wake_phrase_arrives_from_its_first_word(self):
        sent = await self.hear([self.quiet(2), self.said('owner', 'same'), self.quiet(4)], owner=self.owner)
        self.assertEqual(len(sent), 1)
        self.assertIn('what is running', sent[0][1].casefold())

    async def test_a_pause_for_thought_does_not_cut_the_request_in_two(self):
        # the recordings carry about 0.9 s of silence between the two sentences
        sent = await self.hear([self.quiet(2), self.said('owner', 'wake'), self.quiet(1), self.said('owner', 'ask'),
                                self.said('owner', 'more'), self.quiet(4)], owner=self.owner)
        self.assertEqual(len(sent), 1)
        self.assertIn('running', sent[0][1].casefold())
        self.assertIn('calendar', sent[0][1].casefold())

    async def test_what_the_owner_says_to_someone_else_while_the_coordinator_works_is_not_sent(self):
        for owner in (self.owner, None):
            sent = await self.hear([self.quiet(2), self.said('owner', 'wake'), self.quiet(1.2), self.said('owner', 'ask'),
                                    self.quiet(3), self.said('owner', 'side'), self.quiet(4), self.said('owner', 'side'),
                                    self.quiet(4)], owner=owner)
            self.assertEqual(len(sent), 1, sent)
            self.assertIn('running', sent[0][1].casefold())

    async def test_another_voice_cannot_make_a_request_once_the_owner_is_enrolled(self):
        sent = await self.hear([self.quiet(2), self.said('other', 'wake'), self.quiet(1.2), self.said('other', 'ask'),
                                self.quiet(3), self.said('other', 'ask'), self.quiet(4)], owner=self.owner)
        self.assertEqual(sent, [])

    async def test_a_late_reply_still_opens_one_follow_up_and_only_in_the_owners_voice(self):
        start = [self.quiet(2), self.said('owner', 'wake'), self.quiet(1.2), self.said('owner', 'ask'), self.quiet(40)]
        # the reply is spoken 44 s in; the owner answers it, then talks to someone else
        sent = await self.hear(start + [self.said('owner', 'more'), self.quiet(4), self.said('owner', 'side'),
                                        self.quiet(4)], owner=self.owner, reply_at=44)
        self.assertEqual(len(sent), 2, sent)
        self.assertIn('calendar', sent[1][1].casefold())
        sent = await self.hear(start + [self.said('other', 'ask'), self.quiet(4)], owner=self.owner, reply_at=44)
        self.assertEqual(len(sent), 1, sent)

    async def test_the_follow_up_window_closes_after_seconds_of_silence(self):
        sent = await self.hear([self.quiet(2), self.said('owner', 'wake'), self.quiet(1.2), self.said('owner', 'ask'),
                                self.quiet(22), self.said('owner', 'side'), self.quiet(4)], owner=self.owner, reply_at=15)
        self.assertEqual(len(sent), 1, sent)

    def test_enrolment_refuses_a_recording_of_two_voices_or_too_little_speech(self):
        np, voice = self.np, self.voice
        check = voice.SpeakerCheck(os.environ['VOICE_SPEAKER_MODEL'])
        with self.assertRaises(ValueError):
            voice.owner_voice_from(check, self.said('owner', 'ask') / 32768.0)
        both = np.concatenate([self.said('owner', 'enrol'), self.said('other', 'enrol')]) / 32768.0
        with self.assertRaises(ValueError):
            voice.owner_voice_from(check, both)


if __name__ == '__main__':
    unittest.main()
