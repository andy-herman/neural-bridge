"""Shared pytest setup for hooks/ and scripts/.

hooks/claude_env.route() is the API route unless NB_MODEL_ROUTE=proxy, and
the Mac Mini has a key in ~/.config/neural-bridge. Without this, a test's
route would depend on the machine it runs on. Every test starts on the proxy
route, chosen explicitly, with no key; tests of the API route clear
NB_MODEL_ROUTE and set NB_ANTHROPIC_API_KEY themselves.

The review queue goes to a scratch database too: a missing key or a spend
limit raises an alert there (claude_usage.alert), and no test may reach the
real queue on Andy's phone.

Every `claude -p` call also appends a line to the fleet's usage log
(hooks/claude_usage.py). Tests fake those calls by the hundred, so each test
gets its own usage folder, never the real one.
"""
import pytest


@pytest.fixture(autouse=True)
def _no_ambient_model_route(monkeypatch):
    monkeypatch.setenv("NB_MODEL_ROUTE", "proxy")
    monkeypatch.delenv("NB_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("NB_ANTHROPIC_KEY_FILE", "/nonexistent/nb-test-anthropic-api-key")
    # A test that clears the whole environment would otherwise fall back to
    # the real key file in its default place: present on the Mac Mini, absent
    # in CI, so such a test passed here and failed there (2026-12-12).
    import sys
    from pathlib import Path
    hooks = str(Path(__file__).resolve().parent / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    import claude_env
    monkeypatch.setattr(claude_env, "DEFAULT_API_KEY_FILE", "/nonexistent/nb-test-default-api-key")


@pytest.fixture(autouse=True)
def _no_real_usage_log(monkeypatch, tmp_path):
    import sys
    from pathlib import Path
    hooks = str(Path(__file__).resolve().parent / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    import claude_usage
    monkeypatch.setattr(claude_usage, "USAGE_DIR", tmp_path / "nb-usage")


@pytest.fixture(autouse=True)
def _no_real_telegram_history(monkeypatch, tmp_path):
    from scripts.telegram_bot import history_store
    monkeypatch.setattr(history_store, "HISTORY_DIR", tmp_path / "nb-telegram-history")


@pytest.fixture(autouse=True)
def _no_real_review_queue(monkeypatch, tmp_path):
    monkeypatch.setenv("NB_REVIEW_QUEUE_DB", str(tmp_path / "nb-review-queue.db"))

