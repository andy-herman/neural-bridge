"""Shared pytest setup for hooks/ and scripts/.

hooks/claude_env.fleet_env() reads the API key from ~/.config/neural-bridge
on the Mac Mini, and raises when there is none. Without this, a test's key
would depend on the machine it runs on. Every test starts with a fake key
(never a real one); tests of the no-key case remove NB_ANTHROPIC_API_KEY.
The default key path is pointed at a nonexistent file too, so a test that
clears os.environ can never fall back to reading the real key.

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
    import sys
    from pathlib import Path
    hooks = str(Path(__file__).resolve().parent / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    import claude_env
    monkeypatch.setenv("NB_ANTHROPIC_API_KEY", "sk-ant-test-conftest-fake")
    monkeypatch.setenv("NB_ANTHROPIC_KEY_FILE", "/nonexistent/nb-test-anthropic-api-key")
    monkeypatch.setattr(claude_env, "DEFAULT_API_KEY_FILE", "/nonexistent/nb-test-default-anthropic-api-key")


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
