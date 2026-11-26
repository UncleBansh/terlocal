#!/usr/bin/env python3
"""Serve the panel and its background jobs in one Waitress process."""

import logging
import signal
import threading
import time

from waitress import create_server

from app import create_app
from app.services.workers import listen_for_address_changes, monitor_event_connections, poll_devices
from config import Settings


logger = logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
        app = create_app(settings)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"terlocal configuration error: {exc}") from exc

    hub = app.extensions["terlocal_hub"]
    server = create_server(app, host=settings.http_host, port=settings.http_port,
                           threads=settings.http_threads, max_request_body_size=1024 * 1024)
    stop = threading.Event()
    workers = [
        threading.Thread(name="event-monitor", target=monitor_event_connections, args=(hub, stop), daemon=True),
    ]
    if settings.discovery_enabled:
        workers.append(threading.Thread(name="device-discovery", target=listen_for_address_changes,
                                        args=(hub, stop, settings.discovery_port), daemon=True))
    if not settings.mqtt_only:
        workers.append(threading.Thread(name="device-poll", target=poll_devices,
                                        args=(hub, stop, settings.poll_interval), daemon=True))
    if hub.mqtt is not None:
        workers.append(threading.Thread(name="mqtt-telemetry", target=hub.mqtt.run, args=(hub, stop), daemon=True))
    for worker in workers:
        worker.start()

    def shutdown(_signum, _frame):
        stop.set()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    logger.info("terlocal listening on %s:%d", settings.http_host, settings.http_port)
    try:
        server.run()
    finally:
        stop.set()
        server.close()
        deadline = time.monotonic() + 3
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))


if __name__ == "__main__":
    main()
