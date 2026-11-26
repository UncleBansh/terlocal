"""Application factory for the Terneo Flask panel."""

from flask import Flask
from werkzeug.exceptions import HTTPException

from app.api.devices import devices
from app.api.request import MAX_JSON_BYTES
from app.api.routes import api
from app.errors import APIError
from app.extensions import build_hub
from app.main.routes import main
from app.services.devices import Hub
from config import Settings


def create_app(settings: Settings | None = None, *, hub: Hub | None = None) -> Flask:
    app = Flask(__name__, static_url_path="/assets")
    app.config["MAX_CONTENT_LENGTH"] = MAX_JSON_BYTES
    app.json.ensure_ascii = False
    app.extensions["terneo_hub"] = hub if hub is not None else build_hub(settings or Settings.from_env())
    app.url_map.strict_slashes = False
    app.register_blueprint(main)
    app.register_blueprint(api)
    app.register_blueprint(devices)

    @app.errorhandler(APIError)
    def handle_api_error(error):
        return {"error": str(error)}, error.status

    @app.errorhandler(HTTPException)
    def handle_http_error(error):
        response = error.get_response()
        messages = {404: "route not found", 500: "internal server error"}
        response.set_data(app.json.dumps({"error": messages.get(error.code, error.description)}))
        response.mimetype = "application/json"
        return response

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app
