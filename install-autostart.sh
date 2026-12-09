#!/bin/bash
# Start Beam automatically at login.
# Beam is started through Terminal (as a Login Item) because macOS only lets
# Terminal, not a hidden background job, talk to devices on your local network.
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
chmod +x "Beam-at-login.command"

# remove the old background (LaunchAgent) version if it's installed
OLD="$HOME/Library/LaunchAgents/app.beam.cast.plist"
if [ -f "$OLD" ]; then
  launchctl unload "$OLD" 2>/dev/null || true
  rm -f "$OLD"
  echo "• Removed the old background autostart."
fi

# add the Login Item (macOS may ask to let Terminal control "System Events": click OK)
osascript <<OSA
tell application "System Events"
  if exists login item "Beam-at-login.command" then delete login item "Beam-at-login.command"
  make login item at end with properties {path:"$DIR/Beam-at-login.command", hidden:true}
end tell
OSA
echo "✓ Beam will start in a Terminal window each time you log in (you can minimise it)."
echo "  Starting it now…"
open -a Terminal "$DIR/Beam-at-login.command"
