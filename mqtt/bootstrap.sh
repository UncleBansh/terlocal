#!/bin/sh
set -eu

umask 077
reader=/mqtt-auth/reader.password
passwords=/mqtt-auth/passwords
acl=/mqtt-auth/terneo.acl
new_reader=no
if [ ! -s "$reader" ]; then
    od -An -v -N24 -tx1 /dev/urandom | tr -d ' \n' > "$reader.tmp"
    mv "$reader.tmp" "$reader"
    new_reader=yes
fi
if [ ! -s "$passwords" ]; then
    mosquitto_passwd -b -c "$passwords" terneo-reader "$(cat "$reader")"
elif [ "$new_reader" = yes ] || ! grep -q '^terneo-reader:' "$passwords"; then
    mosquitto_passwd -b "$passwords" terneo-reader "$(cat "$reader")"
fi
chmod 0444 "$reader"
cp /mosquitto/config/terneo.acl "$acl"
chown mosquitto:mosquitto "$passwords" "$acl" /mosquitto/data
chmod 0640 "$passwords"
chmod 0600 "$acl"

enrollment=/mqtt-enrollment
chown 10001 "$enrollment"
chmod 0700 "$enrollment"

enroll_devices() {
    broker_pid=$1
    while sleep 1; do
        for request in "$enrollment"/tn*.request; do
            [ -f "$request" ] || continue
            user=${request##*/}
            user=${user%.request}
            [ "${#user}" -eq 18 ] || continue
            case "${user#tn}" in *[!0-9a-f]*) continue ;; esac
            password=$(cat "$request")
            [ "${#password}" -eq 24 ] || continue
            case "$password" in *[!0-9a-f]*) continue ;; esac
            if mosquitto_passwd -b "$passwords" "$user" "$password" \
                && chown mosquitto:mosquitto "$passwords" && chmod 0640 "$passwords" \
                && kill -HUP "$broker_pid"; then
                for attempt in 1 2 3; do
                    if mosquitto_sub -h 127.0.0.1 -u "$user" -P "$password" \
                        -t "terneo/$user/set/+" -E -W 2 >/dev/null 2>&1; then
                        mv "$request" "$enrollment/$user.ready"
                        break
                    fi
                    sleep 1
                done
            fi
        done
    done
}

enroll_devices "$$" &
exec mosquitto -c /mosquitto/config/mosquitto.conf
