#!/usr/bin/env python3
"""Loid's scheduled health check-ins on Telegram.

    python -m scripts.telegram_bot.loid_checkin --kind lunch [--dry-run]

Andy uses Loid as a health coach: he tells Loid on Telegram what he ate and
whether he moved, and Loid logs it to the tracker at healthy.hermandev.com
through his private tracker tools (granted on Andy's own turns, see
private_tools.py). These check-ins are the other half: four times a day Loid
opens the conversation so the tracker gets filled in without Andy having to
remember to.

Modeled on luna_checkin.py, with the same rules:
  - a small purpose-built prompt, not the mention pipeline;
  - `[PASS]` is a first-class outcome, because a check-in that asks about
    something already logged is noise, and noise gets muted;
  - each sent message goes to checkin_log (Loid's own file), and loid_bridge
    folds it into the chat history, so when Andy answers, Loid knows what he
    asked.

Before writing, it reads today's summary from the tracker so it never asks
for what is already there. If the tracker or its key is unavailable, or the
model call fails, it still sends a plain version of that slot's question and
logs why. A missed check-in is worse than a generic one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib import error, parse, request

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.discord_bot import memory_telemetry as mem  # noqa: E402
from scripts.discord_bot.claude_invoke import (  # noqa: E402
    DEFAULT_MODEL,
    call_claude_sync_with_fallback,
    sanitize_untrusted_text,
)
from scripts.discord_bot.keychain import get_token  # noqa: E402
from scripts.discord_bot.mention import model_for  # noqa: E402
from scripts.env_file import load_default_env  # noqa: E402
from scripts.telegram_bot import checkin_log  # noqa: E402

AGENT_ID = "loid"
KEYCHAIN_SERVICE = "neural-bridge-telegram-loid"
ALLOWED_USERS_ENV = "LOID_TELEGRAM_ALLOWED_USERS"
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "loid_health_checkin_v1.md"

TRACKER_URL = "https://healthy.hermandev.com/api/loid"
TRACKER_KEYCHAIN_SERVICE = "healthy-tracker-coach"
TRACKER_TIMEOUT = 15

PASS_TOKEN = "[PASS]"
MAX_TELEGRAM_CHARS = 1500
CHECKIN_TIMEOUT = 180
CHECKIN_EFFORT = "low"

KIND_GUIDANCE = {
    "morning": (
        "Start of his day. Ask for the weigh-in and how he slept, but only the "
        "ones not logged yet. You can mention today's workout plan in a few "
        "words. If both are logged and there is nothing useful to add, pass."
    ),
    "lunch": (
        "Midday. Ask what he ate for lunch if lunch is not logged. Say how many "
        "calories he has left against his budget when a budget is set. If lunch "
        "is already logged, only send something if the numbers are worth a word."
    ),
    "afternoon": (
        "Mid-afternoon. Ask whether he has moved yet today and nudge water. If "
        "he already has solid moving minutes and decent water, pass or keep it "
        "to one line of encouragement."
    ),
    "evening": (
        "Evening. Ask what dinner was and whether the workout happened, "
        "skipping whichever is already logged. Say calories left against the "
        "budget when a budget is set. If the day's check-in is missing, ask how "
        "the day felt."
    ),
}

# What gets sent when the tracker or the model is unavailable.
FALLBACK_QUESTIONS = {
    "morning": "Morning. What did the scale say, and how did you sleep?",
    "lunch": "Lunch check. What did you eat?",
    "afternoon": "Afternoon check. Have you moved yet today? Drink some water too.",
    "evening": "Evening check. What was dinner, and did the workout happen?",
}


# ---------- tracker ----------

def fetch_summary(token: str | None, day: str | None = None,
                  timeout: int = TRACKER_TIMEOUT) -> tuple[dict | None, str]:
    """Today's tracker summary, or (None, reason). Never raises, never logs the key."""
    if not token:
        return None, f"no tracker key in keychain ({TRACKER_KEYCHAIN_SERVICE})"
    args = {"day": day} if day else {}
    body = json.dumps({"action": "summary", "args": args}).encode("utf-8")
    req = request.Request(TRACKER_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None, f"tracker returned HTTP {resp.status}"
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        return None, f"tracker returned HTTP {exc.code}"
    except (error.URLError, TimeoutError, OSError) as exc:
        return None, f"tracker unreachable: {type(exc).__name__}"
    except ValueError:
        return None, "tracker returned invalid JSON"
    if not isinstance(data, dict):
        return None, "tracker returned an unexpected shape"
    return data, ""


def _num(value) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def render_summary(s: dict) -> str:
    """The summary as short context lines for the prompt."""
    lines = [f"Day: {s.get('day') or s.get('today') or 'today'}"]

    missing = [m for m in (s.get("missing") or []) if isinstance(m, str)]
    lines.append("Not logged yet: " + (", ".join(missing) if missing else "nothing"))

    weight = s.get("weight") or {}
    latest = weight.get("latest") or {}
    if weight.get("today") is not None:
        lines.append(f"Weigh-in today: {_num(weight['today'])} lb")
    else:
        prev = f" (last {_num(latest['lb'])} lb on {latest.get('day')})" if latest.get("lb") is not None else ""
        lines.append(f"Weigh-in today: none yet{prev}")
    if weight.get("change_7d") is not None:
        lines.append(f"7-day weight change: {_num(weight['change_7d'])} lb")

    sleep = s.get("sleep")
    if isinstance(sleep, dict):
        lines.append(f"Sleep: {_num(sleep.get('hours'))} h (bed {sleep.get('bed')}, wake {sleep.get('wake')})")
    else:
        lines.append("Sleep: not logged")

    cal = s.get("calories") or {}
    if cal.get("budget") is not None:
        lines.append(f"Calories: {_num(cal.get('eaten', 0))} eaten of {_num(cal['budget'])} budget, "
                     f"{_num(cal.get('left'))} left")
    else:
        lines.append(f"Calories: {_num(cal.get('eaten', 0))} eaten (no budget set)")
    if cal.get("unknown_entries"):
        lines.append(f"Food entries without a calorie count: {_num(cal['unknown_entries'])}")

    food = [f for f in (s.get("food") or []) if isinstance(f, dict)]
    if food:
        items = "; ".join(
            f"{f.get('kind') or 'food'}: {f.get('name')}"
            + (f" ({_num(f['kcal'])} kcal)" if f.get("kcal") is not None else "")
            for f in food)
        lines.append("Food logged: <tracker-food>" + sanitize_untrusted_text(items, "tracker-food")
                     + "</tracker-food>")
    else:
        lines.append("Food logged: none")

    lines.append(f"Moving minutes: {_num(s.get('moving_minutes') or 0)}")
    workouts = [w for w in (s.get("tempo_workouts") or []) if isinstance(w, dict)]
    if workouts:
        lines.append("Workouts: " + sanitize_untrusted_text(
            "; ".join(f"{w.get('title')} {_num(w.get('minutes'))} min" for w in workouts), "tracker-food"))
    lines.append(f"Water: {_num(s.get('water_ml') or 0)} ml")
    if s.get("plan"):
        lines.append("Today's workout plan: " + sanitize_untrusted_text(str(s["plan"]), "tracker-food"))

    goal = s.get("goal")
    if isinstance(goal, dict):
        lines.append(f"Goal: {_num(goal.get('target_lb'))} lb target, "
                     f"{_num(goal.get('rate_lb_per_week'))} lb/week")

    checkin = s.get("checkin")
    if isinstance(checkin, dict):
        note = sanitize_untrusted_text(str(checkin.get("note") or ""), "tracker-food")
        lines.append(f"Day check-in: {checkin.get('status')}, feel {checkin.get('feel')}"
                     + (f", note: {note}" if note else ""))
    return "\n".join(lines)


# ---------- prompt and response ----------

HISTORY_TURNS = 8
HISTORY_TURN_CHARS = 400
EARLIER_CHECKINS_SECONDS = 18 * 3600


def recent_conversation(chat_ids: list[int], now: float | None = None) -> str:
    """The last few Telegram turns with Andy, plus today's earlier check-ins
    he has not answered yet (the bridge only folds those into its history when
    he replies), so a check-in can continue the conversation, not restart it."""
    import time

    from scripts.telegram_bot import history_store

    now = now if now is not None else time.time()
    saved = history_store.load("loid")
    lines: list[str] = []
    for cid in chat_ids[:1]:
        for turn in saved.get(cid, [])[-HISTORY_TURNS:]:
            text = turn["content"].strip().replace("\n", " ")
            if len(text) > HISTORY_TURN_CHARS:
                text = text[:HISTORY_TURN_CHARS].rstrip() + "…"
            lines.append(f"{turn['author']}: {text}")
        seen = "\n".join(lines)
        for entry in checkin_log.since(cid, now - EARLIER_CHECKINS_SECONDS, path=checkin_log.LOID_LOG_PATH):
            if entry["text"] not in seen:
                lines.append(f"Loid (earlier {entry.get('kind', '')} check-in, no reply yet): {entry['text']}")
    if not lines:
        return "_(nothing recent)_"
    return "<telegram-history>\n" + sanitize_untrusted_text("\n".join(lines), "telegram-history") \
        + "\n</telegram-history>"


def build_prompt(kind: str, context: str, history: str = "_(nothing recent)_",
                 template: str | None = None) -> str:
    tpl = template if template is not None else PROMPT_PATH.read_text(encoding="utf-8")
    return (tpl
            .replace("{kind}", kind)
            .replace("{kind_guidance}", KIND_GUIDANCE[kind])
            .replace("{context}", context)
            .replace("{history}", history))


def is_pass(response: str) -> bool:
    stripped = (response or "").strip().strip("`*_ \n.")
    return not stripped or stripped.upper() in ("PASS", PASS_TOKEN)


def clean_for_telegram(response: str) -> str:
    text = (response or "").strip()
    if len(text) > MAX_TELEGRAM_CHARS:
        text = text[: MAX_TELEGRAM_CHARS - 1].rstrip() + "…"
    return text


def generate(prompt: str) -> tuple[bool, str, str]:
    ok, stdout, err, _model = call_claude_sync_with_fallback(
        prompt, model_for(AGENT_ID) or DEFAULT_MODEL, timeout=CHECKIN_TIMEOUT, effort=CHECKIN_EFFORT,
        flush=False, no_tools=True, job="loid_checkin")
    return ok, stdout, err


# ---------- delivery ----------

def allowed_chat_ids() -> list[int]:
    raw = os.environ.get(ALLOWED_USERS_ENV, "").strip()
    return [int(t.strip()) for t in raw.split(",") if t.strip().isdigit()]


def send_telegram(chat_id: int, text: str, token: str, timeout: int = 15) -> bool:
    """Send one message as Loid's bot. Returns True on success. Never raises."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = request.Request(url, data=body, method="POST")
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (error.HTTPError, error.URLError, TimeoutError, OSError):
        return False


# ---------- main ----------

def compose(kind: str) -> tuple[str | None, str]:
    """The message to send (None means pass) and a note on how it was made."""
    summary, why = fetch_summary(get_token(TRACKER_KEYCHAIN_SERVICE))
    if summary is None:
        print(f"[{kind}] tracker unavailable ({why}); sending the plain question", file=sys.stderr)
        mem.record(mem.RETRIEVE, "loid_tracker", agent_id=AGENT_ID, ok=False, detail=why[:120])
        return FALLBACK_QUESTIONS[kind], f"fallback: {why}"
    mem.record(mem.RETRIEVE, "loid_tracker", agent_id=AGENT_ID, ok=True,
               detail=f"missing={','.join(summary.get('missing') or []) or 'none'}")

    ok, stdout, err = generate(build_prompt(kind, render_summary(summary),
                                            recent_conversation(allowed_chat_ids())))
    if not ok:
        print(f"[{kind}] generation failed ({err}); sending the plain question", file=sys.stderr)
        return FALLBACK_QUESTIONS[kind], f"fallback: generation failed: {err[:120]}"
    if is_pass(stdout):
        return None, "pass"
    return clean_for_telegram(stdout), "generated"


def main(argv: list[str] | None = None) -> int:
    load_default_env()

    parser = argparse.ArgumentParser(description="Loid health check-in on Telegram")
    parser.add_argument("--kind", choices=sorted(KIND_GUIDANCE), required=True)
    parser.add_argument("--dry-run", action="store_true",
                        help="build and generate, print, do not send")
    args = parser.parse_args(argv)

    message, how = compose(args.kind)
    if message is None:
        print(f"[{args.kind}] Loid passed (everything already logged).")
        mem.record(mem.WRITE, "loid_checkin", agent_id=AGENT_ID, ok=True, chars=0,
                   detail=f"{args.kind}: pass")
        return 0

    if args.dry_run:
        print(f"--- [{args.kind}] would send ({how}, {len(message)} chars) ---\n{message}")
        return 0

    chat_ids = allowed_chat_ids()
    if not chat_ids:
        print(f"no {ALLOWED_USERS_ENV} configured; nothing to send to", file=sys.stderr)
        return 2
    token = get_token(KEYCHAIN_SERVICE)
    if not token:
        print(f"no Telegram token in keychain ({KEYCHAIN_SERVICE})", file=sys.stderr)
        return 2

    sent = 0
    for cid in chat_ids:
        if send_telegram(cid, message, token):
            sent += 1
            checkin_log.record(cid, args.kind, message, path=checkin_log.LOID_LOG_PATH)
    mem.record(mem.WRITE, "loid_checkin", agent_id=AGENT_ID, ok=sent > 0, chars=len(message),
               detail=f"{args.kind}: {how[:80]}; sent to {sent}/{len(chat_ids)}")
    if sent == 0:
        print("check-in composed but delivery failed", file=sys.stderr)
        return 1
    print(f"[{args.kind}] sent to {sent} chat(s) ({how}), {len(message)} chars")
    return 1 if how.startswith("fallback") else 0


if __name__ == "__main__":
    sys.exit(main())
