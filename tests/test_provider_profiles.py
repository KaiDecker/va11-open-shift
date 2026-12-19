from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from open_shift import cli, portable
from open_shift.byok import BYOKProvider
from open_shift.launcher import LaunchConfig, RuntimeSession
from open_shift.provider_api import (
    APIProtocol, BYOKConfig, BYOKConfigurationError, BYOKResponseError,
    ResponseFormat, ThinkingMode, build_payload, extract_output,
)
from open_shift.provider_profiles import agent_session
from open_shift.runtime_config import RuntimeConfigError, load_runtime_config
from test_byok import FakeTransport, action_json, context


class ProviderProtocolTests(unittest.TestCase):
    def test_messages_uses_native_headers_and_only_final_text(self) -> None:
        transport = FakeTransport({"content": [
            {"type": "thinking", "thinking": "ignore"},
            {"type": "text", "text": action_json()},
        ]})
        config = BYOKConfig("https://api.anthropic.com", "model", APIProtocol.ANTHROPIC_MESSAGES)
        action = BYOKProvider(config, "test-key", transport).decide(context())
        self.assertEqual(action.target_id, "dorothy")
        request = transport.calls[0]
        self.assertEqual(request["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(request["headers"]["x-api-key"], "test-key")
        self.assertEqual(request["headers"]["anthropic-version"], "2023-06-01")
        self.assertNotIn("Authorization", request["headers"])
        payload = request["payload"]
        self.assertIn("system", payload)
        self.assertGreater(payload["max_tokens"], 0)
        self.assertEqual([m["role"] for m in payload["messages"]], ["user"])
        self.assertNotIn("response_format", payload)
        with self.assertRaises(BYOKResponseError):
            extract_output(config.protocol, {"content": [{"type": "thinking", "text": action_json()}]})

    def test_full_endpoint_and_protocol_must_agree(self) -> None:
        for path, protocol in (("chat/completions", APIProtocol.CHAT_COMPLETIONS),
                               ("responses", APIProtocol.RESPONSES),
                               ("messages", APIProtocol.ANTHROPIC_MESSAGES)):
            url = "https://gateway.test/prefix/v1/" + path
            self.assertEqual(BYOKConfig(url + "/", "model", protocol).endpoint, url)
        with self.assertRaises(BYOKConfigurationError):
            BYOKConfig("https://gateway.test/v1/responses", "model", APIProtocol.CHAT_COMPLETIONS)

    def test_prompt_only_still_parses_and_validates_json(self) -> None:
        config = BYOKConfig("https://relay.test/v1", "model", response_format=ResponseFormat.PROMPT_ONLY)
        transport = FakeTransport({"choices": [{"message": {"content": action_json()}}]})
        self.assertEqual(BYOKProvider(config, "test-key", transport).decide(context()).target_id, "dorothy")
        self.assertNotIn("response_format", transport.calls[0]["payload"])
        responses = BYOKConfig(config.base_url, "model", APIProtocol.RESPONSES, ResponseFormat.PROMPT_ONLY)
        payload = build_payload(responses, "instruction", "content", "name", {})
        self.assertNotIn("text", payload)
        self.assertFalse(payload["store"])

    def test_model_or_lookalike_host_does_not_trigger_deepseek_defaults(self) -> None:
        for url in ("https://api.deepseek.com.example.org/v1", "https://relay.test/deepseek.com",
                    "https://api.deepseek.com/v1/responses"):
            args = cli._build_parser().parse_args(["serve-bridge", "--provider-base-url", url,
                                                   "--provider-model", "deepseek-v4-flash"])
            with patch.dict(os.environ, OPEN_SHIFT_API_KEY="test-key"):
                config = cli._provider_factory(args)().config
            self.assertIs(config.thinking_mode, ThinkingMode.DEFAULT)
            self.assertNotIn("thinking", build_payload(config, "system", "content", "name", {}))

    def test_unsafe_addresses_and_headers_are_rejected(self) -> None:
        for url in ("http://relay.test", "https://user:private@relay.test", "https://relay.test?key=private",
                    "https://relay.test:99999", "https://relay.test/\nprivate"):
            with self.assertRaises(BYOKConfigurationError) as error:
                BYOKConfig(url, "m")
            self.assertNotIn("private", str(error.exception))
        with self.assertRaises(BYOKConfigurationError):
            BYOKProvider(BYOKConfig("https://api.example.org", "model"), "invalid\r\nkey")


class PortableProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "OpenShift/providers"
        self.default = self.root / "agent.toml"
        self.default.write_text('[provider]\nbase_url="https://api.deepseek.com"\nmodel="deepseek-v4-flash"')
        self.out = io.StringIO()
        self.enterContext(redirect_stdout(self.out))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root), OPEN_SHIFT_API_KEY="original-key"))

    def test_saved_profiles_isolate_credentials_even_after_errors(self) -> None:
        url = "https://relay.test/gateway/v1/responses"
        for answers, model, protocol in [
            (["5", url, "relay-model", "2", "a"], "relay-model", APIProtocol.RESPONSES),
            (["3", "claude-model", "b"], "claude-model", APIProtocol.ANTHROPIC_MESSAGES),
            (["6"], "relay-model", APIProtocol.RESPONSES),
            (["7"], "claude-model", APIProtocol.ANTHROPIC_MESSAGES),
        ]:
            with patch("builtins.input", side_effect=answers), patch("getpass.getpass", return_value="session-key"):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    with agent_session(self.default, self.directory) as config:
                        self.assertEqual(config.provider_model, model)
                        self.assertEqual(config.provider_protocol, protocol)
                        self.assertEqual(os.environ["OPEN_SHIFT_API_KEY"], "session-key")
                        self.assertNotIn("session-key", str(cli.runtime_options(config)))
                        raise RuntimeError("interrupted")
            self.assertEqual(os.environ["OPEN_SHIFT_API_KEY"], "original-key")
        files = list(self.directory.glob("*.toml"))
        self.assertEqual(len(files), 2)
        output = self.out.getvalue() + "".join(path.read_text(encoding="utf8") for path in files)
        for secret in ("original-key", "session-key"):
            self.assertNotIn(secret, output)

    def test_default_only_reuses_key_for_official_host(self) -> None:
        with patch("builtins.input", return_value=""), patch("getpass.getpass") as prompt:
            with agent_session(self.default, self.directory):
                prompt.assert_not_called()
        self.default.write_text('[provider]\nbase_url="https://api.deepseek.com.test/v1"\nmodel="m"')
        with patch("builtins.input", return_value=""), patch("getpass.getpass", return_value="relay-key"):
            with agent_session(self.default, self.directory):
                self.assertEqual(os.environ["OPEN_SHIFT_API_KEY"], "relay-key")

    def test_toml_infers_protocol_and_rejects_conflicts(self) -> None:
        for path, protocol in (("responses", APIProtocol.RESPONSES), ("messages", APIProtocol.ANTHROPIC_MESSAGES)):
            text = f'[provider]\nbase_url="https://gateway.test/v1/{path}"\nmodel="m"'
            self.default.write_text(text)
            self.assertIs(load_runtime_config(self.default).provider_protocol, protocol)
            self.default.write_text(text + '\nprotocol="chat_completions"')
            with self.assertRaises(RuntimeConfigError):
                load_runtime_config(self.default)

    def test_probe_uses_no_game_or_database(self) -> None:
        (self.root / "version.txt").write_text("test")
        with patch.object(sys, "argv", [str(self.root / "open-shift.pyz")]), \
                patch("builtins.input", side_effect=["4", "model", ""]), \
                patch("getpass.getpass", return_value="session-key"), \
                patch.object(portable, "steam_roots", side_effect=AssertionError), \
                patch("open_shift.provider_api.UrllibJsonTransport.post_json",
                      return_value={"choices": [{"message": {"content": action_json()}}]}) as post:
            self.assertEqual(portable.run(["--agent", "--test-provider"]), 0)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["url"],
                         "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        self.assertFalse(list(self.root.rglob("*.sqlite3")))

    def test_game_does_not_inherit_configured_key(self) -> None:
        config = LaunchConfig(self.root / "db", self.root / "ini", ("game",), self.root,
                              bridge_extra_args=("--provider-api-key-env", "CUSTOM_KEY"))
        with patch.dict(os.environ, CUSTOM_KEY="custom-secret"), patch("subprocess.Popen") as start:
            RuntimeSession(config).start_game()
        env = start.call_args.kwargs["env"]
        self.assertNotIn("CUSTOM_KEY", env)
        self.assertNotIn("OPEN_SHIFT_API_KEY", env)
