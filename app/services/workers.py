"""Background polling, event monitoring and UDP discovery."""

import json
import logging
import socket
import sqlite3
import threading
import time

from app.errors import APIError
from app.services.devices import EVENT_CHECK_INTERVAL, Hub


DISCOVERY_INTERVAL = 5
logger = logging.getLogger(__name__)


def listen_for_address_changes(hub: Hub, stop: threading.Event, port: int):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("0.0.0.0", port))
            listener.settimeout(1)
            hub.set_discovery_available(True)
            print(f"Listening for Terneo announcements on UDP {port}", flush=True)
            next_check = time.monotonic() + DISCOVERY_INTERVAL
            while not stop.is_set():
                try:
                    body, (host, _) = listener.recvfrom(4096)
                except TimeoutError:
                    pass
                else:
                    try:
                        message = json.loads(body)
                    except (ValueError, RecursionError):
                        message = None
                    hub.record_announcement(message, host)

                now = time.monotonic()
                if now < next_check:
                    continue
                next_check = now + DISCOVERY_INTERVAL
                announcements = hub._recent_announcements()
                if not announcements:
                    continue
                try:
                    addresses = {serial: info["host"] for serial, info in announcements.items()}
                    changes = hub.follow_announced_hosts(addresses)
                    for device_id, old, new in changes:
                        print(f"Device {device_id} address changed: {old} → {new}", flush=True)
                        try:
                            hub.refresh(device_id)
                        except APIError as exc:
                            print(f"Device {device_id} at {new}: {exc}", flush=True)
                except sqlite3.Error as exc:
                    print(f"Could not update device addresses: {exc}", flush=True)
                next_check = time.monotonic() + DISCOVERY_INTERVAL
    except OSError as exc:
        print(f"Terneo discovery is unavailable on UDP {port}: {exc}", flush=True)
    finally:
        hub.set_discovery_available(False)


def poll_devices(hub: Hub, stop: threading.Event, interval: int):
    while not stop.wait(interval):
        try:
            devices = hub.list_devices()
        except sqlite3.Error:
            logger.exception("Could not list devices for polling")
            continue
        for device in devices:
            if stop.is_set():
                return
            try:
                hub.refresh(device["id"])
            except (APIError, sqlite3.Error) as exc:
                logger.warning("Polling device %s: %s", device["id"], exc)


def monitor_event_connections(hub: Hub, stop: threading.Event):
    # Give the broker and devices time to reconnect after a panel restart.
    if stop.wait(hub.event_stale_after):
        return
    while not stop.is_set():
        try:
            hub.check_event_connections()
        except sqlite3.Error:
            logger.exception("Could not update the event log")
        stop.wait(EVENT_CHECK_INTERVAL)
