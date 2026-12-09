#!/bin/bash
# Double-click to start Beam in a Terminal window.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ ! -x .venv/bin/python ]; then echo "Run ./setup.sh first."; read -r; exit 1; fi
(sleep 2; open "http://localhost:8765") &
exec ./.venv/bin/python -m beam "$@"
