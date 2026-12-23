#!/bin/bash
# Install the MacBackup scheduler: runs `MacBackup --auto` hourly and whenever a disk is mounted,
# plus a separate hourly watchdog that notifies when backups have not succeeded for too long.
# The engine decides itself whether a backup is due, so most runs exit in a fraction of a second.
set -euo pipefail
APP="${1:-}"
for c in "$APP" "$HOME/Applications/MacBackup.app" "/Applications/MacBackup.app"; do
  if [ -n "$c" ] && [ -x "$c/Contents/MacOS/MacBackup" ]; then APP="$c"; break; fi
done
[ -x "$APP/Contents/MacOS/MacBackup" ] || { echo "MacBackup.app not found"; exit 1; }
LABEL=com.macbackup.auto
# ProcessType Standard on purpose. The engine makes itself quiet or fast depending on how busy the Mac is ("pace" in AGENTS.md);
# out of "Background", "Nice" or "LowPriorityIO" set here it could never climb back, so it would always be slow.
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGDIR="$HOME/Library/Application Support/MacBackup/logs"
mkdir -p "$LOGDIR" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/MacBackup</string><string>--auto</string></array>
  <key>StartInterval</key><integer>3600</integer>
  <key>StartOnMount</key><true/>
  <key>RunAtLoad</key><false/>
  <key>ProcessType</key><string>Standard</string>
  <key>StandardOutPath</key><string>$LOGDIR/launchd.out</string>
  <key>StandardErrorPath</key><string>$LOGDIR/launchd.err</string>
</dict>
</plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

# Watchdog: its own job, so it still speaks up when the backup job hangs or the app is gone.
WLABEL=com.macbackup.check
WPLIST="$HOME/Library/LaunchAgents/$WLABEL.plist"
cat > "$WPLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$WLABEL</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>-c</string>
    <string>E="\$1/Contents/Resources/engine/macbackup.py"; if [ -f "\$E" ]; then exec /usr/bin/python3 "\$E" check; else exec osascript -e 'display notification "MacBackup.app is missing: backups are not being made / Программа MacBackup пропала, копии не делаются" with title "MacBackup"'; fi</string>
    <string>macbackup-check</string><string>$APP</string>
  </array>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$LOGDIR/check.out</string>
  <key>StandardErrorPath</key><string>$LOGDIR/check.err</string>
</dict>
</plist>
PL
launchctl bootout "gui/$(id -u)/$WLABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$WPLIST"
echo "Scheduler installed: $PLIST -> $APP"
