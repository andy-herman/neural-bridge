"""Loid's Telegram bridge: private tools only on Andy's own turns, and his
scheduled health check-ins folded into the chat history."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.telegram_bot import checkin_log, history_store  # noqa: E402
from scripts.telegram_bot import loid_bridge as lb  # noqa: E402

ANDY = 7956689602


def user(uid: int, is_bot: bool = False):
    return SimpleNamespace(id=uid, is_bot=is_bot)


class TestOwnerInvoked(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(lb.os.environ, {lb.ALLOWED_USERS_ENV: str(ANDY)})
        p.start()
        self.addCleanup(p.stop)

    def test_allowlisted_human(self):
        self.assertTrue(lb._owner_invoked(user(ANDY)))

    def test_bot_unknown_or_missing(self):
        self.assertFalse(lb._owner_invoked(user(ANDY, is_bot=True)))
        self.assertFalse(lb._owner_invoked(user(12345)))
        self.assertFalse(lb._owner_invoked(None))


class TestProcessMessage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.dict(lb.os.environ, {lb.ALLOWED_USERS_ENV: str(ANDY)}),
            mock.patch.object(history_store, "HISTORY_DIR", root / "h"),
            mock.patch.object(checkin_log, "LOID_LOG_PATH", root / "loid.jsonl"),
            mock.patch.object(lb, "_chat_history", {}),
            mock.patch.object(lb, "_checkins_seen", {}),
            mock.patch.object(lb.honcho_client, "submit_turn"),
            mock.patch.object(lb.resilience, "reply", mock.AsyncMock()),
        ]
        for p in self.patches:
            p.start()
        self.captured = []

        async def fake_turn(req, log):
            self.captured.append(req)
            return SimpleNamespace(setup_error="", ok=True, response="Logged it. About 1460 left.",
                                   error_reason="", session_id="s")

        p = mock.patch.object(lb, "run_agent_turn", fake_turn)
        p.start()
        self.patches.append(p)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def process(self, from_user, chat_id=ANDY, text="had a turkey sandwich"):
        message = SimpleNamespace(chat_id=chat_id, from_user=from_user)
        context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=mock.AsyncMock()))
        asyncio.run(lb._process_message(message, context, text=text, kind="text"))
        return self.captured[-1]

    def test_andy_turn_is_owner_invoked(self):
        self.assertTrue(self.process(user(ANDY)).owner_invoked)

    def test_bot_turn_is_not(self):
        self.assertFalse(self.process(user(ANDY, is_bot=True)).owner_invoked)

    def test_checkin_reaches_the_reply_turn(self):
        checkin_log.record(ANDY, "lunch", "What did you have for lunch?",
                           path=checkin_log.LOID_LOG_PATH)
        req = self.process(user(ANDY))
        self.assertEqual(req.history[-1]["author"], "Loid")
        self.assertIn("What did you have for lunch?", req.history[-1]["content"])
        # And it survives a bridge restart, through history_store.
        saved = history_store.load("loid")[ANDY]
        self.assertIn("What did you have for lunch?", saved[0]["content"])


if __name__ == "__main__":
    unittest.main()
