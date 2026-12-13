"""The Telegram bridges ride out network blips (resilience.py, 2026-12-12)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut  # noqa: E402

from scripts.telegram_bot import resilience  # noqa: E402


class FakeMessage:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def reply_text(self, text, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "sent"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def run(coro):
    with mock.patch.object(resilience.asyncio, "sleep", new=mock.AsyncMock()):
        return asyncio.run(coro)


class TestReply(unittest.TestCase):
    def setUp(self):
        self.lines = []
        resilience.configure(self.lines.append)

    def tearDown(self):
        resilience.configure(print)

    def test_a_connect_error_is_retried_until_it_sends(self):
        msg = FakeMessage(NetworkError("httpx.ConnectError: nodename nor servname"), NetworkError("Bad Gateway"))
        self.assertEqual(run(resilience.reply(msg, "hi")), "sent")
        self.assertEqual(msg.calls, 3)
        self.assertEqual(len(self.lines), 2)

    def test_it_gives_up_after_the_last_attempt(self):
        msg = FakeMessage(*[NetworkError("Bad Gateway")] * 3)
        with self.assertRaises(NetworkError):
            run(resilience.reply(msg, "hi"))
        self.assertEqual(msg.calls, 3)

    def test_a_timeout_or_bad_request_is_not_retried(self):
        # A timed-out send may have arrived; a bad request fails the same way.
        for exc in (TimedOut(), BadRequest("Can't parse entities")):
            with self.subTest(exc=type(exc).__name__):
                msg = FakeMessage(exc)
                with self.assertRaises(type(exc)):
                    run(resilience.reply(msg, "hi"))
                self.assertEqual(msg.calls, 1)

    def test_rate_limits_wait_and_retry(self):
        msg = FakeMessage(RetryAfter(3))
        self.assertEqual(run(resilience.reply(msg, "hi")), "sent")
        self.assertIn("rate-limited", self.lines[0])

    def test_keyword_arguments_pass_through(self):
        seen = {}

        class M:
            async def reply_text(self, text, **kwargs):
                seen.update(kwargs, text=text)
                return "ok"
        run(resilience.reply(M(), "hi", parse_mode="Markdown"))
        self.assertEqual(seen, {"text": "hi", "parse_mode": "Markdown"})


class TestErrorHandler(unittest.TestCase):
    def setUp(self):
        self.lines = []
        resilience.configure(self.lines.append)

    def tearDown(self):
        resilience.configure(print)

    def handle(self, err):
        asyncio.run(resilience.on_error(None, mock.Mock(error=err)))
        return self.lines[-1]

    def test_network_blips_get_one_line(self):
        line = self.handle(NetworkError("Bad Gateway"))
        self.assertEqual(line, "NETWORK NetworkError: Bad Gateway")

    def test_real_faults_keep_their_traceback(self):
        try:
            raise KeyError("missing")
        except KeyError as exc:
            line = self.handle(exc)
        self.assertTrue(line.startswith("ERROR unhandled KeyError"))
        self.assertIn("Traceback", line)


class TestBridges(unittest.TestCase):
    def test_every_bridge_waits_for_the_network_keeps_messages_and_handles_errors(self):
        self.assertEqual(resilience.POLLING, {"bootstrap_retries": -1, "drop_pending_updates": False})
        for name in ("luna_bridge", "loid_bridge", "council_bridge"):
            with self.subTest(bridge=name):
                text = (REPO_ROOT / "scripts" / "telegram_bot" / f"{name}.py").read_text()
                self.assertIn("**resilience.POLLING", text)
                self.assertIn("app.add_error_handler(resilience.on_error)", text)
                self.assertNotIn("drop_pending_updates=True", text)
                self.assertNotIn(".reply_text(", text, "every reply goes through resilience.reply")


if __name__ == "__main__":
    unittest.main()
