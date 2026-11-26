#!/bin/sh
set -eu

umask 027
export TERNEO_DB_PATH="${TERNEO_DB_PATH:-/data/terneo.sqlite3}"
chown terlocal:terlocal /data
chmod 0750 /data
for file in "$TERNEO_DB_PATH" "$TERNEO_DB_PATH-wal" "$TERNEO_DB_PATH-shm" "$TERNEO_DB_PATH-journal"; do
    [ -f "$file" ] || continue
    chown terlocal:terlocal "$file"
    chmod 0640 "$file"
done
exec setpriv --reuid=terlocal --regid=terlocal --init-groups "$@"
