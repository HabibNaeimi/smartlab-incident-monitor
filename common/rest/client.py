"""Small JSON transport for the REST clients shared by application services."""

import requests
from pydantic import ValidationError


MAX_RESPONSE_BYTES = 1024 * 1024


class HTTPStatusError(RuntimeError):
    def __init__(self, status: int):
        super().__init__(f"Unexpected HTTP status {status}")
        self.status = status


class TransportError(RuntimeError):
    """The peer could not return a bounded, valid JSON response."""


def validate_timeout(timeout_s):
    if not 0 < timeout_s <= 10:
        raise ValueError("timeout_s must be greater than 0 and at most 10")
    return timeout_s


def request_json(method, url, model, *, service_id, timeout_s, body=None, headers=None):
    request_headers = {"Accept": "application/json", "X-Service-ID": service_id}
    if headers is not None:
        request_headers.update(headers)
    data = body.model_dump(mode="json") if body is not None else None
    try:
        with requests.request(
            method, url, headers=request_headers, json=data, timeout=timeout_s,
            allow_redirects=False, stream=True,
        ) as response:
            if response.status_code not in {200, 201}:
                raise HTTPStatusError(response.status_code)
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
            if content_type != "application/json":
                raise TransportError("returned invalid content")
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                payload.extend(chunk)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise TransportError("response is too large")
            return model.model_validate_json(payload)
    except (requests.RequestException, ValidationError):
        raise TransportError("request failed or returned invalid data") from None
