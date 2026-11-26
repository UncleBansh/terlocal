"""Terneo HTTP client, firmware compatibility, and telemetry parsing."""

import ipaddress
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException

from app.errors import APIError


TERNEO_EPOCH = datetime(2000, 1, 1)
CLOCK_TOLERANCE = 120


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def recent_at(stamp: str | None, seconds: int) -> bool:
    return bool(stamp and (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() <= seconds)


def valid_host(host: object) -> str:
    if not isinstance(host, str):
        raise APIError("host must be a local IPv4 address")
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError as exc:
        raise APIError("host must be a local IPv4 address") from exc
    if not (address.is_private or address.is_loopback) or address.is_multicast or address.is_unspecified:
        raise APIError("host must be a local IPv4 address")
    return str(address)


def valid_name(name: object) -> str:
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 80):
        raise APIError("name must contain 1 to 80 characters")
    return name.strip()


def valid_cloud_name(name: object) -> str:
    if not isinstance(name, str):
        raise APIError("cloud name must be a host without a scheme or port")
    host = name.strip()
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    if len(host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*\.?", host):
        raise APIError("cloud name must be a host without a scheme or port")
    return host


def valid_mqtt_endpoint(host: object, port: object) -> dict:
    try:
        host = valid_cloud_name(host)
    except APIError as exc:
        raise APIError("MQTT host must be a hostname or IPv4 address without a port") from exc
    if type(port) is not int or not 1 <= port <= 65535:
        raise APIError("MQTT port must be an integer from 1 to 65535")
    return {"host": host, "port": port}


class MQTTForm(HTMLParser):
    fields = {"host", "port", "user", "clientid", "pubprefix", "subpath"}

    def __init__(self):
        super().__init__()
        self.values = {}
        self.in_form = False
        self.security_field = False
        self.security_value = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.in_form = attrs.get("id") == "mqtt-config"
        elif self.in_form and tag == "input" and attrs.get("name") in self.fields:
            self.values[attrs["name"]] = attrs.get("value") or ""
        elif self.in_form and tag == "select" and attrs.get("name") == "security":
            self.security_field = True
            self.security_value = attrs.get("value")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


class TerneoClient:
    def __init__(self, timeout: float = 3.0, port: int = 80):
        self.timeout = timeout
        self.port = port

    def _post(self, host: str, path: str, payload: dict, *, content_type: str = "application/json") -> bytes:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self._exchange(host, "POST", path, body, content_type=content_type)

    def _exchange(self, host: str, method: str, path: str, body: bytes | None = None, *,
                  content_type: str | None = None, limit: int = 65536) -> bytes:
        host = valid_host(host)
        headers = {"Connection": "close"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        connection = HTTPConnection(host, self.port, timeout=self.timeout)
        try:
            connection.request(method, path, body, headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise APIError(f"device returned HTTP {response.status}", 502)
                raw = response.read(limit + 1)
        except (OSError, HTTPException) as exc:
            raise APIError(f"device connection failed: {exc}", 502) from exc
        finally:
            connection.close()
        if len(raw) > limit:
            raise APIError("device response is too large", 502)
        return raw

    def request(self, host: str, payload: dict) -> dict:
        raw = self._post(host, "/api.cgi", payload)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise APIError("device returned invalid JSON", 502) from exc
        if not isinstance(result, dict):
            raise APIError("device returned invalid data", 502)
        if result.get("success") == "block":
            raise APIError("local control is blocked; set bLc to oFF on the thermostat", 409)
        return result

    def set_cloud_name(self, host: str, cloud_name: str):
        raw = self._post(host, "/test.cgi", {"cmd": "cloudName", "cloudNameValue": cloud_name, "submit": "Submit"},
                         content_type="application/json; charset=utf-8")
        if not raw.strip():
            return
        try:
            answer = json.loads(raw)
        except ValueError as exc:
            raise APIError("device returned an unrecognized Cloud name response", 502) from exc
        if not isinstance(answer, dict) or answer.get("success") not in (True, "true"):
            raise APIError("device did not accept Cloud name", 502)

    def read_mqtt_form(self, host: str) -> tuple[bool, MQTTForm]:
        page = self._exchange(host, "GET", "/index.html", limit=256 * 1024)
        parser = MQTTForm()
        parser.feed(page.decode("utf-8", errors="replace"))
        if set(parser.values) != MQTTForm.fields:
            raise APIError("thermostat does not expose MQTT configuration", 409)
        enabled = bool(re.search(rb"""\bmqttEnabled\s*=\s*["']1["']""", page))
        return enabled, parser

    def write_mqtt_configuration(self, host: str, config: dict):
        raw = self._post(host, "/mqtt.cgi", config, content_type="application/json; charset=utf-8")
        try:
            answer = json.loads(raw)
        except ValueError:
            return
        if isinstance(answer, dict) and answer.get("success") in (False, "false", "block"):
            raise APIError("thermostat rejected MQTT configuration", 409)

    def test_request(self, host: str, command: str) -> dict:
        raw = self._post(host, "/test.cgi", {"cmd": command, "submit": "Submit"},
                         content_type="application/json; charset=utf-8")
        if command == "telemetryGet":
            raw = raw.rstrip()
            # Some Wi-Fi firmware encloses a JSON object in unescaped quotes.
            embedded = re.fullmatch(
                rb'(\{\s*"success"\s*:\s*"true"\s*,\s*"value"\s*:\s*)"(\{.*\})"\s*\}?',
                raw, re.DOTALL,
            )
            if embedded:
                raw = embedded[1] + embedded[2] + b"}"
            elif raw.endswith(b'"'):
                # F2.2 may close the connection before writing the outer brace.
                raw += b"}"
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise APIError("device returned invalid diagnostics JSON", 502) from exc
        if not isinstance(result, dict) or result.get("success") not in (True, "true"):
            raise APIError("device did not return diagnostics", 502)
        return result

    def read_pairing_pin(self, host: str, firmware: str | None) -> str | None:
        status = self.test_request(host, "statusGet")
        pin = format_pairing_pin(status.get("pin"))
        if pin is not None or firmware == "2.2":
            return pin

        # Newer Wi-Fi firmware shows the PIN in its setup page and Wi-Fi scan response.
        page = self._exchange(host, "GET", "/index.html", limit=256 * 1024)
        match = re.search(rb"""(?m)^\s*var\s+currPin\s*=\s*["']([0-9]{3})["']""", page)
        if match:
            return match[1].decode("ascii")
        raw = self._exchange(host, "GET", "/wifiscan.cgi")
        try:
            scan = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise APIError("device returned invalid Wi-Fi status", 502) from exc
        result = scan.get("result") if isinstance(scan, dict) else None
        return format_pairing_pin(result.get("pin")) if isinstance(result, dict) else None


def format_pairing_pin(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{3}", value):
        return value
    if type(value) is int and 0 < value <= 999:
        return f"{value:03d}"
    return None


def legacy_firmware(parameters: dict) -> str | None:
    return parameters.get("legacy_firmware") if "par" not in parameters else None


def firmware_version(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    version = re.fullmatch(r"[Ff]?(\d{1,2})\.(\d{1,2})(?:\.\d+)*", raw)
    # MCU build strings put the major and minor digits together after the hardware code.
    if version is None:
        version = re.fullmatch(r"\d+\.(\d)(\d)\.\d+\.[A-Za-z](?:\.\d+)+", raw)
    if version:
        return f"{int(version[1])}.{int(version[2])}"
    return None


def stored_firmware(row) -> str | None:
    return row["firmware"] or legacy_firmware(json.loads(row["parameters"] or "{}"))


def supports_clock_mqtt(firmware: str | None) -> bool:
    return firmware is None or tuple(map(int, firmware.split("."))) >= (2, 4)


def supports_mqtt_control(firmware: str | None) -> bool:
    return firmware is None or tuple(map(int, firmware.split("."))) >= (2, 5)


def diagnostic_readings(value: object) -> dict:
    if isinstance(value, dict):
        readings = {}
        temperatures = {"floorTemp": "floor_c", "protTemp": "internal_c", "setTemp": "setpoint_c"}
        for field, key in temperatures.items():
            number = str(value.get(field, ""))
            if re.fullmatch(r"-?[0-9]{1,3}(?:[.,][0-9]{1,2})?", number):
                readings[key] = float(number.replace(",", "."))
        load = value.get("load")
        if load in ("0", "1", 0, 1):
            readings["heating"] = load in ("1", 1)
        return readings
    if not isinstance(value, str):
        return {}
    text = unescape(re.sub(r"<[^>]*>", " ", value))
    sensors = {"Пол": "floor_c", "Воздух": "air_c"}
    return {sensors[sensor]: float(number.replace(",", "."))
            for sensor, number in re.findall(r"\b(Пол|Воздух)\s+(-?\d{1,3}(?:[.,]\d{1,2})?)\s*°\s*[CС]\b", text)}


def parameter_map(response: dict) -> dict[int, tuple[int, str]]:
    result = {}
    parameters = response.get("par")
    if not isinstance(parameters, list):
        return result
    for item in parameters:
        if isinstance(item, list) and len(item) == 3:
            try:
                result[int(item[0])] = (int(item[1]), str(item[2]))
            except (TypeError, ValueError):
                continue
    return result


def state_from(telemetry: dict) -> dict:
    def temperature(key: str):
        try:
            return round(int(telemetry[key]) / 16, 2)
        except (KeyError, TypeError, ValueError):
            return None

    def bit(key: str):
        value = telemetry.get(key)
        return value in ("1", 1) if value in ("0", "1", 0, 1) else None

    state = {
        "floor_c": temperature("t.1"), "air_c": temperature("t.2"),
        "internal_c": temperature("t.0"), "setpoint_c": temperature("t.5"),
        "heating": bit("f.0"), "power_off": bit("f.16"),
        "mode": {"0": "schedule", "3": "manual", "4": "away", "5": "temporary"}.get(telemetry.get("m.1")),
        "control": {"0": "floor", "1": "air", "2": "extended"}.get(telemetry.get("m.0")),
        "local_lock": telemetry.get("m.3") in ("2", "3"),
        "wifi_dbm": int(telemetry["o.0"]) if str(telemetry.get("o.0", "")).lstrip("-").isdigit() else None,
    }
    readings = telemetry.get("legacy_readings")
    if isinstance(readings, dict):
        state.update(readings)
    return state


def clock_diagnostics(value: object, now: datetime) -> dict:
    if type(value) is not int and (not isinstance(value, str) or not value.isascii() or not value.isdigit()):
        return {"status": "unavailable"}
    try:
        seconds = int(value)
        if not 0 <= seconds <= 0xFFFFFFFF:
            return {"status": "unavailable"}
        device_time = TERNEO_EPOCH + timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        return {"status": "unavailable"}
    drift = round((device_time - now.replace(tzinfo=None)).total_seconds())
    utc_drift = (device_time - now.astimezone(timezone.utc).replace(tzinfo=None)).total_seconds()
    if abs(drift) <= CLOCK_TOLERANCE:
        status = "ok"
    elif abs(utc_drift) <= CLOCK_TOLERANCE:
        status = "utc_possible"
    else:
        status = "drift"
    return {"status": status, "device_time": device_time.isoformat(timespec="seconds"),
            "reference_time": now.isoformat(timespec="seconds"), "drift_seconds": drift}


def sensor_diagnostics(telemetry: dict, state: dict, parameters: dict) -> dict:
    mode = state.get("control")
    power_off = state.get("power_off")
    if mode is None or power_off is None:
        settings = parameter_map(parameters)
        if mode is None:
            mode = {"0": "floor", "1": "air", "2": "extended"}.get(settings.get(3, (None, None))[1])
        if power_off is None:
            power_off = settings.get(125, (None, None))[1] == "1"

    def sensor(kind, no_sensor, short):
        value = state.get(f"{kind}_c")
        expected = mode in (kind, "extended")
        if mode and not expected and value is None:
            status = "not_used"
        elif telemetry.get(short) in ("1", 1):
            status = "short_circuit"
        elif telemetry.get(no_sensor) in ("1", 1):
            status = "missing_sensor"
        elif value is not None:
            status = "ok"
        elif expected:
            status = "paused" if power_off else "no_reading"
        else:
            status = "unknown"
        return {"status": status, "temperature_c": value}

    return {"floor": sensor("floor", "f.3", "f.4"), "air": sensor("air", "f.5", "f.6")}
