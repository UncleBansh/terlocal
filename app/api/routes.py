"""Panel-wide discovery, MQTT settings, and billing endpoints."""

from flask import Blueprint, request

from app.api.request import json_body, single_field
from app.extensions import get_hub


api = Blueprint("api", __name__, url_prefix="/api")


@api.get("/discovery")
def discover_devices():
    return get_hub().discover_devices()


@api.get("/consumption/monthly")
def monthly_consumption():
    return get_hub().monthly_consumption(request.args.get("month"))


@api.put("/consumption/tariff")
def save_tariff():
    return get_hub().save_consumption_tariff(single_field("rate_rub_per_kwh"))


@api.get("/mqtt/settings")
def mqtt_settings():
    return get_hub().mqtt_settings()


@api.put("/mqtt/settings")
def save_mqtt_settings():
    return get_hub().save_mqtt_settings(json_body())
