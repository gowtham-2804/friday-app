#!/usr/bin/env bash
# Back up FRIDAY's SQLite database using SQLite's online-backup API, which is
# safe to run while FRIDAY is trading (it also captures the -wal contents).
#
# Usage: deploy/backup.sh [DB_PATH] [BACKUP_DIR]
#   DB_PATH     default: $DB_PATH from the environment, else ./friday.db
#   BACKUP_DIR  default: ./backups
# Backups older than 14 days in BACKUP_DIR are pruned.
set -euo pipefail

DB="${1:-${DB_PATH:-friday.db}}"
DEST="${2:-backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"

if [[ ! -f "$DB" ]]; then
    echo "backup: database not found: $DB" >&2
    exit 1
fi

mkdir -p "$DEST"
OUT="$DEST/friday-$STAMP.db"

# Prefer a small inline Python backup (sqlite3 module ships with Python);
# fall back to the sqlite3 CLI if Python is unavailable.
if command -v python3 >/dev/null 2>&1; then
    python3 - "$DB" "$OUT" <<'PYEOF'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PYEOF
elif command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$DB" ".backup '$OUT'"
else
    echo "backup: need python3 or sqlite3 to back up safely" >&2
    exit 1
fi

# Keep the last two weeks of backups.
find "$DEST" -maxdepth 1 -name 'friday-*.db' -type f -mtime +14 -delete

echo "backup: wrote $OUT ($(stat -c%s "$OUT" 2>/dev/null || stat -f%z "$OUT") bytes)"
