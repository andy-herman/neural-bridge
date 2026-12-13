"""claude_env.direct_env must remove every Anthropic routing variable.

Each of these silently overrides the Claude Code login. On 2026-09-25 flush
was found failing on every agent turn because it inherited the agent turn's
base URL, and direct calls under ~/.hermes/.env failed on its credit-less
API key.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_env  # noqa: E402

INHERITED = {
    "ANTHROPIC_BASE_URL": "https://inherited.invalid",
    "ANTHROPIC_API_KEY": "sk-ant-no-credit",
    "ANTHROPIC_AUTH_TOKEN": "tok",
    "ANTHROPIC_TOKEN": "tok",
    "PATH": "/usr/bin",
    "NB_AGENT_ID": "research",
}


class TestDirectEnv(unittest.TestCase):
    def test_strips_every_routing_variable(self):
        env = claude_env.direct_env(INHERITED)
        for key in claude_env.ROUTING_VARS:
            self.assertNotIn(key, env)

    def test_keeps_everything_else(self):
        env = claude_env.direct_env(INHERITED)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["NB_AGENT_ID"], "research")

    def test_does_not_mutate_the_input(self):
        source = dict(INHERITED)
        claude_env.direct_env(source)
        self.assertEqual(source, INHERITED)


if __name__ == "__main__":
    unittest.main()


class TestMcpArgs(unittest.TestCase):
    def test_no_config_loads_no_server(self):
        self.assertEqual(claude_env.mcp_args(), ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])

    def test_a_granted_config_is_the_only_one_loaded(self):
        self.assertEqual(claude_env.mcp_args("/tmp/private.json"),
                         ["--strict-mcp-config", "--mcp-config", "/tmp/private.json"])


class TestErrorSnippet(unittest.TestCase):
    CONNECTORS = ("claude.ai connectors are disabled because ANTHROPIC_API_KEY or another "
                  "auth source is set and takes precedence over your claude.ai login · Unset "
                  "it to load your organization's connectors")

    def test_api_error_on_stdout_wins(self):
        out = 'thinking...\nAPI Error: 400 {"error":{"message":"prefill"}}\n'
        self.assertEqual(claude_env.error_snippet(out, self.CONNECTORS),
                         'API Error: 400 {"error":{"message":"prefill"}}')

    RETIRED = "⚠ Claude Opus 4 was retired on June 15, 2026. Consider switching to a newer model."

    def test_luna_2026_09_30_names_the_403(self):
        # Replayed with Claude Code 2.1.207 against an upstream answering 403
        # "forbidden", as the old Copilot proxy did once its token went stale.
        # The daemon showed the connectors line and "⚠ Claude Op" (the
        # retirement warning); the cause was on stdout, after "Failed to
        # authenticate.", where a startswith("API Error") check never looked.
        out = "Failed to authenticate. API Error: 403 forbidden\n"
        err = f"⚠ {self.CONNECTORS}\n{self.RETIRED}\n"
        self.assertEqual(claude_env.error_snippet(out, err),
                         "Failed to authenticate. API Error: 403 forbidden")

    def test_benign_warnings_are_dropped_so_a_real_warning_shows(self):
        err = f"⚠ {self.CONNECTORS}\n{self.RETIRED}\n⚠ Something that actually matters\n"
        snip = claude_env.error_snippet("", err)
        self.assertEqual(snip, "⚠ Something that actually matters")

    def test_only_benign_lines_fall_back_to_them(self):
        self.assertEqual(claude_env.error_snippet("", self.CONNECTORS), self.CONNECTORS)

    def test_nothing_useful_falls_back_to_stdout_tail_then_marker(self):
        self.assertEqual(claude_env.error_snippet("partial answer\nlast line", ""), "last line")
        self.assertEqual(claude_env.error_snippet("", ""), "(no output)")
        self.assertEqual(claude_env.error_snippet(None, None), "(no output)")

    def test_truncates_and_flattens(self):
        snip = claude_env.error_snippet("", "x " * 400, limit=50)
        self.assertEqual(len(snip), 50)
        self.assertTrue(snip.endswith("..."))
        self.assertNotIn("\n", claude_env.error_snippet("", "a\nb\nc"))


class TestApiRoute(unittest.TestCase):
    """The fleet's only route: the Anthropic API on Andy's own key.

    The root conftest gives every test a fake NB_ANTHROPIC_API_KEY; these
    tests remove it so each one sets up exactly the key it means to have.
    """

    def setUp(self):
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("NB_ANTHROPIC_API_KEY", None)
        self.addCleanup(self._env.stop)

    def _key_file(self, text: str) -> str:
        import tempfile
        handle = tempfile.NamedTemporaryFile("w", suffix=".key", delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_no_key_means_fleet_env_refuses(self):
        # There is no fallback route: a missing key fails loudly.
        self.assertIsNone(claude_env.api_key({}))
        with self.assertRaises(claude_env.MissingApiKey):
            claude_env.fleet_env(INHERITED)

    def test_a_missing_key_raises_an_alert(self):
        import claude_usage
        with mock.patch.object(claude_usage, "alert") as alert, self.assertRaises(claude_env.MissingApiKey):
            claude_env.api_env(INHERITED)
        self.assertEqual(alert.call_args.args[0], "api_key_missing")
        self.assertTrue(issubclass(claude_env.MissingApiKey, RuntimeError), "older callers catch RuntimeError")

    def test_the_key_file_supplies_the_key(self):
        path = self._key_file("# Anthropic API key for the fleet\n\nsk-ant-test-file\n")
        env = {"NB_ANTHROPIC_KEY_FILE": path}
        self.assertEqual(claude_env.api_key(env), "sk-ant-test-file")
        self.assertEqual(claude_env.fleet_env(env)["ANTHROPIC_API_KEY"], "sk-ant-test-file")

    def test_the_env_key_wins_over_the_file(self):
        path = self._key_file("sk-ant-test-file\n")
        env = {"NB_ANTHROPIC_KEY_FILE": path, "NB_ANTHROPIC_API_KEY": "sk-ant-test-env"}
        self.assertEqual(claude_env.api_key(env), "sk-ant-test-env")

    def test_an_inherited_anthropic_api_key_is_not_a_fleet_key(self):
        # Whatever the parent loaded (e.g. ~/.hermes/.env) must not be billed.
        self.assertIsNone(claude_env.api_key({"ANTHROPIC_API_KEY": "sk-ant-inherited"}))
        with self.assertRaises(RuntimeError):
            claude_env.fleet_env({"ANTHROPIC_API_KEY": "sk-ant-inherited"})

    def test_a_leftover_nb_model_route_cannot_select_another_route(self):
        env = claude_env.fleet_env({**INHERITED, "NB_ANTHROPIC_API_KEY": "sk-ant-test-env",
                                    "NB_MODEL_ROUTE": "proxy"})
        self.assertNotIn("ANTHROPIC_BASE_URL", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-test-env")

    def test_api_env_sets_the_key_and_drops_every_inherited_route(self):
        env = claude_env.fleet_env({**INHERITED, "NB_ANTHROPIC_API_KEY": "sk-ant-test-env"})
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-test-env")
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_TOKEN"):
            self.assertNotIn(key, env)
        self.assertEqual(env["NB_AGENT_ID"], "research")

    def test_api_env_drops_the_host_session_entrypoint(self):
        # A desktop session's CLAUDE_CODE_ENTRYPOINT made a nested claude -p use
        # the host login and ignore the key (2026-10-16).
        env = claude_env.api_env({**INHERITED, "NB_ANTHROPIC_API_KEY": "sk-ant-test-env",
                                  "CLAUDE_CODE_ENTRYPOINT": "claude-desktop"})
        self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-test-env")

    def test_api_env_without_a_key_refuses_instead_of_using_the_max_login(self):
        with self.assertRaises(RuntimeError):
            claude_env.api_env(INHERITED)

    def test_route_model_dashes_4x_ids(self):
        self.assertEqual(claude_env.route_model("claude-opus-4.8"), "claude-opus-4-8")
        self.assertEqual(claude_env.route_model("claude-haiku-4.5", {}), "claude-haiku-4-5")
        self.assertEqual(claude_env.route_model("claude-opus-4-8"), "claude-opus-4-8")
        self.assertEqual(claude_env.route_model(claude_env.PIPELINE_MODEL), "claude-opus-4-8")
        self.assertEqual(claude_env.route_model("claude-sonnet-5"), "claude-sonnet-5")

    def test_no_proxy_route_is_left(self):
        for name in ("proxy_env", "proxy_base", "gateway_up", "proxy_supports", "route",
                     "ROUTE_PROXY", "DEFAULT_PROXY_BASE", "DEFAULT_GATEWAY_BASE", "PROXY_PLACEHOLDER_KEY"):
            self.assertFalse(hasattr(claude_env, name), name)


class TestFailureKinds(unittest.TestCase):
    def test_hard_stop(self):
        for err in ("exit_1:API Error: 400 You have reached your specified API usage limits. You will regain access on 2026-12-01",
                    'exit_1:API Error: 429 {"type":"error","error":{"type":"enforced_spend_limit_reached"}}',
                    "exit_1:API Error: 400 Your credit balance is too low to access the Anthropic API"):
            self.assertTrue(claude_env.hard_stop(err), err)
            self.assertFalse(claude_env.transient(err), "a spend limit is never retried")
            self.assertFalse(claude_env.session_unusable(err), "and never starts a fresh session")
        for err in ("timeout", "exit_1:API Error: 529 Overloaded", "", None):
            self.assertFalse(claude_env.hard_stop(err), err)

    def test_session_unusable(self):
        for err in ("exit_1:No conversation found with session ID: 1234",
                    "exit_1:API Error: 400 prompt is too long: 1052113 tokens > 1000000 maximum"):
            self.assertTrue(claude_env.session_unusable(err), err)
        for err in ("timeout", "exit_1:API Error: 500", "exit_1:error_max_budget_usd", "", None):
            self.assertFalse(claude_env.session_unusable(err), err)

    def test_transient(self):
        for err in ("exit_1:API Error: 529 Overloaded", "exit_1:API Error: 503 unavailable",
                    "exit_1:Connection error.", "exit_1:fetch failed"):
            self.assertTrue(claude_env.transient(err), err)
        for err in ("timeout", "exit_1:API Error: 400 bad", "json_decode: x", "", None):
            self.assertFalse(claude_env.transient(err), err)

