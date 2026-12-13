"""Luna Telegram bridge — parallel transport to the Discord daemon.

Lets Andy talk to Luna in Telegram with the same brain, same notes.md
auto-injection, same vault read access, same Honcho memory pool as her
Discord side. Different transport, same agent.

Reuses NB's existing infrastructure:
  - mention.build_mention_prompt for prompt assembly (auto-injects Luna's
    notes.md, weekly lessons, Echo voice profile, Honcho peer card)
  - claude_invoke.call_claude for the LLM subprocess call
  - session_store.SESSION_STORE for --resume session continuity across turns
  - honcho_client.submit_turn for shared peer-memory capture

Also hosts the review queue's surface (scripts/review_queue/surface.py): the
pusher loop that sends queue items as cards with buttons, the button
callbacks, and /queue. Same bot, same allowlist.

Does NOT yet support:
  - Handoffs to other agents (Discord-only for now)
  - Slash commands
  - Attachment ingest (images, documents)
  - PR proposals / structured action blocks

Phase 1 scope: bidirectional text chat with persistent memory.

Usage:

    cd ~/Development/neural-bridge
    .venv/bin/python -m scripts.telegram_bot.luna_bridge

Or via launchd (see scripts/launchd/com.andyherman.neural-bridge.luna-telegram.plist).

Required:
  - python-telegram-bot installed in the venv
  - Luna's Telegram bot token in macOS keychain as
    `neural-bridge-telegram-luna` (account = $USER)
  - LUNA_TELEGRAM_ALLOWED_USERS env var: comma-separated Telegram user IDs
    that are allowed to talk to the bot. Empty = nobody talks (safety
    default — explicit allowlist required)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.discord_bot import agent_telemetry, honcho_client
from scripts.discord_bot.agent_runtime import TurnRequest, run_agent_turn
from scripts.discord_bot.keychain import get_token
from scripts.telegram_bot import resilience  # noqa: E402
from scripts.telegram_bot import checkin_log  # noqa: E402
from scripts.telegram_bot import history_store  # noqa: E402
from scripts.env_file import load_default_env  # noqa: E402
from scripts.review_queue import store as review_store  # noqa: E402
from scripts.review_queue.surface import QueueSurface  # noqa: E402


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

AGENT_ID = "luna"
KEYCHAIN_SERVICE = "neural-bridge-telegram-luna"

# Telegram's hard per-message cap. Long replies get chunked.
TELEGRAM_CHUNK_BUDGET = 3900  # leave headroom for the "(part N/M)" tag

# History budget — how many prior turns to include in each prompt build.
HISTORY_MAX_TURNS = 20

_logger = logging.getLogger("nb_telegram")


def _configure_logging() -> None:
    """Rotating file logger at the daemon entrypoint."""
    log_dir = Path.home() / "Library" / "Logs" / "neural-bridge"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "luna-telegram.log"

    logger = logging.getLogger("nb_telegram")
    if logger.handlers:
        return
    logger.setLevel(logging.INFO)
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [luna_telegram] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    fh = RotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024, backupCount=7, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)


def log(msg: str) -> None:
    _logger.info(msg)


def _allowed_user_ids() -> set[int]:
    raw = os.environ.get("LUNA_TELEGRAM_ALLOWED_USERS", "").strip()
    if not raw:
        return set()
    result = set()
    for token in raw.split(","):
        token = token.strip()
        if token.isdigit():
            result.add(int(token))
    return result


def _is_authorized(update: Update) -> bool:
    user = update.effective_user
    if user is None:
        return False
    return user.id in _allowed_user_ids()


# ----------------------------------------------------------------------
# Conversation history (per chat, in-memory rolling window)
# ----------------------------------------------------------------------
# Session continuity inside Claude's process is handled by SESSION_STORE +
# --resume. This local history is what build_mention_prompt expects in the
# `history` arg — recent Telegram turns formatted as discord-style dicts.

_chat_history: dict[int, list[dict]] = {}
_history_loaded = False
BRIDGE_NAME = "luna"


def _ensure_history() -> None:
    """Load the history saved before the last restart, once."""
    global _history_loaded
    if not _history_loaded:
        _history_loaded = True
        for chat, turns in history_store.load(BRIDGE_NAME).items():
            _chat_history.setdefault(chat, turns)


def _push_history(chat_id: int, author: str, content: str) -> None:
    """Append a turn to the in-memory chat history, trimming to budget."""
    _ensure_history()
    hist = _chat_history.setdefault(chat_id, [])
    hist.append({"author": author, "content": content})
    if len(hist) > HISTORY_MAX_TURNS * 2:
        del hist[: len(hist) - HISTORY_MAX_TURNS * 2]
    history_store.save(BRIDGE_NAME, _chat_history)


def _chat_history_for(chat_id: int) -> list[dict]:
    _ensure_history()
    return list(_chat_history.get(chat_id, []))


# The newest check-in already in each chat's history (checkin_log.py).
_checkins_seen: dict[int, float] = {}


def _absorb_checkins(chat_id: int, now: float | None = None) -> int:
    """Put the scheduled check-ins this chat has not seen into its history, as
    Luna's own turns, so a reply to one ("that's done") has its context.
    Returns how many were added."""
    now = now if now is not None else time.time()
    after = _checkins_seen.get(chat_id, now - checkin_log.LOOKBACK_SECONDS)
    entries = checkin_log.since(chat_id, after)
    for entry in entries:
        _push_history(chat_id, "Luna", f"(my scheduled {entry.get('kind', '')} check-in) {entry['text']}")
    if entries:
        _checkins_seen[chat_id] = entries[-1]["ts"]
    else:
        _checkins_seen.setdefault(chat_id, after)
    return len(entries)


# ----------------------------------------------------------------------
# Telegram handlers
# ----------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        log(f"START unauthorized: user={update.effective_user.id if update.effective_user else '?'}")
        return
    msg = (
        "Hi Andy. This is Luna, on Telegram. I have my notes and my access to the vault. "
        "Same me you talk to on Discord — just a different room. What's on your mind?"
    )
    await resilience.reply(update.message, msg)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        log(f"MSG unauthorized: user={update.effective_user.id if update.effective_user else '?'}")
        return

    message = update.message
    if message is None or not message.text:
        return

    chat_id = message.chat_id
    text = message.text
    log(f"MSG inbound: chat={chat_id} chars={len(text)}")

    # Typing indicator while we work
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass

    absorbed = _absorb_checkins(chat_id)
    if absorbed:
        log(f"MSG absorbed {absorbed} check-in(s) into history: chat={chat_id}")

    # Build the prompt using NB's existing mention pipeline. The history
    # we pass is what Andy has typed + Luna has replied in this Telegram
    # chat, in the same shape build_mention_prompt expects.
    # Shared invocation core (prompt build, session, resume-retry, truncate).
    # Chunking, structured-block stripping, and Honcho capture stay here.
    result = await run_agent_turn(
        TurnRequest(
            agent_id=AGENT_ID,
            conversation_key=chat_id,
            message_content=text,
            channel_kind="DM",  # 1:1 chat — closest match to Discord DM
            history=_chat_history_for(chat_id),
            conversation_log_path="",  # no NB log file for Telegram turns yet
        ),
        log=log,
    )

    if result.setup_error:
        log(result.setup_error)
        await resilience.reply(message, "_(internal: mention prompt missing)_")
        return
    if not result.ok:
        await resilience.reply(message, f"_(I hit an error: `{result.error_reason[:200]}`. Try again.)_")
        return

    # Strip any structured action / attachments blocks (not yet supported on
    # Telegram — they'd show as raw markdown). Phase 2 will handle these.
    response = _strip_structured_blocks(result.response)

    if not response:
        log(f"MENTION empty response: chat={chat_id}")
        await resilience.reply(message, "_(I had nothing useful to add. Try rephrasing.)_")
        return

    # Chunk for Telegram's 4096-char wall
    chunks = _chunk_for_telegram(response)
    for i, chunk in enumerate(chunks):
        prefix = f"_(part {i + 1}/{len(chunks)})_\n" if len(chunks) > 1 else ""
        await resilience.reply(message, prefix + chunk)

    # Record turns in local history + submit to Honcho
    _push_history(chat_id, "Andy", text)
    _push_history(chat_id, "Luna", response)

    try:
        honcho_client.submit_turn(
            agent_id=AGENT_ID,
            user_message=text,
            agent_response=response,
            session_id=result.session_id,
        )
    except Exception:
        pass

    log(f"MSG done: chat={chat_id} response_chars={len(response)} chunks={len(chunks)}")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _strip_structured_blocks(text: str) -> str:
    """Remove fenced ```actions / ```attachments / ```handoff_to_squad blocks.

    Discord parses these as instructions to the daemon. Telegram doesn't
    (yet) so leaving them visible would be noise. Phase 2 will handle them.
    """
    import re

    pattern = re.compile(
        r"```(?:actions|attachments|handoff_to_squad)\s*\n.*?\n```\s*",
        re.DOTALL,
    )
    return pattern.sub("", text).strip()


def _chunk_for_telegram(text: str) -> list[str]:
    """Split text into Telegram-safe chunks at paragraph boundaries when possible."""
    text = text.strip()
    if len(text) <= TELEGRAM_CHUNK_BUDGET:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= TELEGRAM_CHUNK_BUDGET:
            chunks.append(remaining)
            break
        # Try to break on a double-newline boundary near the budget
        split_at = remaining.rfind("\n\n", 0, TELEGRAM_CHUNK_BUDGET)
        if split_at < TELEGRAM_CHUNK_BUDGET // 2:
            # No good paragraph break — fall back to single-newline, then hard cut
            split_at = remaining.rfind("\n", 0, TELEGRAM_CHUNK_BUDGET)
            if split_at < TELEGRAM_CHUNK_BUDGET // 2:
                split_at = TELEGRAM_CHUNK_BUDGET
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------

def main() -> None:
    # Config lives in ~/.hermes/.env so a hand run behaves like the
    # scheduled one. Anything already in the environment wins, so the
    # launchd plists keep overriding this.
    load_default_env()

    _configure_logging()

    allowed = _allowed_user_ids()
    if not allowed:
        log("FATAL: LUNA_TELEGRAM_ALLOWED_USERS unset or empty — refusing to start without an allowlist")
        sys.exit(2)

    token = get_token(KEYCHAIN_SERVICE)
    if not token:
        log(f"FATAL: keychain service '{KEYCHAIN_SERVICE}' not found — run security add-generic-password first")
        sys.exit(2)

    log(f"Luna Telegram bridge starting (allowed users: {sorted(allowed)})")

    queue = QueueSurface(store=review_store.Store(), repo=REPO_ROOT,
                         chat_ids=_allowed_user_ids, log=log)

    async def post_init(app: Application) -> None:
        await queue.start(app)
        agent_telemetry.ready(AGENT_ID)

    with agent_telemetry.runtime("telegram-luna", {AGENT_ID: True}, log=log):
        app: Application = (ApplicationBuilder().token(token)
                            .post_init(post_init).post_shutdown(queue.stop).build())
        app.add_handler(CommandHandler("start", cmd_start))
        queue.install(app)
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

        # Explicit updates preserve the review queue's callback buttons.
        resilience.configure(log)
        app.add_error_handler(resilience.on_error)
        app.run_polling(allowed_updates=["message", "callback_query"], **resilience.POLLING)


if __name__ == "__main__":
    main()
