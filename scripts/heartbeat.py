"""Tell an outside service the fleet is alive, so silence raises an alert.

    python -m scripts.heartbeat fleet        every 5 minutes (launchd)
    python -m scripts.heartbeat daily        once a day (launchd)
    python -m scripts.heartbeat configure    save the two ping URLs (asks for them)
    python -m scripts.heartbeat check        run both checks, print, ping nothing

Why: three outages in late 2026 reached Andy only as agents that went quiet.
The always-on jobs were switched off in Login Items (2026-11-29, and again
after the 2026-12-05 reboot, for a week), a power dip left the Mac at the
FileVault unlock screen for a day, and a spend limit stopped every agent. Every
alert the fleet had went out through Luna's Telegram bot, which was down too.

So the Mac pings Healthchecks.io (healthchecks.io) and Healthchecks does the
alerting. If the pings stop, because the Mac is off, locked, offline or this
job was switched off, Healthchecks alerts after its grace period. If a ping
reports a failure, it alerts at once.

- fleet: every always-on job in ALWAYS_ON is running under launchd.
- daily: no spend-limit or credit error in the last day's usage log, Luna's
  briefing and check-ins ran today, and, when `sfltool dumpbtm` answers, no
  always-on job is switched off in Login Items. sfltool often hangs without
  printing anything (2026-12-12), so an unreadable listing is logged, not
  alerted; the fleet check catches the result anyway, since a switched-off
  job does not start after the next restart.

The ping URLs live in ~/.config/neural-bridge/healthchecks.json (0600), never
in this public repo. Ping bodies carry job names and counts only: no message
content, no personal data. With no config file the job logs one line and
exits, so installing it before the account exists is harmless.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG = Path(os.environ.get("NB_HEALTHCHECKS_CONFIG") or
              Path.home() / ".config" / "neural-bridge" / "healthchecks.json")
CHECKS = ("fleet", "daily")
PING_PREFIX = "https://hc-ping.com/"

# The jobs that must always run. Yor's gateway, Helios's Discord bot and
# copilot-api (Moonbase) are watched too: they went down with the rest.
ALWAYS_ON = (
    "com.andyherman.neural-bridge.discord-bot",
    "com.andyherman.neural-bridge.luna-telegram",
    "com.andyherman.neural-bridge.loid-telegram",
    "com.andyherman.neural-bridge.council-telegram",
    "com.andyherman.neural-bridge.model-gateway",
    "ai.hermes.gateway",
    "com.andyherman.trading-agent.discord",
    "com.andyherman.copilot-api",
)

USAGE_DIR = Path.home() / "Library" / "Application Support" / "neural-bridge" / "usage"
BRIEFINGS_DIR = Path.home() / "Documents" / "Luna Master" / "Agents" / "Luna" / "Briefings"
HARD_STOP = ("reached your specified api usage limits", "enforced_spend_limit_reached",
             "credit balance is too low")
DUMPBTM_TIMEOUT = 30


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", flush=True)


# ---------- the checks (pure where they can be) ----------

def job_running(label: str, uid: int | None = None) -> bool:
    """launchd has the job loaded and its process running."""
    uid = os.getuid() if uid is None else uid
    try:
        out = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(re.search(r"^\s*state = running\b", out, re.M))


def fleet_check(running=job_running) -> list[str]:
    """Problems with the always-on jobs; [] when all run."""
    return [f"not running: {label}" for label in ALWAYS_ON if not running(label)]


def disallowed_in_background(dump: str, labels=ALWAYS_ON) -> list[str]:
    """Labels that `sfltool dumpbtm` lists as disallowed (Login Items switched
    off). A switched-off job does not start at the next login."""
    bad = []
    for block in re.split(r"\n\s*#\d+:\n", dump):
        ident = re.search(r"Identifier:\s*(.+)", block)
        disp = re.search(r"Disposition:\s*\[([^\]]*)\]", block)
        if not ident or not disp:
            continue
        # Identifiers carry a type prefix: "8.com.andyherman.neural-bridge.luna-telegram".
        label = re.sub(r"^\d+\.", "", ident.group(1).strip())
        if label in labels and "disallowed" in disp.group(1):
            bad.append(label)
    return sorted(set(bad))


def dump_background_items(timeout: float = DUMPBTM_TIMEOUT) -> str | None:
    """`sfltool dumpbtm`, or None when it gives nothing usable. On this Mac it
    prints the whole listing within seconds and then does not exit (seen
    2026-11-29 and 2026-12-12), so it is stopped after `timeout` and what it
    printed is used if the listing is in it."""
    try:
        out = subprocess.run(["sfltool", "dumpbtm"], capture_output=True, text=True,
                             timeout=timeout).stdout
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
    except OSError:
        return None
    return out if "Identifier:" in out else None


def usage_since(since: datetime, usage_dir: Path = USAGE_DIR) -> list[dict]:
    rows = []
    for path in sorted(usage_dir.glob("claude-*.jsonl")) if usage_dir.is_dir() else []:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
                when = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
            except (ValueError, KeyError, TypeError):
                continue
            if when >= since:
                rows.append(row)
    return rows


def daily_check(now: datetime | None = None, dump: str | None = "", usage_dir: Path = USAGE_DIR,
                briefings_dir: Path = BRIEFINGS_DIR) -> list[str]:
    """Problems found once a day; [] when all is well. `dump` is the
    `sfltool dumpbtm` output, None when it could not be read."""
    now = now or datetime.now(timezone.utc)
    problems = []
    if dump:
        problems += [f"switched off in Login Items: {label}" for label in disallowed_in_background(dump)]
    rows = usage_since(now - timedelta(days=1), usage_dir)
    stops = [r for r in rows if r.get("route") == "api"
             and any(m in str(r.get("error", "")).lower() for m in HARD_STOP)]
    if stops:
        problems.append(f"Anthropic refused {len(stops)} call(s) in the last day: spend limit or credit")
    checkins = [r for r in rows if r.get("job") == "luna_checkin"]
    if not any(r.get("ok") for r in checkins):
        problems.append(f"no successful Luna check-in in the last day ({len(checkins)} tried)")
    today = datetime.now().strftime("%Y-%m-%d")
    if not (briefings_dir / f"{today}.md").exists():
        problems.append(f"no Luna briefing for {today}")
    return problems


# ---------- pinging ----------

def load_config(path: Path = CONFIG) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in CHECKS and str(v).startswith(PING_PREFIX)}


def ping(url: str, problems: list[str], attempts: int = 3) -> bool:
    """Success ping, or /fail with the problems as the body. Retried, since a
    missed ping is itself an alert."""
    target = url.rstrip("/") + ("/fail" if problems else "")
    body = ("\n".join(problems) if problems else "ok").encode("utf-8")[:10_000]
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(target, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2 ** attempt)
    return False


def run(check: str, config_path: Path = CONFIG) -> int:
    url = load_config(config_path).get(check)
    if not url:
        log(f"{check}: not configured ({config_path}); nothing pinged")
        return 0
    if check == "fleet":
        problems = fleet_check()
    else:
        dump = dump_background_items()
        if dump is None:
            log("daily: Login Items listing unavailable (sfltool gave nothing); skipped that part")
        problems = daily_check(dump=dump)
    sent = ping(url, problems)
    log(f"{check}: {'FAIL ' + '; '.join(problems) if problems else 'ok'} (ping {'sent' if sent else 'NOT sent'})")
    return 0 if sent else 1


def configure(path: Path = CONFIG) -> int:
    """Ask for the two ping URLs and save them, readable by this account only.
    Typed here, so they never pass through a chat."""
    data = load_config(path)
    for check in CHECKS:
        current = data.get(check, "")
        entered = input(f"Ping URL for the '{check}' check{' [' + current + ']' if current else ''}: ").strip()
        if entered:
            if not entered.startswith(PING_PREFIX):
                print(f"That is not a {PING_PREFIX} URL; nothing saved.")
                return 1
            data[check] = entered
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    print(f"Saved {', '.join(sorted(data))} to {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.heartbeat")
    parser.add_argument("command", choices=["fleet", "daily", "configure", "check"])
    args = parser.parse_args(argv)
    if args.command == "configure":
        return configure()
    if args.command == "check":
        dump = dump_background_items()
        print(f"Login Items listing: {'read' if dump else 'unavailable (sfltool gave nothing)'}")
        for name, problems in (("fleet", fleet_check()), ("daily", daily_check(dump=dump))):
            print(f"{name}: {'ok' if not problems else ''}")
            for p in problems:
                print(f"  - {p}")
        return 0
    return run(args.command)


if __name__ == "__main__":
    sys.exit(main())
