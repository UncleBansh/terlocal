#!/bin/sh
set -eu

umask 027
export TERNEO_DB_PATH="${TERNEO_DB_PATH:-/data/terneo.sqlite3}"

# Map the built-in broker name to its published endpoint on the Docker host.
if [ "${TERNEO_MQTT_HOST:-}" = mqtt ]; then
    case "${TERNEO_BIND_ADDRESS:-0.0.0.0}" in
        0.0.0.0) TERNEO_MQTT_HOST=127.0.0.1 ;;
        ::|\[::\]) TERNEO_MQTT_HOST=::1 ;;
        *) TERNEO_MQTT_HOST=$TERNEO_BIND_ADDRESS ;;
    esac
    export TERNEO_MQTT_HOST
    export TERNEO_MQTT_BROKER_PORT="${TERNEO_MQTT_PORT:-1883}"
fi

chown terlocal:terlocal /data
chmod 0750 /data
for file in "$TERNEO_DB_PATH" "$TERNEO_DB_PATH-wal" "$TERNEO_DB_PATH-shm" "$TERNEO_DB_PATH-journal"; do
    [ -f "$file" ] || continue
    chown terlocal:terlocal "$file"
    chmod 0640 "$file"
done
exec setpriv --reuid=terlocal --regid=terlocal --init-groups "$@"
