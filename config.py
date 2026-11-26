"""Read and validate deployment settings from the environment."""

from dataclasses import dataclass
import os
from pathlib import Path


def env_int(name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
        raise ValueError(f"{name} must be {bounds}")
    return value


@dataclass(frozen=True)
class Settings:
    http_host: str
    http_port: int
    http_threads: int
    db_path: Path
    poll_interval: int
    discovery_enabled: bool
    discovery_port: int
    mqtt_only: bool
    mqtt_host: str
    mqtt_broker_port: int
    mqtt_user: str
    mqtt_password_file: str
    mqtt_enrollment_dir: str
    mqtt_device_host: str
    mqtt_device_port: int

    @classmethod
    def from_env(cls):
        mqtt_only = os.getenv("TERNEO_MQTT_ONLY", "0")
        if mqtt_only not in {"0", "1"}:
            raise ValueError("TERNEO_MQTT_ONLY must be 0 or 1")
        settings = cls(
            http_host=os.getenv("TERNEO_HTTP_HOST", "127.0.0.1"),
            http_port=env_int("TERNEO_HTTP_PORT", 8080, 1, 65535),
            http_threads=env_int("TERNEO_HTTP_THREADS", 8, 1),
            db_path=Path(os.getenv("TERNEO_DB_PATH", "terneo.sqlite3")),
            poll_interval=env_int("TERNEO_POLL_INTERVAL", 30, 5),
            discovery_enabled=bool(env_int("TERNEO_DISCOVERY_ENABLED", 1, 0, 1)),
            discovery_port=env_int("TERNEO_DISCOVERY_PORT", 23500, 1, 65535),
            mqtt_only=mqtt_only == "1",
            mqtt_host=os.getenv("TERNEO_MQTT_HOST", ""),
            mqtt_broker_port=env_int("TERNEO_MQTT_BROKER_PORT", 1883, 1, 65535),
            mqtt_user=os.getenv("TERNEO_MQTT_USER", "terneo-reader"),
            mqtt_password_file=os.getenv("TERNEO_MQTT_PASSWORD_FILE", ""),
            mqtt_enrollment_dir=os.getenv("TERNEO_MQTT_ENROLLMENT_DIR", ""),
            mqtt_device_host=os.getenv("TERNEO_MQTT_DEVICE_HOST", ""),
            mqtt_device_port=env_int("TERNEO_MQTT_DEVICE_PORT", 1883, 1, 65535),
        )
        if settings.mqtt_only and not settings.mqtt_host:
            raise ValueError("TERNEO_MQTT_ONLY=1 requires TERNEO_MQTT_HOST")
        if settings.mqtt_host and not settings.mqtt_password_file:
            raise ValueError("TERNEO_MQTT_HOST requires TERNEO_MQTT_PASSWORD_FILE")
        return settings
