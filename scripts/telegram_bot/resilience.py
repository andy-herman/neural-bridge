"""Keep the Telegram bridges talking through network blips.

Three gaps, found in the December 2026 review against python-telegram-bot
22.7's own source:

- Startup was not retried (`bootstrap_retries` defaults to 0), so a bridge
  that started while the network was down, as after a power cut, exited.
- With no error handler registered, every polling blip (`httpx.ConnectError`,
  a 502 "Bad Gateway") was logged as a full traceback. Real faults were hard
  to find among them.
- A reply that failed to send was lost, after the turn behind it had been
  paid for.

And one policy: `drop_pending_updates=True` threw away every message sent
while a bridge was down, a deploy restart included. Telegram holds updates
for about a day, so they are now kept, as Yor's gateway does since
2026-12-06.
"""

from __future__ import annotations

import asyncio
import traceback
from datetime import timedelta
from typing import Callable

from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

SEND_ATTEMPTS = 3
FIRST_DELAY = 1.0

# Keyword arguments for Application.run_polling.
POLLING = {"bootstrap_retries": -1, "drop_pending_updates": False}

_log: Callable[[str], None] = print


def configure(log: Callable[[str], None]) -> None:
    """Use the bridge's own log line for retries and errors."""
    global _log
    _log = log


def retryable(exc: BaseException) -> bool:
    """A failure that cannot have delivered the message. BadRequest would fail
    the same way again, and a TimedOut send may already have arrived, so
    neither is retried; both are NetworkError subclasses in PTB."""
    return isinstance(exc, NetworkError) and not isinstance(exc, (BadRequest, TimedOut))


def _seconds(value) -> float:
    if isinstance(value, timedelta):
        return value.total_seconds()
    try:
        return float(value)
    except (TypeError, ValueError):
        return 1.0


async def reply(message, text: str, attempts: int = SEND_ATTEMPTS, **kwargs):
    """message.reply_text, retried a few times when the send failed before
    reaching Telegram, or when Telegram asked to slow down."""
    delay = FIRST_DELAY
    for attempt in range(1, attempts + 1):
        try:
            return await message.reply_text(text, **kwargs)
        except RetryAfter as exc:
            if attempt == attempts:
                raise
            wait = _seconds(getattr(exc, "retry_after", 1))
            _log(f"SEND rate-limited, retrying in {wait:.0f}s ({attempt}/{attempts - 1})")
            await asyncio.sleep(wait)
        except NetworkError as exc:
            if not retryable(exc) or attempt == attempts:
                raise
            _log(f"SEND retry {attempt}/{attempts - 1} after {type(exc).__name__}: {exc}")
            await asyncio.sleep(delay)
            delay *= 2


async def on_error(update, context) -> None:
    """The Application's error handler. Network blips get one line, since
    polling retries them on its own; anything else gets its traceback."""
    err = context.error
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        _log(f"NETWORK {type(err).__name__}: {err}")
        return
    trace = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if err else ""
    _log(f"ERROR unhandled {type(err).__name__}: {err}\n{trace[-3000:]}")
