"""SQLite connections and startup schema upgrades."""

from contextlib import contextmanager
import sqlite3


DEVICE_QUERY = """
    SELECT devices.*, mqtt_readings.received_at AS mqtt_seen, mqtt_readings.readings AS mqtt_values,
           mqtt_readings.command_topics AS mqtt_command_topics
    FROM devices LEFT JOIN mqtt_readings ON mqtt_readings.device_id = devices.id
"""


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def prepare_schema(db):
    """Create missing tables and start the transaction for upgrades and backfills."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS devices (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL UNIQUE,
            serial TEXT NOT NULL UNIQUE, last_seen TEXT, last_error TEXT,
            telemetry TEXT, parameters TEXT, firmware TEXT, firmware_checked_at TEXT, rated_power_w INTEGER
        );
        CREATE TABLE IF NOT EXISTS samples (
            id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL,
            recorded_at TEXT NOT NULL, state TEXT NOT NULL,
            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS samples_device_time ON samples(device_id, id DESC);
        CREATE INDEX IF NOT EXISTS samples_device_recorded_at ON samples(device_id, recorded_at);
        CREATE TABLE IF NOT EXISTS mqtt_readings (
            device_id INTEGER PRIMARY KEY, received_at TEXT NOT NULL, readings TEXT NOT NULL,
            command_topics INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS daily_consumption (
            device_id INTEGER NOT NULL, day TEXT NOT NULL, observed_ms INTEGER NOT NULL, heating_ms INTEGER NOT NULL,
            PRIMARY KEY(device_id, day),
            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS device_event_state (
            device_id INTEGER PRIMARY KEY, connected INTEGER NOT NULL, setpoint_c REAL,
            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS device_events (
            id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL, recorded_at TEXT NOT NULL,
            kind TEXT NOT NULL, details TEXT NOT NULL,
            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS device_events_device_id ON device_events(device_id, id DESC);
    """)
    db.execute("BEGIN IMMEDIATE")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(devices)")}
    if "firmware" not in columns:
        db.execute("ALTER TABLE devices ADD COLUMN firmware TEXT")
    if "firmware_checked_at" not in columns:
        db.execute("ALTER TABLE devices ADD COLUMN firmware_checked_at TEXT")
    if "rated_power_w" not in columns:
        db.execute("ALTER TABLE devices ADD COLUMN rated_power_w INTEGER")
    mqtt_columns = {row["name"] for row in db.execute("PRAGMA table_info(mqtt_readings)")}
    if "command_topics" not in mqtt_columns:
        db.execute("ALTER TABLE mqtt_readings ADD COLUMN command_topics INTEGER NOT NULL DEFAULT 1")
