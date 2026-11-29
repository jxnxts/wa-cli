#!/usr/bin/env bash
# Builds two audio cables the voice agent can use in WhatsApp Desktop calls.
#
# WhatsApp Desktop leaves out of Call > Microphone and Call > Speaker every CoreAudio
# device whose transport type is `virt` (BlackHole, Teams Audio, ...) or `grup`
# (aggregate devices). These cables are BlackHole (GPL-3.0, Existential Audio) built
# from source with the transport type set to PCI and their own names:
#
#   WA-Listen 2ch  WhatsApp plays into it, the agent listens   (call Speaker)
#   WA-Speak 2ch   the agent speaks into it, WhatsApp records  (call Microphone)
#
# Building needs Xcode and no sudo. Installing copies the two .driver bundles to
# /Library/Audio/Plug-Ins/HAL and restarts coreaudiod, which needs sudo; the script
# prints those commands and runs them only with --install.
#
# Usage: scripts/build-wa-cables.sh [--install] [--out DIR]

set -euo pipefail

BLACKHOLE_REPO="https://github.com/ExistentialAudio/BlackHole.git"
BLACKHOLE_REF="6008d29"  # tested commit (2026-11-07)
HAL_DIR="/Library/Audio/Plug-Ins/HAL"
OUT="${HOME}/.local/share/wa-mac/cables"
INSTALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --install) INSTALL=1 ;;
    --out) OUT="$2"; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

command -v xcodebuild >/dev/null || { echo "xcodebuild not found: install Xcode" >&2; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
git clone --quiet "$BLACKHOLE_REPO" "$WORK/BlackHole"
git -C "$WORK/BlackHole" checkout --quiet "$BLACKHOLE_REF"
cd "$WORK/BlackHole"

# The only source change: report PCI instead of virtual as the transport type.
sed -i '' 's/kAudioDeviceTransportTypeVirtual/kAudioDeviceTransportTypePCI/g' BlackHole/BlackHole.c
grep -q kAudioDeviceTransportTypePCI BlackHole/BlackHole.c

mkdir -p "$OUT"
for name in WA-Listen WA-Speak; do
  slug="$name"
  bundle_id="local.wa-mac.$(echo "$slug" | tr -d -)2ch"
  rm -rf build
  xcodebuild -quiet \
    -project BlackHole.xcodeproj \
    -configuration Release \
    -target BlackHole CONFIGURATION_BUILD_DIR=build \
    PRODUCT_BUNDLE_IDENTIFIER="$bundle_id" \
    CODE_SIGN_IDENTITY="-" CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM="" \
    GCC_PREPROCESSOR_DEFINITIONS='$GCC_PREPROCESSOR_DEFINITIONS
      kNumber_Of_Channels=2
      kPlugIn_BundleID=\"'"$bundle_id"'\"
      kDriver_Name=\"'"$name"'\"
      kManufacturer_Name=\"wa-mac\"'
  # Each driver needs its own plug-in factory UUID.
  uuid="$(uuidgen)"
  sed -i '' "s/e395c745-4eea-4d94-bb92-46224221047c/${uuid}/g" build/BlackHole.driver/Contents/Info.plist
  rm -rf "$OUT/${slug}2ch.driver"
  mv build/BlackHole.driver "$OUT/${slug}2ch.driver"
  codesign --force --deep --sign - "$OUT/${slug}2ch.driver"
  echo "built $OUT/${slug}2ch.driver"
done

cmds=(
  "sudo cp -R \"$OUT/WA-Listen2ch.driver\" \"$OUT/WA-Speak2ch.driver\" \"$HAL_DIR/\""
  "sudo killall coreaudiod"
)
if [ "$INSTALL" = 1 ]; then
  for c in "${cmds[@]}"; do echo "+ $c"; eval "$c"; done
  echo "Installed. 'wa voice-call' picks WA-Listen 2ch / WA-Speak 2ch on its own; reopen WhatsApp."
else
  echo
  echo "To install (needs sudo), run:"
  for c in "${cmds[@]}"; do echo "  $c"; done
  echo "Then reopen WhatsApp. To remove: sudo rm -rf \"$HAL_DIR/WA-Listen2ch.driver\" \"$HAL_DIR/WA-Speak2ch.driver\" && sudo killall coreaudiod"
fi
