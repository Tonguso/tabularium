"""The PC voice channel uses the coordinator's normal speech profile, never another default voice."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class VoiceIdentity(unittest.TestCase):
    def test_profile_matches_real_role_defaults_and_agent_overrides(self):
        from tabularium.core import speech, roster
        from tabularium.agents import identify, overrides
        from tabularium.agents.coordinator import CONFIG
        role = roster.current().by_role('coordinator')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        for content in ('', 'tts="openai"\ntts_voice="onyx"\ntts_instructions="Calm"\n',
                        'voice_env="CUSTOM_VOICE"\ntts_voice="fixture-voice"\n'):
            (folder / 'agent.toml').write_text(content)
            real = identify(CONFIG, role, overrides(folder))
            profile = speech.coordinator_profile(folder, role.name)
            for name in ('tts', 'tts_voice', 'voice_env', 'tts_instructions'):
                self.assertEqual(getattr(profile, name), getattr(real, name))

    def test_shared_elevenlabs_request_preserves_voice_settings_streaming_and_languages(self):
        from types import SimpleNamespace
        from tabularium.core import speech
        config = SimpleNamespace(voice_env='FIXTURE_VOICE', tts_voice='fallback')
        replacement = patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'fixture-key', 'FIXTURE_VOICE': 'usual-voice'})
        replacement.start()
        self.addCleanup(replacement.stop)
        for text, language in [('Hello sir', 'en'), ('你好', 'zh'), ('Hello 你好', None)]:
            request = speech.elevenlabs_request(config, text)
            self.assertTrue(request['url'].endswith('/usual-voice'))
            self.assertEqual(request['json']['voice_settings'], dict(stability=.5, similarity_boost=.75, speed=.95))
            self.assertEqual(request['json']['model_id'], speech.ELEVENLABS_TTS_MODEL)
            self.assertEqual(request['json'].get('language_code'), language)
            self.assertEqual(request['params'], {'output_format': 'opus_48000_128'})
            stream_req = speech.elevenlabs_request(config, text, output_format='pcm_16000', stream=True)
            self.assertTrue(stream_req['url'].endswith('/usual-voice/stream'))
            self.assertEqual(stream_req['params'], {'output_format': 'pcm_16000'})

    def test_speech_plain_text_strips_markdown_and_html_cleanly(self):
        from tabularium.core.speech import speech_plain_text
        raw = '<b>Status</b>: Check [the report](https://example.com/r) and `pytest -q`!'
        self.assertEqual(speech_plain_text(raw), 'Status: Check the report and pytest -q!')
