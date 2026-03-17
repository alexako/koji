#!/usr/bin/env bash
# Watch for the ESP32 face display to come online by polling the brain.
# When the face starts polling /api/state, the brain tracks it.
# This script polls a lightweight endpoint and plays the startup chime.

BRAIN_URL="${BRAIN_URL:-http://192.168.1.41:8585}"
SOUND_DIR="$(dirname "$0")/../sounds"
POWERCONF_DEVICE="plughw:PowerConf"
POLL_INTERVAL=2

echo "Waiting for face display to come online..."
echo "Brain: $BRAIN_URL"

while true; do
    resp=$(curl -s --connect-timeout 2 "$BRAIN_URL/api/face-status" 2>/dev/null)
    if echo "$resp" | grep -q '"connected":true'; then
        echo "Face display is online!"
        aplay -D "$POWERCONF_DEVICE" "$SOUND_DIR/startup.wav" 2>/dev/null
        break
    fi
    sleep "$POLL_INTERVAL"
done
