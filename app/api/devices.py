"""Thermostat control and telemetry endpoints."""

import re

from flask import Blueprint, request

from app.api.request import json_body, single_field
from app.errors import APIError
from app.extensions import get_hub
from app.services.protocol import valid_cloud_name


devices = Blueprint("devices", __name__, url_prefix="/api/devices")


@devices.get("")
def list_devices():
    return get_hub().list_devices()


@devices.post("")
def add_device():
    data = json_body()
    hub = get_hub()
    cloud_name = valid_cloud_name(data["cloud_name"]) if "cloud_name" in data else None
    device = hub.add_device(data.get("name"), data.get("host"), expected_serial=data.get("expected_serial"))
    if cloud_name is not None:
        try:
            hub.apply_cloud_name(device["id"], cloud_name)
        except APIError as exc:
            device["cloud_update"] = {"status": "unconfirmed", "error": str(exc)}
        else:
            device["cloud_update"] = {"status": "submitted", "name": cloud_name}
    if hub.mqtt_setup_available:
        try:
            device["mqtt_setup"] = hub.configure_mqtt(device["id"])
        except APIError as exc:
            device["mqtt_setup"] = {"status": "unconfirmed", "error": str(exc)}
    return device, 201


@devices.get("/<int:device_id>")
def get_device(device_id):
    return get_hub().get_device(device_id)


@devices.patch("/<int:device_id>")
def rename_device(device_id):
    return get_hub().rename_device(device_id, single_field("name"))


@devices.delete("/<int:device_id>")
def delete_device(device_id):
    get_hub().delete_device(device_id)
    return {"deleted": True}


@devices.get("/<int:device_id>/pairing-pin")
def pairing_pin(device_id):
    return get_hub().get_pairing_pin(device_id)


@devices.post("/<int:device_id>/refresh")
def refresh_device(device_id):
    return get_hub().refresh(device_id, check_clock=True)


@devices.post("/<int:device_id>/mqtt")
def configure_device_mqtt(device_id):
    return get_hub().configure_mqtt(device_id)


@devices.post("/<int:device_id>/clock/sync")
def sync_clock(device_id):
    if request.mimetype != "application/json":
        raise APIError("clock sync requires a JSON request", 415)
    if json_body():
        raise APIError("clock sync uses the server time and accepts an empty JSON object")
    return get_hub().sync_clock(device_id)


@devices.put("/<int:device_id>/settings")
def save_device_settings(device_id):
    return get_hub().set_settings(device_id, json_body())


@devices.get("/<int:device_id>/schedule")
def get_schedule(device_id):
    return get_hub().get_schedule(device_id)


@devices.put("/<int:device_id>/schedule/<int:day>")
def save_schedule(device_id, day):
    return get_hub().set_schedule(device_id, day, json_body())


@devices.get("/<int:device_id>/history")
def history(device_id):
    try:
        limit = int(request.args.get("limit") or "200")
    except ValueError as exc:
        raise APIError("limit must be an integer") from exc
    if not 1 <= limit <= 1000:
        raise APIError("limit must be between 1 and 1000")
    return get_hub().history(device_id, limit)


@devices.get("/<int:device_id>/events")
def events(device_id):
    cursor = request.args.get("before")
    before = None
    if cursor is not None:
        if not re.fullmatch(r"[0-9]{1,19}", cursor) or not 1 <= int(cursor) <= 2**63 - 1:
            raise APIError("invalid events cursor")
        before = int(cursor)
    return get_hub().events(device_id, before)


@devices.get("/<int:device_id>/consumption")
def consumption(device_id):
    return get_hub().consumption(device_id, request.args.get("period") or "day")


@devices.put("/<int:device_id>/consumption")
def save_rated_power(device_id):
    return get_hub().set_rated_power(device_id, single_field("rated_power_w"))
