#!/bin/bash
# Starts the virtual phone and sets its location. Usage: ./run.sh [--headless]
# Without --headless a window opens, which you need for the first Google sign-in.
set -euo pipefail

SDK="${ANDROID_HOME:-$HOME/Android/Sdk}"
AVD_NAME="${AVD_NAME:-quake}"
SERIAL="${QUAKE_ADB_SERIAL:-emulator-5554}"
LATITUDE="${QUAKE_LATITUDE:-34.1377}"    # Caltech
LONGITUDE="${QUAKE_LONGITUDE:--118.1253}"
ADB="$SDK/platform-tools/adb"

ARGS=(-avd "$AVD_NAME" -no-snapshot-save -no-boot-anim)
if [ "${1:-}" = "--headless" ]; then
  ARGS+=(-no-window -no-audio -gpu swiftshader_indirect)
fi

"$SDK/emulator/emulator" "${ARGS[@]}" &
EMULATOR_PID=$!
trap 'kill "$EMULATOR_PID" 2> /dev/null || true' TERM INT

# Wait for Android to finish booting, giving up if the emulator exits first
until [ "$("$ADB" -s "$SERIAL" shell getprop sys.boot_completed 2> /dev/null | tr -d '\r')" = "1" ]; do
  kill -0 "$EMULATOR_PID" 2> /dev/null || { echo "The emulator exited before booting" >&2; exit 1; }
  sleep 3
done

"$ADB" -s "$SERIAL" emu geo fix "$LONGITUDE" "$LATITUDE"
echo "Phone is up at ($LATITUDE, $LONGITUDE). Leave this running."
wait "$EMULATOR_PID"
