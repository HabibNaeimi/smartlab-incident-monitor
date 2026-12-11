"""Parse HTTP input, preserve request IDs, and return safe JSON errors."""

import json
import re
from functools import wraps
from urllib.parse import parse_qs
from uuid import uuid4

import cherrypy
from pydantic import Field, ValidationError

from common.models.validation import StrictModel, validate_uuid_id


MAX_BODY_BYTES = 64 * 1024


class NoQuery(StrictModel):
    """An endpoint that accepts no query parameters."""


class PaginationQuery(StrictModel):
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def request_id() -> str:
    existing = cherrypy.response.headers.get("X-Request-ID")
    if existing:
        return existing
    value = cherrypy.request.headers.get("X-Request-ID", "")
    try:
        validate_uuid_id(value, "req")
    except ValueError:
        value = "req_" + str(uuid4())
    cherrypy.response.headers["X-Request-ID"] = value
    return value


def error_body(status: int, code: str, message: str) -> dict:
    cherrypy.response.status = status
    return {"error": {"code": code, "message": message, "details": {},
                      "request_id": request_id()}}


def error_page(status, message, traceback, version):
    """Format errors raised by CherryPy before an endpoint is called."""
    number = int(status.split()[0])
    codes = {400: "validation_error", 403: "forbidden", 404: "not_found",
             405: "validation_error", 411: "validation_error",
             413: "validation_error", 415: "validation_error", 503: "not_ready"}
    code = codes.get(number, "internal_error")
    cherrypy.response.headers["Content-Type"] = "application/json"
    return json.dumps(error_body(number, code, "Request could not be processed")).encode()


def json_endpoint(handler):
    """All endpoint methods share request-ID and error handling."""
    @wraps(handler)
    def wrapped(*args, **kwargs):
        request_id()
        try:
            return handler(*args, **kwargs)
        except APIError as error:
            return error_body(error.status, error.code, str(error))
        except cherrypy.HTTPError:
            raise
        except Exception:
            cherrypy.log("Unexpected request failure", severity=40)
            return error_body(500, "internal_error", "Request could not be processed")
    return wrapped


def read_json(model):
    if cherrypy.request.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
        raise APIError(400, "validation_error", "Content-Type must be application/json")
    try:
        # CherryPy's json_in tool has already decoded the bounded UTF-8 body.
        return model.model_validate(cherrypy.request.json)
    except (ValidationError, AttributeError):
        raise APIError(400, "validation_error", "Request body does not match the contract") from None


def read_query(model):
    # URL parameters only: the dispatcher's path variables are separate.
    values = parse_qs(cherrypy.request.query_string, keep_blank_values=True)
    if any(len(items) != 1 for items in values.values()):
        raise APIError(400, "invalid_query", "Repeated query parameter")
    query = {name: items[0] for name, items in values.items()}
    for name in ("limit", "offset"):
        if name in query:
            if not re.fullmatch(r"[0-9]+", query[name]):
                raise APIError(400, "invalid_query", "Invalid pagination")
            try:
                query[name] = int(query[name])
            except ValueError:
                raise APIError(400, "invalid_query", "Invalid pagination") from None
    try:
        return model.model_validate(query)
    except ValidationError:
        raise APIError(400, "invalid_query", "Query does not match the contract") from None


def mount_app(app, host: str, port: int) -> None:
    cherrypy.config.update({
        "server.socket_host": host, "server.socket_port": port,
        "server.max_request_body_size": MAX_BODY_BYTES,
        "server.socket_timeout": 5,
        "engine.autoreload.on": False, "log.screen": False,
    })
    cherrypy.tree.mount(app, "/", {"/": {
        "request.dispatch": app.dispatcher(),
        "tools.json_in.on": True,
        "tools.json_in.content_type": "application/json",
        "tools.json_in.force": False,
        "tools.json_out.on": True,
        "request.show_tracebacks": False,
        "error_page.default": error_page,
        "tools.trailing_slash.on": False,
    }})
