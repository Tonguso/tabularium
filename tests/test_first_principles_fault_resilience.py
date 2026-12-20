"""First-principles transport and pre-effect inference resilience tests.

Covers the two structural invariants across the turn lifecycle:
1. Telegram transport owns per-thread session isolation, idle keep-alive eviction, stale-socket retry, bounded file
   download timeouts, and non-fatal presence hints (`send_chat_action`), without mutating conversation history before
   the guarded turn starts.
2. Inference routing enforces one pre-effect boundary (`has_acted`): before any tool executes, CLI/API transport drops
   (`ResultError` `ECONNREFUSED`, `ConnectionError`, 5xx) and CLI transcript-wrapper safeguard false-positives fail over
   cleanly (with one fast pre-effect retry on transient network/5xx errors); once any tool has started, automatic
   cross-route replay is forbidden.
"""
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import requests
import tests.agent_harness as agent_harness  # noqa: F401


class TelegramTransportOwnershipTests(unittest.TestCase):
    def test_stale_socket_on_typing_indicator_retries_and_never_aborts_turn_or_orphans_history(self):
        from tabularium.channels import owner_telegram
        from tabularium.core import roster

        with tempfile.TemporaryDirectory() as tmp:
            agent = agent_harness.make_agent(roster.by_role("coordinator").name, Path(tmp))
            bot = owner_telegram.OwnerBot("123456:ABCDEF_fake_token_for_unit_test", Path(tmp))
            agent.bot = bot

            # Simulate a dead pooled socket raising WinError 10054 on every HTTP send
            dead = requests.exceptions.ConnectionError(
                "('Connection aborted.', ConnectionResetError(10054, 'An existing connection was forcibly closed'))"
            )
            with patch.object(requests.Session, "request", side_effect=dead):
                # 1. Presence hint must return False, never raise
                self.assertFalse(bot.send_chat_action(owner_telegram.OWNER_CHAT_ID, "typing"))

                # 2. Full handle_message must complete the model turn cleanly despite dead Telegram typing socket
                agent.ensure_initialised(owner_telegram.OWNER_CHAT_ID)
                before_len = len(agent.conversations[owner_telegram.OWNER_CHAT_ID])
                sent = []
                agent.send_message = lambda chat, text, **kw: sent.append(str(text)) or True
                agent._run_turn_with_guard = Mock(return_value="Clean answer")
                msg = NS(
                    message_id=901,
                    date=1797704837,
                    text="Did the character survive?",
                    caption=None,
                    channel="telegram",
                    json={},
                    chat=NS(id=owner_telegram.OWNER_CHAT_ID, type="private"),
                    from_user=NS(id=owner_telegram.OWNER_USER_ID, is_bot=False),
                    reply_to_message=None,
                )
                agent.handle_message(msg)
                self.assertEqual(sent, ["Clean answer"])
                self.assertEqual(len(agent.conversations[owner_telegram.OWNER_CHAT_ID]), before_len + 1)

    def test_custom_request_sender_recovers_from_stale_keepalive_reset_on_fresh_session(self):
        from tabularium.channels import owner_telegram
        import telebot.apihelper as ah

        with tempfile.TemporaryDirectory() as tmp:
            bot = owner_telegram.OwnerBot("123456:ABCDEF_fake_token_for_unit_test", Path(tmp))
            self.assertIsNotNone(ah.CUSTOM_REQUEST_SENDER)

            calls = []
            ok_resp = Mock(status_code=200)
            ok_resp.json.return_value = {
                "ok": True,
                "result": {"file_id": "f1", "file_unique_id": "u1", "file_path": "voice/f1.ogg"},
            }
            ok_resp.text = '{"ok": true, "result": {"file_id": "f1", "file_unique_id": "u1", "file_path": "voice/f1.ogg"}}'

            def flaky_request(session_self, method, url, **kwargs):
                calls.append(id(session_self))
                if len(calls) == 1:
                    raise requests.exceptions.ConnectionError("ConnectionResetError(10054)")
                return ok_resp

            with patch.object(requests.Session, "request", flaky_request):
                info = bot.get_file("f1")
            self.assertEqual(info.file_path, "voice/f1.ogg")
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0], calls[1], "retry must replace the poisoned Session rather than reuse it")


class UnifiedPreEffectInferenceFailoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_claude_sdk_result_error_econnrefused_classifies_as_unavailable_not_crash(self):
        import claude_agent_sdk as sdk
        from claude_agent_sdk._errors import ResultError
        from tabularium.core import roster
        from tabularium.models import subscription_runtime as bridge
        from tabularium.models.provider_routing import Unavailable

        agent = agent_harness.make_agent(roster.by_role("coordinator").name, self.root)
        agent._background_boundary = lambda *a: []
        err_msg = (
            "Claude Code returned an error result: API Error: Connection refused — "
            "a firewall or proxy may be blocking it (ECONNREFUSED) (exit code: 1)"
        )

        async def broken_query(prompt, options):
            [m async for m in prompt]
            raise ResultError(err_msg, data={"subtype": "error_during_execution", "is_error": True, "result": err_msg})
            yield

        with patch.object(bridge, "find_cli", return_value="fake.exe"), patch.object(
            bridge, "subscription_ready", return_value=(True, "")
        ), patch.object(sdk, "create_sdk_mcp_server", return_value={}), patch.object(
            sdk, "query", side_effect=broken_query
        ):
            with self.assertRaises(Unavailable):
                bridge.run_claude(agent, [{"role": "user", "content": "hello"}], 1, "claude-opus-5-5")

    def test_pre_effect_transient_retry_and_cross_route_failover_including_safeguard_false_positive(self):
        from tabularium.models import provider_routing as routing

        agent = NS(
            AGENT_DIR=self.root,
            RUNTIME_DIR=self.root,
            _review_counts={},
            _strip_old_images=Mock(),
            OPENAI_API_KEY="fake",
            ANTHROPIC_API_KEY="fake",
            GEMINI_API_KEY="fake",
            send_message=Mock(),
            _inbox=NS(local=NS(tool_ids=set())),
            run_turn_openai=Mock(return_value="OpenAI fallback answer"),
            run_turn_anthropic=Mock(return_value="Anthropic API answer"),
        )
        routes = [
            {"kind": "anthropic_subscription", "model": "claude-opus-5-5"},
            {"kind": "openai_subscription", "model": "gpt-6.3-astra"},
        ]
        routing.save(self.root, {"enabled": True, "routes": routes})

        # Case 1: Brief network blip on primary recovers on immediate pre-effect retry without switching routes
        attempts = {"n": 0}

        def blip_then_ok(*args):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise routing.Unavailable("Claude service temporarily unavailable", 120)
            return "Recovered on primary"

        with patch.object(routing, "PRE_ACT_RETRY_DELAY", 0.0, create=True), patch(
            "tabularium.models.subscription_runtime.run_claude", side_effect=blip_then_ok
        ):
            self.assertEqual(routing.run(agent, [{"role": "user", "content": "hi"}], 1), "Recovered on primary")
        self.assertEqual(attempts["n"], 2)
        agent.run_turn_openai.assert_not_called()

        # Case 2: Raw ConnectionError before any tool ran fails over cleanly to OpenAI route; blocked after a tool ran
        with patch.object(routing, "PRE_ACT_RETRY_DELAY", 0.0, create=True), patch(
            "tabularium.models.subscription_runtime.run_claude",
            side_effect=ConnectionError("ConnectionResetError(10054)"),
        ):
            self.assertEqual(routing.run(agent, [{"role": "user", "content": "hi"}], 1), "OpenAI fallback answer")
        routing.atomic_json(self.root / "task_state/route_anthropic_subscription.json", {})

        agent._inbox.local.tool_ids = {"toolu_already_sent_email"}
        with patch(
            "tabularium.models.subscription_runtime.run_claude",
            side_effect=ConnectionError("ConnectionResetError(10054)"),
        ):
            with self.assertRaises(ConnectionError):
                routing.run(agent, [{"role": "user", "content": "hi"}], 1)

        # Case 3: Pre-effect Claude CLI `[reasoning_extraction]` safeguard false-positive hands off to OpenAI without cooling down Claude
        agent._inbox.local.tool_ids = set()
        flagged = routing.Declined(
            "Claude Code returned an error result: API Error: Opus 5.5's safeguards flagged this message. Details: `[reasoning_extraction]`"
        )
        with patch("tabularium.models.subscription_runtime.run_claude", side_effect=flagged):
            self.assertEqual(routing.run(agent, [{"role": "user", "content": "BVC formula?"}], 1), "OpenAI fallback answer")
        self.assertEqual(routing.read(self.root / "task_state/route_anthropic_subscription.json"), {})

        # Case 4: If NO non-Anthropic fallback route exists, Declined still surfaces so the owner gets the named safety notice
        routing.save(self.root, {"enabled": True, "routes": [{"kind": "anthropic_subscription", "model": "claude-opus-5-5"}]})
        with patch("tabularium.models.subscription_runtime.run_claude", side_effect=flagged):
            with self.assertRaises(routing.Declined):
                routing.run(agent, [{"role": "user", "content": "BVC formula?"}], 1)


if __name__ == "__main__":
    unittest.main()
