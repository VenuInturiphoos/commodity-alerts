#!/usr/bin/env bash
# Helper to pause/resume the local Mac LaunchAgent when moving execution to/from the Cloud VPS.
# Usage: bash deploy/toggle_mac_daemon.sh [stop|start|status]

set -euo pipefail

LABEL="com.commodityanalysis.trader"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
ACTION="${1:-status}"

case "${ACTION}" in
  stop)
    if [[ -f "${PLIST}" ]]; then
      launchctl unload "${PLIST}" 2>/dev/null || true
      echo "Stopped and unloaded ${LABEL}. Cloud VPS now owns trading cycles."
    else
      echo "No LaunchAgent plist installed at ${PLIST}."
    fi
    ;;
  start)
    if [[ ! -f "${PLIST}" ]]; then
      echo "Missing ${PLIST}. Copy com.commodityanalysis.trader.plist there first."
      exit 1
    fi
    launchctl load -w "${PLIST}"
    echo "Loaded and started ${LABEL} locally on Mac."
    ;;
  status)
    launchctl list | grep "${LABEL}" || echo "${LABEL} is NOT running locally on Mac."
    ;;
  *)
    echo "Usage: $0 [stop|start|status]"
    exit 1
    ;;
esac
