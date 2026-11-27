#!/usr/bin/env bash
# Safely disable ONLY the 4 engineering Hermes Gateways + team-dashboard.
# Preserves `fresh` (火箭呆呆), `dashboard-fresh`, `team-magpie`, `team-dispatch`, and `desktop-environment`!
set -euo pipefail

UID_NUM="$(id -u)"
BACKUP_DIR="$HOME/.hermes/disabled-launchagents"
mkdir -p "$BACKUP_DIR"

TARGETS=(
  "ai.hermes.gateway-supervisor.plist"
  "ai.hermes.gateway-dev.plist"
  "ai.hermes.gateway-audit.plist"
  "ai.hermes.gateway-release.plist"
  "ai.hermes.team-dashboard.plist"
)

for name in "${TARGETS[@]}"; do
  plist="$HOME/Library/LaunchAgents/$name"
  if [[ -f "$plist" ]]; then
    echo "Stopping $name..."
    launchctl bootout "gui/${UID_NUM}" "$plist" 2>/dev/null || true
    mv "$plist" "$BACKUP_DIR/$name"
    echo "  -> moved to $BACKUP_DIR/$name (reversible)"
  else
    echo "Already removed: $name"
  fi
done

echo ""
echo "Remaining Hermes LaunchAgents (火箭呆呆 fresh + magpie preserved):"
ls -1 "$HOME/Library/LaunchAgents"/ai.hermes*.plist 2>/dev/null || true
