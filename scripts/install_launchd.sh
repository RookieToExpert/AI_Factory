#!/usr/bin/env bash
set -euo pipefail

PLIST="$HOME/Library/LaunchAgents/local.devflow.plist"
DEVFLOW_DIR="$HOME/dev/devflow"
UID_NUM="$(id -u)"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.devflow</string>
  <key>ProgramArguments</key>
  <array>
    <string>${DEVFLOW_DIR}/.venv/bin/python</string>
    <string>-m</string>
    <string>devflow.main</string>
    <string>serve</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${DEVFLOW_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${HOME}/.local/bin:/usr/local/go/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>15</integer>
  <key>StandardOutPath</key>
  <string>${DEVFLOW_DIR}/logs/launchd.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${DEVFLOW_DIR}/logs/launchd.stderr.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
echo "Loaded local.devflow LaunchAgent: $PLIST"
