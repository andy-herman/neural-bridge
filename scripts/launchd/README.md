# scripts/launchd/

`launchd` user agent for the Neural Bridge Discord bot daemon.

The daemon launches at user login (Mac Mini boot for the deploy target), restarts on crash with a 30s throttle, logs to `~/Library/Logs/neural-bridge/`.

## What's here

- `com.andyherman.neural-bridge.discord-bot.plist` — the launchd plist
- `install.sh` — copies the plist into `~/Library/LaunchAgents/` and bootstraps it
- `uninstall.sh` — bootouts and removes the plist
- `job-wrapper.sh` — the named sh wrapper the python jobs start (see below)
- `com.andyherman.neural-bridge.heartbeat.plist` and `...heartbeat-daily.plist` — the off-Mac heartbeat (see below)

## Pre-flight

Same as `scripts/discord_bot/README.md` pre-flight, plus:

- All 9 keychain bot tokens stored
- `agents.json` has real `authorized_user_ids`, `guild_id`, `default_repo`
- Senior-pm has Message Content Intent enabled in the Developer Portal
- venv exists at `~/Development/neural-bridge/.venv/` with `discord.py` installed
- Smoke-tested manually first (`.venv/bin/python -m scripts.discord_bot.main`) and confirmed all 9 bots come online

## Install

```bash
cd ~/Development/neural-bridge
chmod +x scripts/launchd/install.sh scripts/launchd/uninstall.sh
./scripts/launchd/install.sh
```

The install script:

1. Verifies `~/Development/neural-bridge/.venv/bin/python` exists (refuses to install otherwise — venv first)
2. Creates `~/Library/Logs/neural-bridge/` if missing
3. Copies the plist to `~/Library/LaunchAgents/`
4. If a previous version is loaded, `bootouts` it first
5. `bootstraps` the agent into the current GUI session
6. Verifies the agent loaded

## Verify

Tail the logs:

```bash
tail -f ~/Library/Logs/neural-bridge/discord-bot.stderr.log
```

Expected within a few seconds of install:

```
[discord_bot] loaded config: 9 agents, guild=..., authorized_users=1, default_repo=andy-herman/neural-bridge
[discord_bot] starting 9 agents...
[discord_bot] online: senior-pm (Senior PM) as ...
[discord_bot] online: research (Research) as ...
... (7 more)
[discord_bot] slash commands synced to guild ...
```

Then in Discord, `/pm-task request: launchd smoke test` should produce a clarification thread.

## Status

```bash
launchctl print "gui/$(id -u)/com.andyherman.neural-bridge.discord-bot" | head -20
```

Look for `state = running`. If it shows `state = exited` with a non-zero `last exit code`, check the stderr log.

## Uninstall

```bash
./scripts/launchd/uninstall.sh
```

This `bootouts` the agent and removes the plist from `~/Library/LaunchAgents/`. The logs at `~/Library/Logs/neural-bridge/` are kept; remove manually if you want.

## Manual control without uninstalling

Stop temporarily:

```bash
launchctl bootout "gui/$(id -u)/com.andyherman.neural-bridge.discord-bot"
```

Restart:

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.andyherman.neural-bridge.discord-bot.plist
```

## Plist hardcodes

The plist hardcodes `/Users/andyherman/...` because `~` does not expand inside plist values. If forking this repo to a different macOS user:

1. Find/replace `andyherman` with your username in the plist
2. Re-run `install.sh`

Environment variables set inside the plist:

- `USER=andyherman` — needed by `keychain.py`
- `HOME=/Users/andyherman` — for tilde expansion in `thread_map.py`
- `PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` — so `gh` and `claude` resolve
- `PYTHONUNBUFFERED=1` — log lines flush immediately

## Why the plists start a named sh wrapper instead of `.venv/bin/python`

macOS launchd pins each agent in `~/Library/LaunchAgents` to the code signature of the program it spawns (`launchctl print gui/$(id -u)/<label>` shows `managed LWCR`). Homebrew's python is ad-hoc signed, so every `brew upgrade python@3.14` gives it a new signature, and the venv python is a symlink to it. The next time each pinned job starts, launchd kills it with SIGKILL before it runs a line: `launchctl list` shows exit -9, and the logs stay empty. launchd then re-pins the job, so the run after that works. This is how the 2026-09-28 Python 3.14.7 upgrade cost Luna's Sep 28 20:10 evening and Sep 29 07:40 morning check-ins.

The pin appears to be set on the jobs launchd loads at login: in November 2026 every pinned job on the Mac Mini had been loaded at the 2026-09-25 boot, and every job bootstrapped after it, as `install.sh` does on each auto-reload, was unpinned. So a job that looks safe today is pinned again after the next reboot.

So every plist here that runs python starts a small `/bin/sh` script, and that script `exec`s the venv python, so the pin never sees Homebrew's binary. Each run writes a `=== <timestamp> start` line first, so a run that dies before printing still shows up in its log. The daemons that run under `/usr/bin/caffeinate` were already safe from that, since launchd pins caffeinate, not python. `scripts/test_launchd_plists.py` fails if a plist spawns a python directly.

The script is `job-wrapper.sh`, and each job starts its own copy, `~/.local/libexec/launchd/nb-<job>` (for example `nb-compile-nightly`). macOS lists a background item in System Settings > General > Login Items & Extensions under the name of the file launchd starts, so plists that started `/bin/sh -c` directly showed up as a long column of identical "sh" switches, which is easy to mistake for junk and turn off. `install.sh` installs a copy for every plist here that names one, before it bootstraps anything, and leaves an identical copy alone. The copies live outside the repo so a pull never changes a file a pinned job starts. Other projects' launchd jobs on the Mac Mini use the same folder. The always-on daemons (discord-bot, the Luna, Loid and council Telegram bridges, loop-engineer) start their wrapper too, and pass `/usr/bin/caffeinate -s -i` to it as arguments. Before that they showed up as identical "caffeinate" switches, and on 2026-11-29 those were switched off as junk, which stopped every agent on Discord and Telegram until 2026-11-30. The test fails if a plist starts `/bin/sh` or `caffeinate`, or a wrapper whose name doesn't match the last part of its label (`nb-copilot-api` for `com.andyherman.copilot-api`).

`install.sh` copies the wrappers for every plist here, but it only copies and re-bootstraps the plists in its `AGENTS` list. The Telegram bridges and loop-engineer are not on it, so a change to one of their plists takes a manual `launchctl bootout` and `launchctl bootstrap` of the installed copy (for luna-telegram, the symlink in `~/Library/LaunchAgents` points at this directory). auto-reload restarts the bridges in place, which keeps their old definition.

`luna-checkin-morning`, `luna-checkin-evening`, the four `loid-checkin-*` jobs (morning 08:30, lunch 12:30, afternoon 15:00, evening 19:30, daily) and `memory-canary` are not in `install.sh`. To install one the first time, copy `job-wrapper.sh` to the `~/.local/libexec/launchd/nb-<job>` path its plist names (or run `install.sh`, which copies every wrapper), copy the plist into `~/Library/LaunchAgents/`, and `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`. After editing one, copy it into `~/Library/LaunchAgents/`, check `launchctl print gui/$(id -u)/<label>` shows `state = not running`, then reload it with `launchctl bootout gui/$(id -u)/<label>` and `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`.

## Troubleshooting

- **Logs file empty for 30+ seconds:** the daemon may be erroring before it gets to the first log line. `launchctl print` to confirm.
- **`exited with status 1` on every restart:** check stderr log for the Python traceback. Usually a missing keychain entry or `agents.json` validation error.
- **`PrivilegedIntentsRequired` error:** Senior-pm doesn't have Message Content Intent enabled. Developer Portal → Senior PM application → Bot tab → Privileged Gateway Intents → Message Content Intent → on.
- **Bots all show offline:** check that you actually invited them to the Neural Bridge server. The keychain has tokens but if the bots aren't in the server they have nowhere to be online.

## Off-Mac heartbeat

Three outages in late 2026 were noticed only because agents went quiet, and the fleet's own alerts travel through Luna's Telegram bot, which goes down with everything else. `scripts/heartbeat.py` pings [Healthchecks.io](https://healthchecks.io), which alerts on its own:

- `heartbeat` (every 5 minutes): one ping when every always-on job is running (`ALWAYS_ON`), or a `/fail` ping naming those that are not. When the Mac is off, stuck at the FileVault unlock screen, offline, or this job is switched off, the pings stop and Healthchecks alerts after the grace period.
- `heartbeat-daily` (09:30): `/fail` when the last day's usage log has a spend-limit or credit error, when no Luna check-in succeeded, when today's Luna briefing is missing, or, if `sfltool dumpbtm` answers, when an always-on job is switched off in Login Items.

Setup, once:

1. On healthchecks.io (the free plan covers it), create two checks: `Mac mini fleet` with period 5 minutes and grace 10 minutes, and `Mac mini daily` with period 1 day and grace 2 hours. Add an integration that reaches your phone (Telegram, email, ntfy or Pushover).
2. Save the two ping URLs: `.venv/bin/python -m scripts.heartbeat configure`. They go to `~/.config/neural-bridge/healthchecks.json` (0600), never into this repo.
3. `.venv/bin/python -m scripts.heartbeat check` runs both checks and prints the result without pinging.

Until the config file exists both jobs log one line and ping nothing.

