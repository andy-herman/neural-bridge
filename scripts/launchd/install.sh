#!/bin/bash
# Install Neural Bridge launchd user agents.
#
# Currently installs:
#   - com.andyherman.neural-bridge.discord-bot        (always-on Discord daemon)
#   - com.andyherman.neural-bridge.publish-prep       (Sunday 18:00 PT publish prep)
#   - com.andyherman.neural-bridge.compile-nightly    (03:00 daily concept compile)
#   - com.andyherman.neural-bridge.auto-reload        (every 2 min: pull main + reload daemon if daemon-relevant files changed)
#   - com.andyherman.neural-bridge.echo-synthesis     (Sunday 05:00: synthesize new Discord messages into Echo's structured profile files)
#   - com.andyherman.neural-bridge.echo-transcripts   (Daily 04:30: ingest new Claude Code session transcripts into Echo's claude-transcripts.md corpus)
#   - com.andyherman.neural-bridge.echo-mindframe     (Daily 04:45: ingest Andy-authored turns from MindFrame Discord logs into mindframe-conversations.md; no-op clean if source path missing)
#   - com.andyherman.neural-bridge.council-notes      (Daily 23:30: end-of-day summary for the council's meeting notes; no model call on a quiet day)
#   - com.andyherman.neural-bridge.heartbeat          (every 5 min: ping Healthchecks.io when every always-on job runs; silence alerts Andy off the Mac)
#   - com.andyherman.neural-bridge.heartbeat-daily    (Daily 09:30: ping Healthchecks.io when no spend-limit error hit and Luna's briefing and check-in ran)
#
# Idempotent: safe to run multiple times. Re-bootstraps any agent that's
# already loaded.
#
# CONFIG BELONGS IN ~/.hermes/.env, NOT IN THESE PLISTS.
#
# scripts/env_file.py loads that file from each daemon's main(), and anything
# already in the environment still wins, so a plist CAN override a value. It
# should not be the only place one lives: a variable set only in a plist works
# for the scheduled run and makes every hand run of the same code fail, which
# is how LUNA_TELEGRAM_ALLOWED_USERS hid until 2026-08-16.
#
# The plists intentionally keep only USER, PATH, HOME and PYTHONUNBUFFERED,
# which describe the launch context rather than the program's configuration.
#
# Note that com.andyherman.neural-bridge.luna-telegram is symlinked from
# ~/Library/LaunchAgents into this directory, so editing that plist edits a
# tracked file. The others are copies.
#
# summarize-weekly was removed 2026-08-16 along with the lessons_digest layer
# it fed. See docs/MEMORY_CONSOLIDATION.md.

set -euo pipefail

AGENTS=(
    "com.andyherman.neural-bridge.model-gateway"
    "com.andyherman.neural-bridge.discord-bot"
    "com.andyherman.neural-bridge.publish-prep"
    "com.andyherman.neural-bridge.compile-nightly"
    "com.andyherman.neural-bridge.auto-reload"
    "com.andyherman.neural-bridge.echo-synthesis"
    "com.andyherman.neural-bridge.echo-transcripts"
    "com.andyherman.neural-bridge.echo-mindframe"
    "com.andyherman.neural-bridge.council-notes"
    "com.andyherman.neural-bridge.heartbeat"
    "com.andyherman.neural-bridge.heartbeat-daily"
)

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCH_AGENTS_DIR="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/Library/Logs/neural-bridge"
VENV_PYTHON="${HOME}/Development/neural-bridge/.venv/bin/python"

# Pre-flight: venv exists?
if [[ ! -x "${VENV_PYTHON}" ]]; then
    echo "ERROR: ${VENV_PYTHON} not found." >&2
    echo "Run this first:" >&2
    echo "  cd ~/Development/neural-bridge" >&2
    echo "  python3 -m venv .venv" >&2
    echo "  source .venv/bin/activate" >&2
    echo "  pip3 install -r scripts/discord_bot/requirements.txt" >&2
    exit 1
fi

mkdir -p "${LAUNCH_AGENTS_DIR}"
mkdir -p "${LOG_DIR}"

# Named wrappers. A plist whose program sits in WRAPPER_DIR starts a copy of
# job-wrapper.sh named after the job, so System Settings > Login Items lists
# the job by that name instead of "sh". This covers every plist here, not just
# AGENTS, and runs before any bootstrap. An identical copy is left alone.
WRAPPER_DIR="${HOME}/.local/libexec/launchd"
mkdir -p "${WRAPPER_DIR}"
for plist in "${SOURCE_DIR}"/*.plist; do
    program=$(/usr/libexec/PlistBuddy -c "Print :ProgramArguments:0" "${plist}" 2>/dev/null) || continue
    [[ "${program}" == "${WRAPPER_DIR}/"* ]] || continue
    if ! cmp -s "${SOURCE_DIR}/job-wrapper.sh" "${program}"; then
        install -m 755 "${SOURCE_DIR}/job-wrapper.sh" "${program}"
        echo "Installed wrapper ${program}"
    fi
done

install_agent() {
    local label="$1"
    local plist="${label}.plist"
    local source_path="${SOURCE_DIR}/${plist}"
    local target_path="${LAUNCH_AGENTS_DIR}/${plist}"

    echo "Installing ${label}..."

    if [[ ! -f "${source_path}" ]]; then
        echo "  ERROR: source plist not found at ${source_path}" >&2
        return 1
    fi

    cp "${source_path}" "${target_path}"
    echo "  copied plist to ${target_path}"

    if launchctl print "gui/$(id -u)/${label}" >/dev/null 2>&1; then
        echo "  agent already loaded; unloading first..."
        launchctl bootout "gui/$(id -u)/${label}" || true
        # bootout returns immediately but launchd may still be reaping the
        # service — bootstrap'ing too fast yields "Bootstrap failed: 5: I/O
        # error". Give it a beat to clean up.
        sleep 2
    fi

    # Bootstrap with one retry on transient I/O errors. The race above is
    # the most common cause; a second bootstrap after a short sleep almost
    # always succeeds.
    if ! launchctl bootstrap "gui/$(id -u)" "${target_path}" 2>/dev/null; then
        echo "  first bootstrap failed (likely bootout race); retrying after 3s..."
        sleep 3
        launchctl bootstrap "gui/$(id -u)" "${target_path}"
    fi
    echo "  bootstrapped"

    # Some daemons (notably discord-bot, which spins up 9 bot clients) take
    # several seconds to fully come online. Give them time before checking.
    sleep 3
    if launchctl print "gui/$(id -u)/${label}" >/dev/null 2>&1; then
        echo "  status: loaded"
    else
        echo "  status: NOT LOADED" >&2
        return 1
    fi
}

# NB_INSTALL_SKIP: space-separated labels to leave alone. auto_reload.sh
# passes its own label, because re-bootstrapping the job that is running this
# script kills it mid-install: the one reload before 2026-09-25 stopped at
# "unloading first..." and never installed the agents after it in this list.
skip=" ${NB_INSTALL_SKIP:-} "

failed=0
for label in "${AGENTS[@]}"; do
    if [[ "${skip}" == *" ${label} "* ]]; then
        echo "Skipping ${label} (NB_INSTALL_SKIP)"
        echo ""
        continue
    fi
    if ! install_agent "${label}"; then
        failed=$((failed + 1))
    fi
    echo ""
done

if (( failed > 0 )); then
    echo "Installed with ${failed} failure(s). Check logs:" >&2
    echo "  ls ${LOG_DIR}/" >&2
    exit 1
fi

echo "Done."
echo ""
echo "Tail logs:"
echo "  tail -f ${LOG_DIR}/discord-bot.stderr.log"
echo "  tail -f ${LOG_DIR}/publish-prep.stderr.log"
echo "  tail -f ${LOG_DIR}/compile-nightly.stderr.log"
echo ""
echo "Manually fire a scheduled job (out-of-schedule test):"
echo "  launchctl kickstart gui/\$(id -u)/com.andyherman.neural-bridge.publish-prep"
echo "  launchctl kickstart gui/\$(id -u)/com.andyherman.neural-bridge.compile-nightly"
echo ""
echo "Uninstall with:"
echo "  ./scripts/launchd/uninstall.sh"
