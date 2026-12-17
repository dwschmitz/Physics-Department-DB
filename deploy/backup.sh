#!/bin/sh
# Make a consistent copy of the database (safe while the app is running) and keep the last 30 days of copies.
# Run it daily as the physgraddb user, e.g. from cron:  15 2 * * *  physgraddb  /srv/physgraddb/app/deploy/backup.sh
# IT's regular backups should also include /srv/physgraddb/data and /srv/physgraddb/physgraddb.env.
set -eu
DATA=${PHYSDB_DATA:-/srv/physgraddb/data}
DB=${PHYSDB_PATH:-$DATA/physgraddb.db}
PY=${PHYSDB_PYTHON:-/srv/physgraddb/venv/bin/python}
OUT=$DATA/backups
umask 077
mkdir -p "$OUT"
"$PY" - "$DB" "$OUT/physgraddb-$(date +%Y%m%d-%H%M%S).db" <<'PYEOF'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PYEOF
find "$OUT" -name 'physgraddb-*.db' -mtime +30 -delete
