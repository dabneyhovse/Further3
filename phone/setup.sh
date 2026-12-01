#!/bin/bash
# Creates a virtual Android phone ("quake") that can receive Google's earthquake alerts.
# Safe to re-run. Needs sudo for the apt step, ~10 GB of disk and ~4 GB of free RAM when running.
set -euo pipefail

SDK="${ANDROID_HOME:-$HOME/Android/Sdk}"
AVD_NAME="${AVD_NAME:-quake}"
IMAGE="system-images;android-36;google_apis_playstore;x86_64"
CMDLINE_TOOLS_URL="https://dl.google.com/android/repository/commandlinetools-linux-16111833_latest.zip"
CMDLINE_TOOLS_SHA1="e025545c62a8e64c7559119566a569fb1dec5f60"  # From Google's repository2-3.xml

echo "== Checking hardware virtualisation (KVM)"
if [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then
  echo "No read/write access to /dev/kvm. Check that the CPU supports virtualisation (enabled in the BIOS)," >&2
  echo "then run: sudo apt install qemu-kvm && sudo usermod -aG kvm \"$USER\"   (and log in again)" >&2
  exit 1
fi

echo "== Installing system packages (sudo)"
JAVA_PACKAGE=""
for candidate in openjdk-21-jre-headless openjdk-17-jre-headless; do
  if apt-cache show "$candidate" > /dev/null 2>&1; then JAVA_PACKAGE="$candidate"; break; fi
done
[ -n "$JAVA_PACKAGE" ] || { echo "No Java 17+ package found in apt" >&2; exit 1; }
sudo apt-get install -y "$JAVA_PACKAGE" curl unzip libpulse0 libgl1 libnss3

echo "== Android command-line tools"
if [ ! -x "$SDK/cmdline-tools/latest/bin/sdkmanager" ]; then
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  curl -fL "$CMDLINE_TOOLS_URL" -o "$TMP/tools.zip"
  echo "$CMDLINE_TOOLS_SHA1  $TMP/tools.zip" | sha1sum -c -
  unzip -q "$TMP/tools.zip" -d "$TMP"
  mkdir -p "$SDK/cmdline-tools"
  mv "$TMP/cmdline-tools" "$SDK/cmdline-tools/latest"
fi
SDKMANAGER="$SDK/cmdline-tools/latest/bin/sdkmanager"
AVDMANAGER="$SDK/cmdline-tools/latest/bin/avdmanager"

echo "== Android SDK licences (you will be asked to read and accept them)"
"$SDKMANAGER" --sdk_root="$SDK" --licenses

echo "== Emulator, platform tools and the Google Play system image (about 2 GB)"
"$SDKMANAGER" --sdk_root="$SDK" "platform-tools" "emulator" "$IMAGE"

echo "== Creating the virtual phone '$AVD_NAME'"
echo no | "$AVDMANAGER" create avd -n "$AVD_NAME" -k "$IMAGE" -d pixel_6 --force
CONFIG="$HOME/.android/avd/$AVD_NAME.avd/config.ini"
# avdmanager leaves the Play Store switched off and gives the phone too little memory for Play Services
sed -i 's/^PlayStore.enabled=.*/PlayStore.enabled=yes/; s/^hw.ramSize=.*/hw.ramSize=4096/' "$CONFIG"

echo
echo "Done. Next: ./run.sh, sign in to a Google account on the phone, and turn on Earthquake Alerts (see README.md)."
