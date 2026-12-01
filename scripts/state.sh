#!/usr/bin/env bash
# Keep the agent's database between GitHub Actions runs.
# The database and geodata are packed, encrypted with STATE_KEY (AES-256) and
# force-pushed as a single commit to the `agent-state` branch, so the branch
# never grows and nothing readable is stored in the repository.
#   scripts/state.sh restore   before a run
#   scripts/state.sh save      after a run (refuses if restore did not succeed)
set -euo pipefail
BRANCH=agent-state
FILE=state.tar.gz.enc
DB=${FLATHUNT_DB:-data/flathunt.db}
MARK=data/.state_restored
: "${STATE_KEY:?Set the STATE_KEY repository secret (any long random phrase)}"
enc() { openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:STATE_KEY "$@"; }
mkdir -p "$(dirname "$DB")"

case "${1:-}" in
restore)
  rm -f "$MARK"
  if git fetch -q --depth=1 origin "$BRANCH" 2>/dev/null; then
    git show "FETCH_HEAD:$FILE" > /tmp/$FILE
    enc -d -in /tmp/$FILE | tar -xzf - -C .
    echo "state restored ($(du -h "$DB" | cut -f1))"
  else
    echo "no saved state yet: starting fresh"
  fi
  touch "$MARK"
  ;;
save)
  [ -f "$MARK" ] || { echo "restore did not succeed: not saving, to protect the saved state" >&2; exit 1; }
  python - "$DB" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[1] + ".snapshot")
src.backup(dst); dst.close(); src.close()
PY
  mv "$DB.snapshot" "$DB"; rm -f "$DB-wal" "$DB-shm"
  paths=("$DB"); [ -d config/geodata ] && paths+=(config/geodata)
  tar -czf - "${paths[@]}" | enc -out /tmp/$FILE
  blob=$(git hash-object -w /tmp/$FILE)
  tree=$(printf '100644 blob %s\t%s\n' "$blob" "$FILE" | git mktree)
  commit=$(git -c user.name=flathunt -c user.email=flathunt@users.noreply.github.com commit-tree "$tree" -m "Agent state")
  git push -q -f origin "$commit:refs/heads/$BRANCH"
  echo "state saved ($(du -h /tmp/$FILE | cut -f1))"
  ;;
*) echo "usage: $0 restore|save" >&2; exit 2 ;;
esac
