#!/usr/bin/env bash
# Register the daily Docker cleanup (04:30 KST) with launchd on this Mac: untagged images no container uses, build cache unused for
# 7 days and build cache above 8 GB (deploy.sh does the same after each release), so the Docker Desktop VM disk
# stays clear between releases too (realestate-daily and other stacks build on the same VM).
# Volumes and tagged images are never touched.
#
#   scripts/install-docker-prune-schedule.sh               # install or restart, from NEWS_INSIGHT-live
#   scripts/install-docker-prune-schedule.sh --uninstall   # stop it and remove the job
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL=com.newsinsight.docker-prune
TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == --uninstall ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$TARGET"
  echo "removed: $TARGET"
  exit 0
fi

mkdir -p "$ROOT/ops/logs" "$(dirname "$TARGET")"
sed -e "s#__REPO__#$ROOT#g" "$ROOT/ops/launchd/$LABEL.plist.template" > "$TARGET"
plutil -lint "$TARGET" >/dev/null
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$TARGET"
echo "installed: $TARGET (daily 04:30, logs in ops/logs/docker-prune.log)"
