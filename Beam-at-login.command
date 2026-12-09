#!/bin/bash
# Started automatically at login (see install-autostart.sh). Same as Beam.command,
# but doesn't open the browser.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
printf '\033]0;Beam (keep this window open)\007'
exec ./.venv/bin/python -m beam
