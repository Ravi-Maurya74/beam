#!/bin/bash
# One-time setup for Beam on macOS.
set -e
cd "$(dirname "$0")"

if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is needed first. Install it from https://brew.sh then run ./setup.sh again."
  exit 1
fi

echo "› Installing ffmpeg, yt-dlp and Python 3.12 (skipped if already installed)…"
brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
brew list yt-dlp >/dev/null 2>&1 || brew install yt-dlp
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12

PY="$(brew --prefix)/bin/python3.12"
echo "› Creating Beam's private Python environment…"
"$PY" -m venv .venv
./.venv/bin/pip install -q --upgrade pip
./.venv/bin/pip install -q -r requirements.txt
echo "› Installing torrent support (libtorrent)…"
if ! ./.venv/bin/pip install -q --only-binary=:all: libtorrent; then
  echo "  ! Couldn't install libtorrent for this Mac; everything except torrents will work."
fi
chmod +x Beam.command install-autostart.sh uninstall-autostart.sh

echo
echo "✓ Beam is set up."
echo "  Start it:            double-click Beam.command (or run ./Beam.command)"
echo "  Start at every login: ./install-autostart.sh"
echo "  Then load the Chrome extension (see README.md, step 3)."
