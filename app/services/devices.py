"""Coordinate thermostat operations, telemetry, and their persisted state."""

from __future__ import annotations

from collections import Counter
import ipaddress
import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from app.errors import APIError
from app.services.consumption import (
    BILLING_TIME_ZONE, CONSUMPTION_MAX_GAP, CONSUMPTION_PERIODS, MAX_RATED_POWER,
    SAMPLE_RETENTION, WATT_MILLISECONDS_PER_KWH, billing_period, daily_consumption,
    estimate_consumption, heating_state, valid_tariff,
)
from app.services.mqtt import (
    MQTT_STALE_AFTER, TOPIC_PREFIX, MQTTCommandError, MQTTEnrollment, MQTTTransport, mqtt_client_id,
)
from app.services.protocol import (
    TERNEO_EPOCH, TerneoClient, clock_diagnostics, diagnostic_readings, firmware_version,
    parameter_map, recent_at, sensor_diagnostics, state_from, stored_firmware,
    supports_clock_mqtt, supports_mqtt_control, utc_now, valid_host,
    valid_mqtt_endpoint, valid_name,
)
from app.storage import DEVICE_QUERY, connect, prepare_schema


ANNOUNCEMENT_TTL = 45
FIRMWARE_CHECK_INTERVAL = 300
CLOCK_CHECK_INTERVAL = 300
CLOCK_SYNC_TOLERANCE = 10
EVENT_CHECK_INTERVAL = 15
EVENT_PAGE_SIZE = 50
LEGACY_CONTROL_ERROR = "this firmware does not provide local heating control"
FIRMWARE_CLOCK_ERROR = "this firmware does not provide local clock access"
HTTP_REQUIRED = "this operation requires the thermostat HTTP interface"


class Hub:
    def __init__(self, db_path: str, client: TerneoClient | None = None, *, stale_after: int = 120,
                 mqtt_enabled: bool = False, mqtt: MQTTTransport | None = None, mqtt_only: bool = False,
                 enrollment: MQTTEnrollment | None = None, mqtt_device_host: str = "", mqtt_device_port: int = 1883):
        self.db_path = db_path
        self.client = client or TerneoClient()
        self.lock = threading.RLock()
        self.diagnostics_lock = threading.Lock()
        self.stale_after = stale_after
        self.mqtt = mqtt
        self.mqtt_only = mqtt_only
        self.enrollment = enrollment
        self.mqtt_defaults = {"host": mqtt_device_host, "port": mqtt_device_port}
        self.mqtt_enabled = mqtt is not None or mqtt_enabled
        self.event_stale_after = stale_after
        if mqtt_only:
            self.event_stale_after = MQTT_STALE_AFTER
        elif self.mqtt_enabled:
            self.event_stale_after = max(stale_after, MQTT_STALE_AFTER + EVENT_CHECK_INTERVAL * 2)
        self.discovery_available = False
        self.announcements = {}
        self.clock_checks = {}
        with self._db() as db:
            prepare_schema(db)
            self._backfill_daily_consumption(db)
            rows = db.execute(DEVICE_QUERY + " WHERE NOT EXISTS (SELECT 1 FROM device_event_state "
                              "WHERE device_id=devices.id)").fetchall()
            for row in rows:
                if self._mqtt_active(row):
                    state = json.loads(row["mqtt_values"])
                elif self._http_fresh(row["last_seen"], False) and row["telemetry"]:
                    state = state_from(json.loads(row["telemetry"]))
                else:
                    continue
                self._observe_device(db, row["id"], utc_now(), state.get("setpoint_c"))

    def _db(self):
        return connect(self.db_path)

    def _row(self, db, device_id: int):
        row = db.execute(DEVICE_QUERY + " WHERE devices.id=?", (device_id,)).fetchone()
        if row is None:
            raise APIError("device not found", 404)
        return row

    def _require_http(self):
        if self.mqtt_only:
            raise APIError(HTTP_REQUIRED, 409)

    def _mqtt_active(self, row) -> bool:
        return self.mqtt_enabled and supports_clock_mqtt(stored_firmware(row)) and recent_at(row["mqtt_seen"], MQTT_STALE_AFTER)

    def _http_fresh(self, last_seen: str | None, mqtt_active: bool) -> bool:
        timeout = self.stale_after
        if self.mqtt is not None and mqtt_active:
            timeout += FIRMWARE_CHECK_INTERVAL
        return not self.mqtt_only and recent_at(last_seen, timeout)

    def _public(self, row) -> dict:
        data = dict(row)
        data.pop("firmware_checked_at")
        firmware = data["firmware"] = stored_firmware(row)
        data["legacy_firmware"] = firmware if firmware == "2.2" else None
        clock_mqtt = supports_clock_mqtt(firmware)
        data["capabilities"] = {"local_control": firmware != "2.2" and not self.mqtt_only,
                                "clock": clock_mqtt and not self.mqtt_only}
        data["telemetry"] = json.loads(data["telemetry"]) if data["telemetry"] else None
        data["parameters"] = json.loads(data["parameters"]) if data["parameters"] else None
        data["state"] = state_from(data["telemetry"]) if data["telemetry"] and not self.mqtt_only else None
        mqtt_seen = data.pop("mqtt_seen")
        mqtt_values = data.pop("mqtt_values")
        command_topics = bool(data.pop("mqtt_command_topics"))
        mqtt_supported = self.mqtt_enabled and clock_mqtt
        mqtt_active = self._mqtt_active(row)
        mqtt_connected = self.mqtt is not None and self.mqtt.connected
        data["mqtt"] = {"enabled": mqtt_supported, "active": mqtt_active, "last_seen": mqtt_seen,
                        "client_id": mqtt_client_id(data["serial"]), "only": self.mqtt_only,
                        "control": bool(mqtt_active and command_topics and mqtt_connected
                                        and supports_mqtt_control(firmware))}
        fresh_http = self._http_fresh(data["last_seen"], mqtt_active) and not data["last_error"]
        if mqtt_active:
            readings = json.loads(mqtt_values)
            http_state = data["state"] or {}
            if fresh_http and self.mqtt is not None and not mqtt_connected and data["last_seen"] >= mqtt_seen:
                readings.update({key: value for key, value in http_state.items() if value is not None})
            data["state"] = {**http_state, **readings} if fresh_http else readings
        data["diagnostics"] = self._diagnostics(data)
        return data

    def _diagnostics(self, device: dict) -> dict:
        stamp = device["last_seen"]
        current = self._http_fresh(stamp, device["mqtt"]["active"])
        with self.diagnostics_lock:
            announced = self.announcements.get(device["serial"])
            clock_check = self.clock_checks.get(device["id"])
        recent = announced and time.monotonic() - announced["received"] <= ANNOUNCEMENT_TTL
        api_error = (device["telemetry"] or {}).get("local_api_error")
        if current and not device["last_error"]:
            link = "diagnostics_only" if api_error else "legacy" if device["legacy_firmware"] else "online"
        elif device["mqtt"]["active"]:
            link = "mqtt_only"
        elif recent and not self.mqtt_only:
            link = "api_unreachable"
        else:
            link = "offline" if stamp or device["last_error"] else "waiting"

        clock = {"status": "unchecked"}
        if link == "online":
            if clock_check and clock_check[0:2] == (device["serial"], device["host"]):
                clock = dict(clock_check[3])
            if (device["telemetry"] or {}).get("f.11") in ("1", 1):
                clock["status"] = "fault"
            sensors = sensor_diagnostics(device["telemetry"] or {}, device["state"] or {}, device["parameters"] or {})
        elif link == "mqtt_only":
            clock = {"status": "offline"}
            sensors = sensor_diagnostics({}, device["state"] or {}, device["parameters"] or {})
        elif link in ("legacy", "diagnostics_only"):
            clock = {"status": "unsupported" if link == "legacy" else "unavailable"}
            sensors = sensor_diagnostics({}, device["state"] or {}, {})
        else:
            clock = {"status": "offline"}
            sensors = {kind: {"status": "offline", "temperature_c": None} for kind in ("floor", "air")}
        if not device["capabilities"]["clock"]:
            clock = {"status": "unsupported"}
        return {"link": {"status": link, "announced_host": announced["host"] if recent else None},
                "clock": clock, "sensors": sensors}

    def _check_clock(self, row, force: bool):
        with self.diagnostics_lock:
            previous = self.clock_checks.get(row["id"])
        identity = (row["serial"], row["host"])
        if not force and previous and previous[0:2] == identity and time.monotonic() - previous[2] < CLOCK_CHECK_INTERVAL:
            return
        try:
            data = self._read_clock(row)
        except APIError:
            data = {"status": "unavailable"}
        self._save_clock_check(row, data)

    def _read_clock(self, row) -> dict:
        response = self._checked_request(row, {"cmd": 3})
        return clock_diagnostics(response.get("time"), datetime.now().astimezone())

    def _save_clock_check(self, row, data: dict):
        with self.diagnostics_lock:
            self.clock_checks[row["id"]] = (row["serial"], row["host"], time.monotonic(), data)

    def list_devices(self) -> list[dict]:
        with self._db() as db:
            return [self._public(row) for row in db.execute(DEVICE_QUERY + " ORDER BY devices.id")]

    def get_device(self, device_id: int) -> dict:
        with self._db() as db:
            return self._public(self._row(db, device_id))

    def _backfill_daily_consumption(self, db):
        if db.execute("SELECT 1 FROM app_settings WHERE key='daily_consumption_initialized'").fetchone():
            return
        totals = {}
        previous_id = None
        previous = None
        for row in db.execute("SELECT device_id, recorded_at, state FROM samples ORDER BY device_id, recorded_at, id"):
            device_id = row["device_id"]
            sample = (datetime.fromisoformat(row["recorded_at"]).timestamp(), heating_state(json.loads(row["state"])))
            if previous_id == device_id:
                for day, observed, heating in daily_consumption(previous, sample):
                    values = totals.setdefault((device_id, day), [0, 0])
                    values[0] += observed
                    values[1] += heating
            previous_id, previous = device_id, sample
        db.executemany("INSERT INTO daily_consumption(device_id, day, observed_ms, heating_ms) VALUES (?, ?, ?, ?)",
                       [(device_id, day, *amounts) for (device_id, day), amounts in totals.items()])
        db.execute("INSERT INTO app_settings(key, value) VALUES ('daily_consumption_initialized', 'true')")

    def _record_sample(self, db, device_id: int, stamp: str, state: dict):
        previous = db.execute("SELECT recorded_at, state FROM samples WHERE device_id=? "
                              "ORDER BY recorded_at DESC, id DESC LIMIT 1", (device_id,)).fetchone()
        current = datetime.fromisoformat(stamp)
        if previous:
            last = (datetime.fromisoformat(previous["recorded_at"]).timestamp(), heating_state(json.loads(previous["state"])))
            intervals = daily_consumption(last, (current.timestamp(), heating_state(state)))
            db.executemany("INSERT INTO daily_consumption(device_id, day, observed_ms, heating_ms) VALUES (?, ?, ?, ?) "
                           "ON CONFLICT(device_id, day) DO UPDATE SET observed_ms=observed_ms+excluded.observed_ms, "
                           "heating_ms=heating_ms+excluded.heating_ms",
                           [(device_id, day, observed, heating) for day, observed, heating in intervals])
        db.execute("INSERT INTO samples(device_id, recorded_at, state) VALUES (?, ?, ?)",
                   (device_id, stamp, json.dumps(state)))
        keep_since = (current - SAMPLE_RETENTION).isoformat(timespec="milliseconds")
        db.execute("DELETE FROM samples WHERE device_id=? AND recorded_at<? AND id<=("
                   "SELECT id FROM samples WHERE device_id=? ORDER BY id DESC LIMIT 1 OFFSET 10000)",
                   (device_id, keep_since, device_id))

    def _record_event(self, db, device_id: int, stamp: str, kind: str, **details):
        db.execute("INSERT INTO device_events(device_id, recorded_at, kind, details) VALUES (?, ?, ?, ?)",
                   (device_id, stamp, kind, json.dumps(details)))

    def _observe_device(self, db, device_id: int, stamp: str, setpoint: float | None):
        # HTTP and MQTT represent the same temperature with different precision.
        setpoint = round(setpoint, 1) if setpoint is not None else None
        previous = db.execute("SELECT connected, setpoint_c FROM device_event_state WHERE device_id=?",
                              (device_id,)).fetchone()
        if previous is None:
            db.execute("INSERT INTO device_event_state(device_id, connected, setpoint_c) VALUES (?, 1, ?)",
                       (device_id, setpoint))
            return
        if not previous["connected"]:
            self._record_event(db, device_id, stamp, "connection_restored")
        old_setpoint = previous["setpoint_c"]
        changed = setpoint is not None and setpoint != old_setpoint
        if changed and old_setpoint is not None:
            self._record_event(db, device_id, stamp, "setpoint_changed",
                               previous_c=old_setpoint, setpoint_c=setpoint)
        if changed or not previous["connected"]:
            db.execute("UPDATE device_event_state SET connected=1, setpoint_c=COALESCE(?, setpoint_c) "
                       "WHERE device_id=?", (setpoint, device_id))

    def check_event_connections(self):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT devices.id, devices.last_seen, mqtt_readings.received_at AS mqtt_seen "
                              "FROM device_event_state JOIN devices ON devices.id=device_event_state.device_id "
                              "LEFT JOIN mqtt_readings ON mqtt_readings.device_id=devices.id "
                              "WHERE device_event_state.connected=1").fetchall()
            for row in rows:
                sources = (None if self.mqtt_only else row["last_seen"], row["mqtt_seen"] if self.mqtt_enabled else None)
                last_seen = max((stamp for stamp in sources if stamp), default=None)
                if recent_at(last_seen, self.event_stale_after):
                    continue
                self._record_event(db, row["id"], utc_now(), "connection_lost", last_seen=last_seen)
                db.execute("UPDATE device_event_state SET connected=0 WHERE device_id=?", (row["id"],))

    def events(self, device_id: int, before: int | None = None) -> dict:
        with self._db() as db:
            self._row(db, device_id)
            rows = db.execute("SELECT id, recorded_at, kind, details FROM device_events WHERE device_id=? "
                              "AND id<COALESCE(?, 9223372036854775807) ORDER BY id DESC LIMIT ?",
                              (device_id, before, EVENT_PAGE_SIZE + 1)).fetchall()
        page = [{"id": row["id"], "recorded_at": row["recorded_at"], "kind": row["kind"],
                 **json.loads(row["details"])} for row in rows[:EVENT_PAGE_SIZE]]
        return {"events": page, "next_before": page[-1]["id"] if len(rows) > EVENT_PAGE_SIZE else None}

    def store_mqtt_readings(self, client_id: str, values: dict, *, command_topics: bool = True) -> bool:
        if not self.mqtt_enabled or not values:
            return False
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = next((row for row in db.execute("SELECT id, serial, last_seen, last_error, telemetry, parameters, firmware FROM devices")
                        if mqtt_client_id(row["serial"]) == client_id), None)
            if row is None or not supports_clock_mqtt(stored_firmware(row)):
                return False
            stamp = utc_now()
            db.execute("INSERT INTO mqtt_readings(device_id, received_at, readings, command_topics) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(device_id) DO UPDATE SET received_at=excluded.received_at, readings=excluded.readings, "
                       "command_topics=excluded.command_topics", (row["id"], stamp, json.dumps(values), command_topics))
            state = {}
            if row["telemetry"] and not row["last_error"] and self._http_fresh(row["last_seen"], True):
                state = state_from(json.loads(row["telemetry"]))
            self._record_sample(db, row["id"], stamp, {**state, **values, "source": "mqtt"})
            self._observe_device(db, row["id"], stamp, values.get("setpoint_c"))
        return True

    def set_discovery_available(self, available: bool):
        with self.diagnostics_lock:
            self.discovery_available = available

    def record_announcement(self, message: object, host: str):
        if not isinstance(message, dict):
            return
        serial, model = message.get("sn"), message.get("hw")
        if not isinstance(serial, str) or not 0 < len(serial) <= 128 or not isinstance(model, str) or not 0 < len(model) <= 24:
            return
        try:
            address = valid_host(host)
        except APIError:
            return
        with self.diagnostics_lock:
            self.announcements.pop(serial, None)
            self.announcements[serial] = {"host": address, "model": model, "received": time.monotonic()}
            if len(self.announcements) > 256:
                del self.announcements[next(iter(self.announcements))]

    def _recent_announcements(self) -> dict:
        now = time.monotonic()
        with self.diagnostics_lock:
            return {serial: info for serial, info in self.announcements.items()
                    if now - info["received"] <= ANNOUNCEMENT_TTL}

    def discover_devices(self) -> dict:
        announcements = self._recent_announcements()
        with self._db() as db:
            registered = {row["serial"]: row for row in db.execute("SELECT id, name, serial, host FROM devices")}
        claimed = {row["host"] for row in registered.values()}
        devices = []
        for serial, info in announcements.items():
            known = registered.get(serial)
            host = info["host"]
            devices.append({"serial": serial, "model": info["model"], "host": host,
                            "device_id": known["id"] if known is not None else None,
                            "name": known["name"] if known is not None else None,
                            "registered_host": known["host"] if known is not None else None,
                            "address_in_use": known is None and host in claimed})
        devices.sort(key=lambda item: (item["device_id"] is not None, ipaddress.IPv4Address(item["host"])))
        with self.diagnostics_lock:
            return {"available": self.discovery_available, "devices": devices}

    def follow_announced_hosts(self, announced: dict[str, str]) -> list[tuple[int, str, str]]:
        if self.mqtt_only:
            return []
        with self._db() as db:
            previous = {row["serial"]: row["host"] for row in db.execute("SELECT serial, host FROM devices")}

        verified = {}
        for serial, address in announced.items():
            if serial not in previous or previous[serial] == address:
                continue
            try:
                host = valid_host(address)
                reply = self._device_info(host) or self._read_parameters(host)
            except APIError:
                continue
            if reply["sn"] == serial:
                verified[serial] = host
        if not verified:
            return []

        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = {row["serial"]: row for row in db.execute("SELECT id, serial, host FROM devices")}
            owners = {row["host"]: serial for serial, row in rows.items()}
            moves = {serial: host for serial, host in verified.items()
                     if serial in rows and rows[serial]["host"] == previous[serial]}
            target_counts = Counter(moves.values())
            while moves:
                blocked = [serial for serial, host in moves.items()
                           if (host in owners and owners[host] not in moves) or
                           target_counts[host] > 1]
                if not blocked:
                    break
                for serial in blocked:
                    del moves[serial]

            changes = [(rows[serial]["id"], rows[serial]["host"], host) for serial, host in moves.items()]
            # Clear the unique address slots within this transaction so DHCP swaps also work.
            db.executemany("UPDATE devices SET host=? WHERE id=?",
                           [(f"moving:{device_id}", device_id) for device_id, _, _ in changes])
            db.executemany("UPDATE devices SET host=?, last_error=?, firmware_checked_at=NULL WHERE id=?",
                           [(host, "waiting for readings at the new address", device_id)
                            for device_id, _, host in changes])
        return changes

    def add_device(self, name: object, host: object, *, expected_serial: object = None) -> dict:
        host = valid_host(host)
        name = valid_name(name)
        if self.mqtt_only:
            if not isinstance(expected_serial, str) or not re.fullmatch(r"[0-9a-fA-F]{16,128}", expected_serial):
                raise APIError("a hexadecimal device serial is required in MQTT-only mode")
            serial = expected_serial
            firmware = None
            parameters = {"sn": serial}
        else:
            info = self._device_info(host)
            firmware = info.get("firmware")
            try:
                parameters = self._read_parameters(host, firmware, info)
            except APIError as exc:
                if exc.status != 502 or not info or not self.mqtt_setup_available or not supports_clock_mqtt(firmware):
                    raise
                parameters = {"sn": info["sn"]}
            serial = parameters["sn"]
            if expected_serial is not None and expected_serial != serial:
                raise APIError("discovered device moved; refresh the discovery list", 409)
        with self.lock, self._db() as db:
            try:
                cursor = db.execute(
                    "INSERT INTO devices(name, host, serial, parameters, firmware, firmware_checked_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (name, host, serial, json.dumps(parameters), firmware, utc_now()),
                )
            except sqlite3.IntegrityError as exc:
                raise APIError("device or address already registered", 409) from exc
            device_id = cursor.lastrowid
        try:
            return self.refresh(device_id)
        except APIError:
            return self.get_device(device_id)

    def apply_cloud_name(self, device_id: int, cloud_name: str):
        self._require_http()
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            info = self._device_info(row["host"]) if stored_firmware(row) == "2.2" else self._read_parameters(row["host"])
            self._verify_serial(row["serial"], info)
            self.client.set_cloud_name(row["host"], cloud_name)

    @property
    def mqtt_setup_available(self) -> bool:
        return self.enrollment is not None and self.mqtt is not None and not self.mqtt_only

    def mqtt_settings(self) -> dict:
        with self._db() as db:
            saved = db.execute("SELECT value FROM app_settings WHERE key='mqtt_device_endpoint'").fetchone()
        endpoint = json.loads(saved[0]) if saved else self.mqtt_defaults
        return {**endpoint, "automatic": self.mqtt_setup_available}

    def save_mqtt_settings(self, data: dict) -> dict:
        endpoint = valid_mqtt_endpoint(data.get("host"), data.get("port"))
        with self._db() as db:
            db.execute("INSERT INTO app_settings(key, value) VALUES ('mqtt_device_endpoint', ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(endpoint),))
        return {**endpoint, "automatic": self.mqtt_setup_available}

    def configure_mqtt(self, device_id: int) -> dict:
        self._require_http()
        if not self.mqtt_setup_available:
            raise APIError("automatic MQTT setup requires a managed broker", 409)
        endpoint = self.mqtt_settings()
        if not endpoint["host"]:
            raise APIError("set the thermostat MQTT host and port in panel settings", 409)
        if not self.mqtt.connected:
            raise APIError("MQTT broker is disconnected", 503)
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            host = row["host"]
            info = self.client.test_request(host, "info")
            self._verify_serial(row["serial"], info)
            if not supports_clock_mqtt(firmware_version(info.get("mcufw")) or stored_firmware(row)):
                raise APIError("thermostat does not expose MQTT configuration", 409)
            _, form = self.client.read_mqtt_form(host)
            client_id = mqtt_client_id(row["serial"])
            try:
                password = self.enrollment.password_for(client_id)
            except (MQTTCommandError, OSError) as exc:
                raise APIError("could not prepare the thermostat MQTT account", 503) from exc
            configuration = {"host": endpoint["host"], "port": str(endpoint["port"]), "user": client_id,
                             "clientid": client_id, "pubprefix": f"{TOPIC_PREFIX}/", "subpath": f"{TOPIC_PREFIX}/"}
            body = {**configuration, "pass": password, "enable": "1", "keepalive": "120", "qos": "0"}
            if form.security_field:
                body["security"] = "1"
            try:
                self.client.write_mqtt_configuration(host, body)
            except APIError as exc:
                if exc.status != 502:
                    raise
                # Applying the form may restart the Wi-Fi stack before the reply is sent.
            for delay in (0.4, 0.8, 1.5):
                time.sleep(delay)
                try:
                    enabled, current = self.client.read_mqtt_form(host)
                    if not enabled or current.values != configuration or current.security_value not in (None, "1"):
                        continue
                    info = self.client.test_request(host, "info")
                except APIError:
                    continue
                self._verify_serial(row["serial"], info)
                return {"status": "configured"}
        raise APIError("thermostat did not confirm the saved MQTT configuration", 502)

    def get_pairing_pin(self, device_id: int) -> dict:
        self._require_http()
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            info = self.client.test_request(row["host"], "info")
            self._verify_serial(row["serial"], info)
            firmware = firmware_version(info.get("mcufw")) or stored_firmware(row)
            return {"pin": self.client.read_pairing_pin(row["host"], firmware)}

    def rename_device(self, device_id: int, name: object) -> dict:
        name = valid_name(name)
        with self._db() as db:
            db.execute("UPDATE devices SET name=? WHERE id=?", (name, device_id))
            return self._public(self._row(db, device_id))

    def delete_device(self, device_id: int) -> None:
        with self.lock, self._db() as db:
            self._row(db, device_id)
            db.execute("DELETE FROM devices WHERE id=?", (device_id,))
            with self.diagnostics_lock:
                self.clock_checks.pop(device_id, None)

    def _checked_request(self, row, payload: dict, *, allow_ack: bool = False) -> dict:
        response = self.client.request(row["host"], payload)
        if allow_ack and "sn" not in response and response.get("success") in (True, "true"):
            return response
        self._verify_serial(row["serial"], response)
        return response

    def _verify_serial(self, expected: str, response: dict):
        if not response.get("sn"):
            raise APIError("device response has no serial number", 502)
        if response.get("sn") != expected:
            raise APIError("device serial does not match registered address", 409)

    def _device_info(self, host: str) -> dict:
        try:
            info = self.client.test_request(host, "info")
        except APIError:
            return {}
        serial = info.get("sn")
        if not isinstance(serial, str) or not serial:
            return {}
        return {"sn": serial, "firmware": firmware_version(info.get("mcufw"))}

    def _read_parameters(self, host: str, firmware: str | None = None, info: dict | None = None) -> dict:
        if firmware == "2.2":
            if not info:
                raise APIError("device did not return firmware information", 502)
            return {"sn": info["sn"], "legacy_firmware": firmware}
        parameters = self.client.request(host, {"cmd": 1})
        if not isinstance(parameters.get("sn"), str) or not parameters["sn"] or not isinstance(parameters.get("par"), list):
            raise APIError("device did not return a serial number and parameters", 502)
        if info:
            self._verify_serial(info["sn"], parameters)
        return parameters

    def _read_diagnostic_telemetry(self, host: str) -> dict:
        try:
            status = self.client.test_request(host, "statusGet")
        except APIError:
            status = {}
        try:
            telemetry = self.client.test_request(host, "telemetryGet")
        except APIError:
            telemetry = {}
        readings = diagnostic_readings(telemetry.get("value"))
        level = str(status.get("level", ""))
        if re.fullmatch(r"-?\d{1,3}", level) and -127 <= int(level) <= 0:
            readings["wifi_dbm"] = int(level)
        return {"legacy_readings": readings}

    def _read_poll_data(self, row, firmware: str | None, info: dict) -> tuple[dict, dict]:
        host = row["host"]
        try:
            parameters = self._read_parameters(host, firmware, info)
            self._verify_serial(row["serial"], parameters)
            if firmware == "2.2":
                return parameters, self._read_diagnostic_telemetry(host)
            return parameters, self._checked_request(row, {"cmd": 4})
        except APIError as error:
            if error.status != 502 or firmware == "2.2":
                raise
            info = info or self._device_info(host)
            if not info:
                raise
            self._verify_serial(row["serial"], info)
            telemetry = self._read_diagnostic_telemetry(host)
            telemetry["local_api_error"] = str(error)
            return {"sn": row["serial"]}, telemetry

    def refresh(self, device_id: int, *, check_clock: bool = False, force_http: bool = False) -> dict:
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            if self.mqtt_only:
                return self._public(row)
            previous_firmware = firmware = stored_firmware(row)
            firmware_checked_at = row["firmware_checked_at"]
            mqtt_connected = self.mqtt is not None and self.mqtt.connected
            mqtt_active = mqtt_connected and self._mqtt_active(row) and not force_http
            firmware_due = not recent_at(firmware_checked_at, FIRMWARE_CHECK_INTERVAL)
            if mqtt_active and not (check_clock or firmware_due):
                return self._public(row)
            try:
                info = {}
                if firmware == "2.2" or check_clock or firmware_due:
                    info = self._device_info(row["host"])
                    if info:
                        self._verify_serial(row["serial"], info)
                        firmware = info["firmware"] or firmware
                    firmware_checked_at = utc_now()
                if mqtt_active and firmware != "2.2":
                    parameters = self._read_parameters(row["host"], firmware, info)
                    self._verify_serial(row["serial"], parameters)
                    values = parameter_map(parameters)
                    mode = {"0": "0", "1": "3"}.get(values.get(2, (None, None))[1])
                    telemetry = {"m.1": mode, "m.0": values.get(3, (None, None))[1]}
                else:
                    parameters, telemetry = self._read_poll_data(row, firmware, info)
                diagnostic_readings = "legacy_readings" in telemetry
                if not diagnostic_readings and supports_clock_mqtt(firmware):
                    self._check_clock(row, check_clock or previous_firmware != firmware)
                stamp = utc_now()
                state = state_from(telemetry)
                db.execute(
                    "UPDATE devices SET parameters=?, telemetry=?, last_seen=?, last_error=NULL, firmware=?, firmware_checked_at=? WHERE id=?",
                    (json.dumps(parameters), json.dumps(telemetry), stamp, firmware, firmware_checked_at, device_id)
                )
                last_mqtt = db.execute("SELECT received_at FROM mqtt_readings WHERE device_id=?", (device_id,)).fetchone()
                mqtt_preferred = bool(self.mqtt_enabled and supports_clock_mqtt(firmware) and last_mqtt
                                      and recent_at(last_mqtt[0], MQTT_STALE_AFTER)
                                      and (self.mqtt is None or mqtt_connected))
                self._observe_device(db, device_id, stamp, None if mqtt_preferred else state["setpoint_c"])
                if not mqtt_active:
                    if diagnostic_readings:
                        if state["floor_c"] is not None or state["air_c"] is not None or heating_state(state) is not None:
                            source = "legacy" if firmware == "2.2" else "diagnostics"
                            self._record_sample(db, device_id, stamp, {**state, "source": source})
                    elif not mqtt_preferred:
                        self._record_sample(db, device_id, stamp, {**state, "source": "http"})
            except APIError as exc:
                db.execute("UPDATE devices SET last_error=?, firmware=?, firmware_checked_at=? WHERE id=?",
                           (str(exc), firmware, firmware_checked_at, device_id))
                db.commit()
                if mqtt_active and exc.status != 409:
                    return self.get_device(device_id)
                raise
        return self.get_device(device_id)

    def _write_context(self, row) -> dict[int, tuple[int, str]]:
        if stored_firmware(row) == "2.2":
            raise APIError(LEGACY_CONTROL_ERROR, 409)
        parameters = self._read_parameters(row["host"])
        self._verify_serial(row["serial"], parameters)
        values = parameter_map(parameters)
        if values.get(114, (None, None))[1] == "1":
            raise APIError("local control is blocked; set bLc to oFF on the thermostat", 409)
        return values

    def sync_clock(self, device_id: int) -> dict:
        self._require_http()
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            firmware = stored_firmware(row)
            if firmware != "2.2" and not supports_clock_mqtt(firmware):
                raise APIError(FIRMWARE_CLOCK_ERROR, 409)
            self._write_context(row)
            before = self._read_clock(row)
            if "device_time" not in before:
                raise APIError("device does not return a clock reading", 409)
            self._save_clock_check(row, before)
            if abs(before["drift_seconds"]) <= CLOCK_SYNC_TOLERANCE:
                return self.get_device(device_id)
            now = datetime.now().astimezone().replace(tzinfo=None)
            seconds = int((now - TERNEO_EPOCH).total_seconds())
            if not 0 <= seconds <= 0xFFFFFFFF:
                raise APIError("server time is outside the device clock range", 500)
            write_result = "unknown"
            write_rejected = False
            try:
                response = self.client.request(row["host"], {"sn": row["serial"], "time": str(seconds)})
                if "sn" in response and response["sn"] != row["serial"]:
                    raise APIError("device serial does not match registered address", 409)
                acknowledgement = response.get("success")
                write_rejected = acknowledgement is False or acknowledgement == "false"
                write_result = repr(acknowledgement)[:80]
            except APIError as exc:
                if exc.status != 502:
                    raise
                # The device may have applied the time even if its reply was incomplete.
                write_result = str(exc)
            after = None
            for delay in (0.4, 0.7, 1.2):
                time.sleep(delay)
                try:
                    reading = self._read_clock(row)
                except APIError as exc:
                    if exc.status == 409:
                        raise
                    continue
                if "device_time" not in reading:
                    continue
                after = reading
                self._save_clock_check(row, after)
                if abs(after.get("drift_seconds", float("inf"))) <= CLOCK_SYNC_TOLERANCE:
                    try:
                        return self.refresh(device_id)
                    except APIError:
                        return self.get_device(device_id)
            after_time = after["device_time"] if after else "unavailable"
            print(f"Clock synchronization for device {device_id}: reply={write_result!r}; "
                  f"before={before['device_time']}; target={now.isoformat(timespec='seconds')}; after={after_time}",
                  flush=True)
            if write_rejected:
                raise APIError("device rejected the local clock write", 409)
            if after is None:
                raise APIError("device clock could not be read after synchronization", 502)
            if abs(after["drift_seconds"] - before["drift_seconds"]) <= CLOCK_SYNC_TOLERANCE:
                raise APIError("device kept its old clock after synchronization", 502)
            raise APIError("device did not confirm clock synchronization", 502)

    def set_settings(self, device_id: int, body: dict) -> dict:
        if not isinstance(body, dict) or not body or set(body) - {"power", "setpoint_c", "mode"}:
            raise APIError("expected power, setpoint_c and/or mode")
        power = body.get("power")
        mode = body.get("mode")
        target = body.get("setpoint_c")
        if "power" in body and not isinstance(power, bool):
            raise APIError("power must be boolean")
        if "mode" in body and mode not in ("manual", "schedule"):
            raise APIError("mode must be manual or schedule")
        if "setpoint_c" in body and (type(target) is not int or mode == "schedule"):
            raise APIError("setpoint_c must be an integer and cannot be combined with schedule mode")
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            firmware = stored_firmware(row)
            if self.mqtt_only or (self.mqtt and self.mqtt.connected and row["mqtt_command_topics"]
                                  and self._mqtt_active(row) and supports_mqtt_control(firmware)):
                return self._publish_mqtt_settings(row, power, mode, target)
            values = self._write_context(row)
            changes = []
            if "power" in body:
                changes.append([125, 7, "0" if power else "1"])
            if "setpoint_c" in body:
                air = values.get(3, (None, "0"))[1] in ("1", "2")
                low, high = self._temperature_bounds(values, air)
                if not low <= target <= high:
                    raise APIError(f"setpoint_c must be between {low} and {high}")
                changes.extend([[2, 2, "1"], [4 if air else 5, 1, str(target)]])
            elif mode is not None:
                changes.append([2, 2, "1" if mode == "manual" else "0"])
            self._checked_request(row, {"sn": row["serial"], "par": changes}, allow_ack=True)
            device = self.refresh(device_id, force_http=True)
            applied = parameter_map(device["parameters"])
            if any(applied.get(key, (None, None))[1] != value for key, _, value in changes):
                raise APIError("device did not confirm the requested settings", 502)
            return device

    def _publish_mqtt_settings(self, row, power: bool | None, mode: str | None, target: int | None) -> dict:
        if not supports_mqtt_control(stored_firmware(row)):
            raise APIError("this firmware does not provide MQTT control", 409)
        if not self._mqtt_active(row):
            raise APIError("waiting for current MQTT telemetry", 409)
        if not row["mqtt_command_topics"]:
            raise APIError("this device uses telemetry-only MQTT topics", 409)
        device = self._public(row)
        if not device["mqtt"]["control"]:
            raise APIError("MQTT broker is disconnected", 503)
        values = parameter_map(device["parameters"] or {})
        if self._http_fresh(row["last_seen"], True) and not row["last_error"]:
            if values.get(114, (None, None))[1] == "1" or (device["state"] or {}).get("local_lock"):
                raise APIError("local control is blocked; set bLc to oFF on the thermostat", 409)
        commands = {}
        if power is False:
            commands["powerOff"] = "1"
        if target is not None:
            air = values.get(3, (None, "0"))[1] in ("1", "2")
            low, high = self._temperature_bounds(values, air)
            if not low <= target <= high:
                raise APIError(f"setpoint_c must be between {low} and {high}")
            mode = "manual"
        if mode is not None:
            commands["mode"] = "1" if mode == "manual" else "0"
        if target is not None:
            commands["setTemp"] = str(target)
        if power is True:
            commands["powerOff"] = "0"
        try:
            self.mqtt.publish_settings(device["mqtt"]["client_id"], commands)
        except MQTTCommandError as error:
            raise APIError(str(error), 503) from error
        device["mqtt_command"] = "submitted"
        return device

    @staticmethod
    def _temperature_bounds(values: dict, air: bool) -> tuple[int, int]:
        low_key, high_key = (34, 33) if air else (27, 26)
        return int(values.get(low_key, (None, "5"))[1]), int(values.get(high_key, (None, "35" if air else "45"))[1])

    def get_schedule(self, device_id: int) -> dict:
        self._require_http()
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            if stored_firmware(row) == "2.2":
                raise APIError(LEGACY_CONTROL_ERROR, 409)
            return self._checked_request(row, {"cmd": 2})

    def set_schedule(self, device_id: int, day: int, body: dict) -> dict:
        self._require_http()
        if not 0 <= day <= 6:
            raise APIError("day must be 0 (Monday) through 6 (Sunday)")
        periods = body.get("periods") if isinstance(body, dict) else None
        if not isinstance(periods, list) or not 1 <= len(periods) <= 16:
            raise APIError("periods must contain 1 to 16 entries")
        with self.lock, self._db() as db:
            row = self._row(db, device_id)
            values = self._write_context(row)
            maximum = int(values.get(28, (None, "16"))[1])
            if len(periods) > maximum:
                raise APIError(f"device allows at most {maximum} periods")
            air = values.get(3, (None, "0"))[1] in ("1", "2")
            low, high = self._temperature_bounds(values, air)
            low, high = low * 10, high * 10
            previous = -1
            for period in periods:
                if (not isinstance(period, list) or len(period) != 2 or
                        type(period[0]) is not int or type(period[1]) is not int or
                        not previous < period[0] < 1440 or not low <= period[1] <= high):
                    raise APIError("periods must be ordered [minute, temperature_tenths] pairs within device limits")
                previous = period[0]
            self._checked_request(row, {"sn": row["serial"], "tt": {str(day): periods}}, allow_ack=True)
            updated = self._checked_request(row, {"cmd": 2})
            if not isinstance(updated.get("tt"), dict) or updated["tt"].get(str(day)) != periods:
                raise APIError("device did not confirm the requested schedule", 502)
            return updated

    def history(self, device_id: int, limit: int) -> list[dict]:
        with self._db() as db:
            self._row(db, device_id)
            return [{"recorded_at": row["recorded_at"], **json.loads(row["state"])}
                    for row in db.execute("SELECT recorded_at, state FROM samples WHERE device_id=? "
                                          "ORDER BY id DESC LIMIT ?", (device_id, limit))]

    def set_rated_power(self, device_id: int, value: object) -> dict:
        if value is not None and (type(value) is not int or not 1 <= value <= MAX_RATED_POWER):
            raise APIError(f"rated power must be an integer from 1 to {MAX_RATED_POWER}")
        with self._db() as db:
            cursor = db.execute("UPDATE devices SET rated_power_w=? WHERE id=?", (value, device_id))
            if cursor.rowcount == 0:
                raise APIError("device not found", 404)
        return {"rated_power_w": value}

    def consumption(self, device_id: int, period: str) -> dict:
        if period not in CONSUMPTION_PERIODS:
            raise APIError("consumption period must be day or week")
        duration, bucket_count = CONSUMPTION_PERIODS[period]
        end = datetime.now(timezone.utc).replace(microsecond=0)
        start = end - timedelta(seconds=duration)
        cutoff = (start - timedelta(seconds=CONSUMPTION_MAX_GAP)).isoformat(timespec="milliseconds")
        with self._db() as db:
            row = self._row(db, device_id)
            rated = row["rated_power_w"]
            report = {"rated_power_w": rated, "current_w": None, "average_w": None, "energy_kwh": None,
                      "observed_seconds": 0, "period_seconds": duration, "series": []}
            if rated is None:
                return report
            relay = None
            if self._mqtt_active(row):
                relay = heating_state(json.loads(row["mqtt_values"]))
            elif row["telemetry"] and not row["last_error"] and self._http_fresh(row["last_seen"], False):
                relay = heating_state(state_from(json.loads(row["telemetry"])))
            if relay is not None:
                report["current_w"] = rated if relay else 0
            samples = [(datetime.fromisoformat(sample["recorded_at"]).timestamp(), heating_state(json.loads(sample["state"])))
                       for sample in db.execute("SELECT recorded_at, state FROM samples WHERE device_id=? "
                                                "AND recorded_at>=? AND recorded_at<=? ORDER BY recorded_at, id",
                                                (device_id, cutoff, end.isoformat(timespec="milliseconds")))]
        report.update(estimate_consumption(samples, int(start.timestamp()), duration, bucket_count, rated))
        return report

    def save_consumption_tariff(self, value: object) -> dict:
        rate = valid_tariff(value)
        with self._db() as db:
            db.execute("INSERT INTO app_settings(key, value) VALUES ('consumption_tariff', ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(rate),))
        return {"rate_rub_per_kwh": rate}

    def monthly_consumption(self, month: str | None) -> dict:
        now = datetime.now(BILLING_TIME_ZONE)
        start, end = billing_period(month, now)
        period_start = datetime.combine(start, datetime.min.time(), BILLING_TIME_ZONE)
        period_end = min(datetime.combine(end, datetime.min.time(), BILLING_TIME_ZONE), now)
        period_seconds = max(0, int(period_end.timestamp() - period_start.timestamp()))
        with self._db() as db:
            tariff = db.execute("SELECT value FROM app_settings WHERE key='consumption_tariff'").fetchone()
            saved_rate = json.loads(tariff["value"]) if tariff else None
            rows = db.execute("SELECT devices.id, devices.name, rated_power_w, "
                              "COALESCE(SUM(observed_ms), 0) AS observed_ms, "
                              "COALESCE(SUM(heating_ms), 0) AS heating_ms FROM devices "
                              "LEFT JOIN daily_consumption ON daily_consumption.device_id=devices.id AND day>=? AND day<? "
                              "GROUP BY devices.id ORDER BY devices.id", (start.isoformat(), end.isoformat())).fetchall()
        rate = Decimal(saved_rate) if saved_rate is not None else None
        devices = []
        energy_sum = Decimal(0)
        cost_sum = Decimal(0)
        included = 0
        for row in rows:
            rated = row["rated_power_w"]
            energy = None
            cost = None
            if rated and row["observed_ms"]:
                energy = Decimal(rated * row["heating_ms"]) / WATT_MILLISECONDS_PER_KWH
                energy_sum += energy
                included += 1
                if rate is not None:
                    cost = (energy * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    cost_sum += cost
            devices.append({"id": row["id"], "name": row["name"], "rated_power_w": rated,
                            "observed_seconds": round(row["observed_ms"] / 1000),
                            "energy_kwh": float(round(energy, 4)) if energy is not None else None,
                            "cost_rub": float(cost) if cost is not None else None})
        return {"month": start.isoformat()[:7], "current_month": now.strftime("%Y-%m"),
                "rate_rub_per_kwh": saved_rate, "period_seconds": period_seconds,
                "energy_kwh": float(round(energy_sum, 4)) if included else None,
                "cost_rub": float(cost_sum) if included and rate is not None else None,
                "included_devices": included, "devices": devices}
