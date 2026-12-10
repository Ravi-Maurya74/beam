#!/bin/bash
# Stops any running copy of Beam and starts it again in its own Terminal window.
cd "$(dirname "$0")"
pkill -if "python.* -m beam" 2>/dev/null
sleep 2
open -a Terminal ./Beam-at-login.command
echo "Beam restarted. You can close this window."
