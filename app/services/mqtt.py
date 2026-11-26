"""Send Terneo commands and combine publications from the local MQTT broker."""

import hashlib
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
import time


TOPIC_PREFIX = "terneo"
MQTT_STALE_AFTER = 150
TEMPERATURE_FIELDS = {
    "floorTemp": "floor_c", "airTemp": "air_c", "protTemp": "internal_c", "setTemp": "setpoint_c",
}
BIT_FIELDS = {"load": "heating", "powerOff": "power_off"}
COMMAND_FIELDS = {"setTemp", "powerOff", "mode"}
logger = logging.getLogger(__name__)


class MQTTCommandError(Exception):
    pass


class MQTTEnrollment:
    def __init__(self, directory: Path):
        self.directory = directory
        self.lock = threading.Lock()

    def password_for(self, client_id: str) -> str:
        if not re.fullmatch(r"tn[0-9a-f]{16}", client_id):
            raise ValueError("invalid thermostat MQTT client ID")
        ready = self.directory / f"{client_id}.ready"
        request = self.directory / f"{client_id}.request"
        with self.lock:
            if not request.exists() and not ready.exists():
                # The broker consumes only complete request files.
                handle = tempfile.NamedTemporaryFile(mode="w", dir=self.directory, delete=False)
                temporary = Path(handle.name)
                try:
                    with handle:
                        handle.write(secrets.token_hex(12) + "\n")
                    os.replace(temporary, request)
                finally:
                    temporary.unlink(missing_ok=True)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                password = ready.read_text().strip()
            except FileNotFoundError:
                time.sleep(0.2)
                continue
            if re.fullmatch(r"[!-~]{1,128}", password):
                return password
            raise MQTTCommandError("invalid stored MQTT device credential")
        raise MQTTCommandError("broker did not confirm the new MQTT account")


class MQTTTransport:
    def __init__(self, host: str, port: int, user: str, password: str):
        from paho.mqtt import client as mqtt

        options = {"protocol": mqtt.MQTTv311}
        if hasattr(mqtt, "CallbackAPIVersion"):
            options["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
        self.client = mqtt.Client(**options)
        self.client.username_pw_set(user, password)
        self.client.reconnect_delay_set(min_delay=2, max_delay=30)
        self.host = host
        self.port = port
        self.success = mqtt.MQTT_ERR_SUCCESS

    @property
    def connected(self):
        return self.client.is_connected()

    def publish_settings(self, client_id: str, commands: dict[str, str]):
        if not self.connected:
            raise MQTTCommandError("MQTT broker is disconnected")
        for field, value in commands.items():
            if field not in COMMAND_FIELDS:
                raise ValueError("invalid MQTT command")
            # QoS 0 commands are never queued for later delivery after a disconnect.
            info = self.client.publish(f"{TOPIC_PREFIX}/{client_id}/set/{field}", value, qos=0, retain=False)
            if info.rc != self.success:
                raise MQTTCommandError("could not send all MQTT commands")
            try:
                info.wait_for_publish(timeout=2)
                if not info.is_published():
                    raise MQTTCommandError("could not send all MQTT commands")
            except (RuntimeError, ValueError) as exc:
                raise MQTTCommandError("could not send all MQTT commands") from exc

    def run(self, hub, stop: threading.Event):
        receive_mqtt(hub, stop, self)


def mqtt_client_id(serial: str) -> str:
    return "tn" + hashlib.sha256(serial.encode()).hexdigest()[:16]


def decode_reading(topic: str, payload: bytes):
    parts = topic.split("/")
    if len(payload) > 24 or parts[0] != TOPIC_PREFIX:
        return None
    if len(parts) == 4 and parts[2] == "get":
        _, client_id, _, field = parts
    elif len(parts) == 3:
        _, client_id, field = parts
    else:
        return None
    if len(client_id) != 18 or not client_id.startswith("tn") or any(c not in "0123456789abcdef" for c in client_id[2:]):
        return None
    if field in BIT_FIELDS and payload in (b"0", b"1"):
        return client_id, BIT_FIELDS[field], payload == b"1"
    if field in TEMPERATURE_FIELDS:
        try:
            value = float(payload.decode("ascii"))
        except (ValueError, UnicodeError):
            return None
        if math.isfinite(value) and -100 <= value <= 150:
            return client_id, TEMPERATURE_FIELDS[field], value
    return None


def receive_mqtt(hub, stop: threading.Event, transport: MQTTTransport):
    client = transport.client
    pending = {}
    lock = threading.Lock()

    def on_connect(client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            client.subscribe([(f"{TOPIC_PREFIX}/+/get/+", 0), (f"{TOPIC_PREFIX}/+/+", 0)])
            print("MQTT connected; subscribed to Terneo telemetry", flush=True)
        else:
            print(f"MQTT connection failed: {reason_code}", flush=True)

    def on_disconnect(client, userdata, flags_or_code, reason_code=None, properties=None):
        if not stop.is_set():
            code = flags_or_code if reason_code is None else reason_code
            logger.warning("MQTT disconnected from %s:%s (%s); waiting for reconnection",
                           transport.host, transport.port, code)

    def on_message(client, userdata, message):
        if message.retain:
            return
        reading = decode_reading(message.topic, message.payload)
        if reading is None:
            return
        client_id, field, value = reading
        with lock:
            if len(pending) < 256 or client_id in pending:
                start, fields, structured = pending.get(client_id, (time.monotonic(), {}, False))
                fields[field] = value
                pending[client_id] = (start, fields, structured or message.topic.count("/") == 3)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(transport.host, transport.port)
    client.loop_start()
    try:
        while not stop.wait(0.5):
            now = time.monotonic()
            with lock:
                ready = {key: (values, structured) for key, (start, values, structured) in pending.items()
                         if now - start >= 1}
                for key in ready:
                    del pending[key]
            for client_id, (values, structured) in ready.items():
                try:
                    hub.store_mqtt_readings(client_id, values, command_topics=structured)
                except sqlite3.Error as exc:
                    print(f"Could not save MQTT telemetry: {exc}", flush=True)
    finally:
        client.disconnect()
        client.loop_stop()
