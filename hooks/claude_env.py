"""Which account a spawned `claude -p` call bills to, decided in one place.

Standard library only, shared by the hooks, compile.py, lint.py and the
Discord daemon's claude_invoke (the same arrangement as wiki_recall).

Two routes exist on the Mac Mini:

- API (the fleet's route since 2026-10-16). The Anthropic API on Andy's own
  API key, read from a private key file outside the repo (api_key). The
  conversational fleet and the memory pipeline (flush, compile, lint) run
  here. With no key configured, fleet_env raises instead of picking another
  route: the call fails loudly rather than billing somewhere unintended.

- Direct. Anthropic, on the Claude Code login (Max). The loop engineer uses it.

The Copilot proxy route (copilot-api on :4141 behind NB's model gateway on
:4142) was removed on 2026-12-12: the Copilot seat was employer-provided and
is going away, and since 2026-10-16 it only served as a silent fallback when
the key file was missing.

Both routes must start from an environment with NONE of the Anthropic routing
variables, because each one silently takes precedence:

- ANTHROPIC_BASE_URL sends the call elsewhere. A hook inherits it from
  whatever spawned the session, e.g. the desktop app's own URL inside a
  Claude desktop session.
- ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / ANTHROPIC_TOKEN replace the login
  with a key. ~/.hermes/.env, which the Telegram bridges load since
  2026-08-16, held a key with no credit until 2026-10-16, so a direct call
  spawned under it failed with "Credit balance is too low". The API route
  sets its key itself and never relies on an inherited one.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping

ROUTING_VARS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_TOKEN",
)

# The memory pipeline's model. Model ids in this repo are written in the API's
# dashed form (claude-opus-4-8).
PIPELINE_MODEL = "claude-opus-4-8"

# The API route's key: NB_ANTHROPIC_API_KEY when set, else the first line of
# this file (mode 0600, never in the repo). NB_ANTHROPIC_KEY_FILE moves it.
DEFAULT_API_KEY_FILE = "~/.config/neural-bridge/anthropic-api-key"

# Inherited from a Claude desktop or SDK session (flush runs inside those),
# CLAUDE_CODE_ENTRYPOINT makes a nested `claude -p` sign in through the host
# session and ignore ANTHROPIC_API_KEY: verified 2026-10-16 with an invalid
# key, which a clean environment rejects and the desktop environment did not.
# The API route drops it so the call bills the key.
HOST_AUTH_VARS = ("CLAUDE_CODE_ENTRYPOINT",)

# Agent and pipeline calls load no MCP server unless one is passed
# explicitly (the private grants, see scripts/discord_bot/private_tools.py).
# Without --strict-mcp-config every call inherited Andy's user-level servers:
# about 150 tool definitions per turn, paid tools (Kling) among them, and on
# Claude 5 enough prompt that a single file read failed "Prompt is too long".
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'


def direct_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of `env` that reaches Anthropic on the Claude Code login."""
    return {k: v for k, v in env.items() if k not in ROUTING_VARS}


def _setting(name: str, env: Mapping[str, str] | None) -> str:
    return ((env or {}).get(name) or os.environ.get(name) or "").strip()


def api_key(env: Mapping[str, str] | None = None) -> str | None:
    """The API route's key, or None when none is configured.

    NB_ANTHROPIC_API_KEY (from `env` or the process environment) wins;
    otherwise the first non-comment line of the key file. An inherited
    ANTHROPIC_API_KEY is deliberately ignored: it is whatever the parent
    process happened to load.
    """
    explicit = _setting("NB_ANTHROPIC_API_KEY", env)
    if explicit:
        return explicit
    path = os.path.expanduser(_setting("NB_ANTHROPIC_KEY_FILE", env) or DEFAULT_API_KEY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except OSError:
        pass
    return None


class MissingApiKey(RuntimeError):
    """The fleet needs the API key and none could be read."""


def api_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of `env` that reaches the Anthropic API on the configured key.

    Raises MissingApiKey (a RuntimeError) when no key is configured, rather
    than letting Claude Code fall back to the Max login, and raises an alert in
    the review queue so the failure reaches Andy's phone (claude_usage.alert)."""
    key = api_key(env)
    if not key:
        message = ("no Anthropic API key: set NB_ANTHROPIC_API_KEY or create "
                   f"{DEFAULT_API_KEY_FILE}")
        try:
            import claude_usage
            claude_usage.alert("api_key_missing", "Fleet has no readable Anthropic API key",
                               message)
        except Exception:
            pass
        raise MissingApiKey(message)
    out = {k: v for k, v in direct_env(env).items() if k not in HOST_AUTH_VARS}
    out["ANTHROPIC_API_KEY"] = key
    return out


def fleet_env(env: Mapping[str, str]) -> dict[str, str]:
    """The environment for a fleet or memory-pipeline `claude -p` call: always
    the API route (api_env), which raises when no key is configured."""
    return api_env(env)


_DOTTED_4X_RE = re.compile(r"^(claude-(?:opus|sonnet|haiku)-4)\.(\d+)$")


def route_model(model: str, env: Mapping[str, str] | None = None) -> str:
    """`model` in the API's id form: a dotted 4.x id (claude-opus-4.8, the old
    proxy spelling) becomes dashed (claude-opus-4-8). Claude 5 ids pass
    through unchanged. `env` is accepted for older callers and ignored."""
    return _DOTTED_4X_RE.sub(r"\1-\2", model)


# For a one-shot `claude -p` whose prompt carries everything it needs: no
# built-in tools, no skills or slash commands. Without these, every call loads
# Claude Code's tool definitions and skill listing whether it uses them or not:
# a one-line probe on 2026-10-20 (Claude Code 2.1.304, Haiku 4.5) took 25,096
# input tokens as the fleet called it and 8,777 with these, the same answer.
# Never on an agent turn, or on a call whose prompt asks it to read files.
NO_TOOLS_ARGS = ("--tools", "", "--disable-slash-commands")


def mcp_args(mcp_config: str | None = None) -> list[str]:
    """`claude -p` arguments that load exactly `mcp_config` (a path or JSON),
    or no MCP server at all."""
    return ["--strict-mcp-config", "--mcp-config", mcp_config or EMPTY_MCP_CONFIG]


# Warnings Claude Code prints that are true, and never the reason a call
# failed: the fleet uses no claude.ai connectors, and a retired-model notice
# is not an error. On 2026-09-30 the second one, cut to "Claude Op", was all
# the daemon showed of a failure whose cause was an API error on stdout.
BENIGN_STDERR = (
    "claude.ai connectors are disabled",
    "was retired on",
)

ERROR_SNIPPET_LIMIT = 300

# A resumed session that cannot continue: Claude Code pruned its file ("No
# conversation found with session ID", on stderr), or the conversation grew
# past the context window. Only these are worth a fresh session; any other
# failure would fail the same way again, at full price.
SESSION_UNUSABLE = ("no conversation found", "prompt is too long", "exceed context limit",
                    "exceeds the context window")
# Failures where the request never reached a model, or the API was briefly
# unable to serve it. Worth one more try; anything else is not.
TRANSIENT = ("overloaded", "api error: 500", "api error: 502", "api error: 503", "api error: 504",
             "api error: 529", "econnreset", "etimedout", "econnrefused", "connection error",
             "socket hang up", "fetch failed", "network error")


# The account cannot pay for the call: a spend limit Andy set in the Console
# (400 "You have reached your specified API usage limits"), the usage tier's
# cap (429 enforced_spend_limit_reached), or an empty credit balance. Retrying
# or falling back to another Anthropic model on the same account fails the same
# way, so these stop the call and raise an alert (claude_usage.record). Seen
# 2026-11-25, when another project on the key used up the shared limit.
HARD_STOP = ("reached your specified api usage limits", "enforced_spend_limit_reached",
             "credit balance is too low")


def hard_stop(err: str | None) -> bool:
    low = (err or "").lower()
    return any(marker in low for marker in HARD_STOP)


def session_unusable(err: str | None) -> bool:
    low = (err or "").lower()
    return any(marker in low for marker in SESSION_UNUSABLE)


def transient(err: str | None) -> bool:
    low = (err or "").lower()
    return any(marker in low for marker in TRANSIENT)


def error_snippet(stdout: str | None, stderr: str | None, *, limit: int = ERROR_SNIPPET_LIMIT) -> str:
    """One line naming why a `claude -p` call failed, for logs and Discord.

    Claude Code prints the API's own error on stdout ("API Error: 400 ...");
    stderr carries CLI warnings. Preference order: the line carrying the API
    error, then stderr with the benign warnings removed, then raw stderr,
    then the tail of stdout, then a marker. The 2026-09-25 flush outage and
    the 2026-09-30 Luna failure were both invisible for want of this.
    """
    out_lines = [l.strip() for l in (stdout or "").splitlines() if l.strip()]
    err_lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    api_error = next((l for l in out_lines if "API Error" in l), "")
    if api_error:
        text = api_error
    else:
        real = [l for l in err_lines if not any(b in l for b in BENIGN_STDERR)]
        text = " | ".join(real) or " | ".join(err_lines) or (out_lines[-1] if out_lines else "(no output)")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."
