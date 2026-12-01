#!/usr/bin/env bash
# Nightly backup: compressed database copy, optionally pushed to a separate
# PRIVATE git repository (never the code repository).
# Cron example (03:30 every night):
#   30 3 * * * cd /home/ubuntu/flat-hunting-agent && ./scripts/backup.sh >> data/backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec -T flathunt flathunt backup --dir data/backups
if [ -n "${BACKUP_GIT_DIR:-}" ] && [ -d "$BACKUP_GIT_DIR/.git" ]; then
  latest=$(ls -t data/backups/flathunt-*.db.gz | head -1)
  cp "$latest" "$BACKUP_GIT_DIR/flathunt-latest.db.gz"
  cd "$BACKUP_GIT_DIR"
  git add flathunt-latest.db.gz
  git commit -q -m "backup $(date +%F)" || true
  git push -q
fi
