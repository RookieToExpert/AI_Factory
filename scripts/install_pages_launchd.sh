#!/usr/bin/env bash
set -euo pipefail

PLIST="$HOME/Library/LaunchAgents/local.devflow.pages.plist"
DEVFLOW_DIR="${DEVFLOW_DIR:-$HOME/dev/devflow}"
UID_NUM="$(id -u)"

mkdir -p "$HOME/Library/LaunchAgents" "${DEVFLOW_DIR}/logs"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.devflow.pages</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>bash</string>
    <string>${DEVFLOW_DIR}/scripts/publish_pages.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${DEVFLOW_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>DEVFLOW_DIR</key>
    <string>${DEVFLOW_DIR}</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>300</integer>
  <key>StandardOutPath</key>
  <string>${DEVFLOW_DIR}/logs/pages.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${DEVFLOW_DIR}/logs/pages.stderr.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
echo "Loaded local.devflow.pages LaunchAgent: $PLIST"
