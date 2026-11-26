"""Application-scoped thermostat service and its dependencies."""

from pathlib import Path

from flask import current_app

from app.errors import APIError
from app.services.devices import Hub
from app.services.mqtt import MQTTEnrollment, MQTTTransport
from app.services.protocol import valid_mqtt_endpoint
from config import Settings


def get_hub() -> Hub:
    return current_app.extensions["terlocal_hub"]


def build_hub(settings: Settings) -> Hub:
    try:
        valid_mqtt_endpoint(settings.mqtt_device_host or "localhost", settings.mqtt_device_port)
    except APIError as exc:
        raise ValueError(f"invalid TERNEO_MQTT_DEVICE_HOST or TERNEO_MQTT_DEVICE_PORT: {exc}") from exc
    mqtt = None
    if settings.mqtt_host:
        password = Path(settings.mqtt_password_file).read_text().rstrip("\r\n")
        if not password:
            raise ValueError("TERNEO_MQTT_PASSWORD_FILE is empty")
        mqtt = MQTTTransport(settings.mqtt_host, settings.mqtt_broker_port, settings.mqtt_user, password)
    enrollment = MQTTEnrollment(Path(settings.mqtt_enrollment_dir)) if settings.mqtt_enrollment_dir else None
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    return Hub(str(settings.db_path), stale_after=max(120, settings.poll_interval * 3),
               mqtt=mqtt, mqtt_only=settings.mqtt_only, enrollment=enrollment,
               mqtt_device_host=settings.mqtt_device_host, mqtt_device_port=settings.mqtt_device_port)
