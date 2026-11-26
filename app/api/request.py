"""Validation shared by JSON API routes."""

from flask import request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from app.errors import APIError


MAX_JSON_BYTES = 16_384


def json_body() -> dict:
    if not request.is_json:
        raise APIError("request requires JSON", 415)
    if request.content_length == 0:
        raise APIError(f"JSON body must be 1 to {MAX_JSON_BYTES} bytes")
    try:
        body = request.get_json()
    except RequestEntityTooLarge as exc:
        raise APIError(f"JSON body must be 1 to {MAX_JSON_BYTES} bytes", 413) from exc
    except BadRequest as exc:
        raise APIError("invalid JSON") from exc
    if not isinstance(body, dict):
        raise APIError("JSON body must be an object")
    return body


def single_field(name):
    data = json_body()
    if set(data) != {name}:
        raise APIError(f"expected only {name}")
    return data[name]
