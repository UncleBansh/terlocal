"""Panel pages and web app entry points."""

from flask import Blueprint, current_app, render_template

from app.extensions import get_hub


main = Blueprint("main", __name__)


@main.get("/")
def index():
    return render_template("main/index.html")


@main.get("/manifest.webmanifest")
def manifest():
    response = current_app.send_static_file("manifest.webmanifest")
    response.mimetype = "application/manifest+json"
    return response


@main.get("/sw.js")
def service_worker():
    response = current_app.send_static_file("sw.js")
    response.mimetype = "text/javascript"
    return response


@main.get("/offline.html")
def offline_page():
    return render_template("main/offline.html")


@main.get("/health")
def health():
    return {"ok": True, "mqtt_only": get_hub().mqtt_only}
