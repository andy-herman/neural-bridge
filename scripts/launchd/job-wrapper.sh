#!/bin/sh
# Named launchd wrapper. install.sh copies this file to
# ~/.local/libexec/launchd/nb-<job> for each plist here that starts one.
# System Settings > Login Items lists a job under the name of the file launchd
# starts, so the copy's name shows there instead of "sh". Going through /bin/sh
# rather than the venv python keeps a Homebrew python upgrade from getting the
# job SIGKILLed at its next run. See README.md.
echo "=== $(date '+%F %T %Z') start"
exec "$@"
