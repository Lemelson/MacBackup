#!/bin/bash
# Rebuild MacBackup and reinstall it to ~/Applications/MacBackup.app (engine bundled inside).
set -euo pipefail
cd "$(dirname "$0")"

APP="$HOME/Applications/MacBackup.app"
ENGINE="../engine/macbackup.py"
BUNDLE_ID="${BUNDLE_ID:-app.macbackup.MacBackup}"   # override if you fork

# Command Line Tools without Xcode lack the SwiftUI macro plugin that the macOS 27 SDK needs; build with the 26 SDK then.
if [ -z "${SDKROOT:-}" ] && [[ "$(xcode-select -p)" == *CommandLineTools* ]] && [ -d /Library/Developer/CommandLineTools/SDKs/MacOSX26.sdk ]; then
  export SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.sdk
fi
swift build -c release --arch arm64
BIN="$(swift build -c release --arch arm64 --show-bin-path)/MacBackup"

if [ -f AppIcon.png ] && { [ ! -f build/AppIcon.icns ] || [ AppIcon.png -nt build/AppIcon.icns ]; }; then
  mkdir -p build
  rm -rf build/AppIcon.iconset
  swift make_icon.swift AppIcon.png build/AppIcon.iconset
  iconutil -c icns build/AppIcon.iconset -o build/AppIcon.icns
fi

# Quit the windowed app gracefully (it asks first if a backup is running).
# Headless `--auto` / `--notify` runs are left alone: the running binary keeps working after the bundle is replaced.
if pgrep -f "MacBackup.app/Contents/MacOS/MacBackup$" >/dev/null; then
  osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
  sleep 1
fi

mkdir -p "$HOME/Applications"
STAGE="$(mktemp -d)/MacBackup.app"
mkdir -p "$STAGE/Contents/MacOS" "$STAGE/Contents/Resources/engine" "$STAGE/Contents/Resources/en.lproj" "$STAGE/Contents/Resources/ru.lproj"
cp "$BIN" "$STAGE/Contents/MacOS/MacBackup"
strip -S "$STAGE/Contents/MacOS/MacBackup"      # debug symbols hold the path of this folder, your user name included
cp build/AppIcon.icns "$STAGE/Contents/Resources/AppIcon.icns"
if [ -f "$ENGINE" ]; then
  cp "$ENGINE" ../engine/restore.sh ../engine/DISK-*.md "$STAGE/Contents/Resources/engine/"      # all of them go to the backup disk
else
  echo "warning: $ENGINE not found, the app will report a missing engine" >&2
fi
# Self-contained zstd: the engine copies it to the disk (tools/zstd) so a fresh Mac can restore.
[ -x build/zstd ] || ../scripts/build-portable-zstd.sh "$PWD/build/zstd"
cp build/zstd "$STAGE/Contents/Resources/engine/zstd"
for l in en ru; do printf '"CFBundleDisplayName" = "MacBackup";\n"CFBundleName" = "MacBackup";\n' > "$STAGE/Contents/Resources/$l.lproj/InfoPlist.strings"; done

cat > "$STAGE/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>__BUNDLE_ID__</string>
  <key>CFBundleName</key><string>MacBackup</string>
  <key>CFBundleDisplayName</key><string>MacBackup</string>
  <key>CFBundleExecutable</key><string>MacBackup</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.2.0</string>
  <key>CFBundleVersion</key><string>4</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleDevelopmentRegion</key><string>en</string>
  <key>CFBundleLocalizations</key><array><string>en</string><string>ru</string></array>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSHumanReadableCopyright</key><string>Backs up your Mac to an external disk</string>
</dict>
</plist>
PLIST

sed -i '' "s/__BUNDLE_ID__/$BUNDLE_ID/" "$STAGE/Contents/Info.plist"
codesign -s - --force --deep "$STAGE"
rm -rf "$APP"
mv "$STAGE" "$APP"
echo "Done: $APP"
