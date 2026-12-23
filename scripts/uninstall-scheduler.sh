#!/bin/bash
for LABEL in com.macbackup.auto com.macbackup.check; do
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
done
echo "Scheduler removed"
