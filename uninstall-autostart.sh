#!/bin/bash
OLD="$HOME/Library/LaunchAgents/app.beam.cast.plist"
[ -f "$OLD" ] && { launchctl unload "$OLD" 2>/dev/null; rm -f "$OLD"; }
osascript -e 'tell application "System Events" to if exists login item "Beam-at-login.command" then delete login item "Beam-at-login.command"' >/dev/null 2>&1
echo "✓ Beam will no longer start at login."
