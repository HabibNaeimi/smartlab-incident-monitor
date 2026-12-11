"""These requests cross a real HTTP socket into the mounted CherryPy provider."""

import http.client
import json
import socket

import cherrypy
import pytest

from common.config import load_config
from common.models.service_catalog import HealthResponse, ServiceHeartbeatRequest
from services.service_catalog.api import CatalogAPI
from services.service_catalog.main import mount_app
from services.service_catalog.store import CatalogStore


@pytest.fixture(scope="module")
def live_catalog(tmp_path_factory):
    from datetime import datetime, timedelta, timezone
    from pathlib import Path
    from uuid import uuid4
    from common.models.service_catalog import GlobalPlatformConfig, ServiceRegistration

    class Clock:
        now = datetime(2026, 11, 21, tzinfo=timezone.utc)

        def __call__(self):
            return self.now

        def advance(self, seconds):
            self.now += timedelta(seconds=seconds)

    clock = Clock()
    path = Path(__file__).resolve().parents[3] / "services/service_catalog/config/global.json"
    config = GlobalPlatformConfig.model_validate_json(path.read_bytes())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    store = CatalogStore(tmp_path_factory.mktemp("http-catalog") / "catalog.json", 90, clock)
    registration = ServiceRegistration(
        schema_version=1, service_id="svc_" + str(uuid4()), service_name="service-catalog",
        instance_id="catalog-01", base_url=f"http://127.0.0.1:{port}",
        health_url=f"http://127.0.0.1:{port}/health", version="0.1.0", capabilities=[])
    store.register(registration)
    app = CatalogAPI(store, config, registration)
    mount_app(app, "127.0.0.1", port)
    app.start()
    cherrypy.engine.start()
    yield app, port, clock
    app.stop()
    cherrypy.engine.exit()
    cherrypy.tree.apps.clear()


def request(live_catalog, method, path, body=None, headers=None, raw=None):
    _, port, _ = live_catalog
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    sent_headers = {"Content-Type": "application/json"}
    sent_headers.update(headers or {})
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    try:
        connection.request(method, path, body=data, headers=sent_headers)
        response = connection.getresponse()
        result = response.read()
        assert response.getheader("Content-Type").startswith("application/json")
        assert response.getheader("X-Request-ID", "").startswith("req_")
        return response.status, response.headers, json.loads(result)
    finally:
        connection.close()


def register(live_catalog, body, **headers):
    return request(live_catalog, "POST", "/api/v1/services/register", body.model_dump(),
                   {"X-Service-ID": body.service_id, **headers})


def test_http_registration_discovery_expiry_recovery_and_reload(live_catalog, registration):
    app, _, clock = live_catalog
    body = registration(service_name="f03-http")
    status, headers, first = register(live_catalog, body)
    assert status == 201 and first["status"] == "starting"
    assert headers.get("Idempotent-Replay") is None
    assert request(live_catalog, "GET", "/api/v1/services/by-name/f03-http")[2] == {"items": [], "count": 0}
    status, headers, repeated = register(live_catalog, body)
    assert status == 200 and headers.get("Idempotent-Replay") is None and repeated == first
    path = f"/api/v1/services/{body.service_id}/heartbeat"
    status, _, healthy = request(live_catalog, "PUT", path,
                                dict(schema_version=1, status="healthy", observed_at="2000-01-01T00:00:00Z"),
                                {"X-Service-ID": body.service_id})
    assert status == 200 and healthy["last_seen_at"].startswith("2026-11-21")
    clock.advance(10)
    assert register(live_catalog, body)[2] == healthy
    assert request(live_catalog, "GET", "/api/v1/services/by-name/f03-http")[2]["count"] == 1
    clock.advance(80)
    status, _, expired = register(live_catalog, body)
    assert status == 200 and expired["status"] == "unavailable"
    assert expired["last_seen_at"] == healthy["last_seen_at"]
    assert request(live_catalog, "GET", "/api/v1/services/by-name/f03-http")[2]["items"] == []
    status, _, recovered = request(live_catalog, "PUT", path,
                                  dict(schema_version=1, status="healthy", observed_at="2000-01-01T00:00:00Z"),
                                  {"X-Service-ID": body.service_id})
    loaded = CatalogStore(app.store.path, 90, clock)
    assert not loaded.register(body).created
    assert loaded.register(body).record.model_dump() == recovered
    assert request(live_catalog, "GET", "/api/v1/services/by-name/f03-http")[2]["count"] == 1


def test_http_registration_conflicting_content(live_catalog, registration):
    body = registration()
    register(live_catalog, body)
    changed = body.model_copy(update={"instance_id": "different"})
    status, _, result = register(live_catalog, changed)
    assert status == 409 and result["error"]["code"] == "resource_conflict"


@pytest.mark.parametrize("caller", ["", "svc_unknown"])
def test_registration_caller_identity_is_enforced(live_catalog, registration, caller):
    status, _, result = register(live_catalog, registration(), **{"X-Service-ID": caller})
    assert status == 403 and result["error"]["code"] == "forbidden"


@pytest.mark.parametrize("legacy_key", ["", "short", "old-client-key"])
def test_legacy_registration_key_is_ignored(live_catalog, registration, legacy_key):
    body = registration()
    status, headers, _ = register(live_catalog, body, **{"Idempotency-Key": legacy_key})
    assert status == 201 and headers.get("Idempotent-Replay") is None
    status, headers, _ = register(live_catalog, body)
    assert status == 200 and headers.get("Idempotent-Replay") is None


@pytest.mark.parametrize("raw", [b"{", b"[]", b"null", b'{"schema_version":true}',
                                 b'{"INFLUXDB_TOKEN":"secret-value-must-not-leak"}', b"\xff"])
def test_invalid_json_and_models_have_safe_errors(live_catalog, raw):
    status, _, body = request(live_catalog, "POST", "/api/v1/services/register", raw=raw)
    assert status == 400
    assert body["error"]["code"] == "validation_error"
    assert "secret-value-must-not-leak" not in json.dumps(body)
    assert "Traceback" not in json.dumps(body)


@pytest.mark.parametrize("query", ["?other=value", "?limit=0", "?limit=501", "?limit=true",
                                  "?offset=-1", "?status=online", "?status=healthy&status=degraded"])
def test_query_contract(live_catalog, query):
    status, _, body = request(live_catalog, "GET", "/api/v1/services" + query)
    assert status == 400 and body["error"]["code"] == "invalid_query"


def test_global_health_error_headers_and_no_unimplemented_tools(live_catalog):
    status, _, config = request(live_catalog, "GET", "/api/v1/config/global")
    assert status == 200 and config["mqtt"]["port"] == 1883
    assert set(config) == {"schema_version", "config_version", "site_id", "mqtt", "service_heartbeat", "discovery_cache"}
    status, _, health = request(live_catalog, "GET", "/health")
    assert status == 200
    HealthResponse.model_validate(health)
    supplied = "req_234f720b-3df0-42d0-92a9-acfb4bd3f82e"
    status, headers, error = request(live_catalog, "GET", "/missing", headers={"X-Request-ID": supplied})
    assert status == 404 and headers["X-Request-ID"] == supplied
    assert error["error"]["request_id"] == supplied
    assert request(live_catalog, "GET", "/api/v1/tools")[2] == {"items": [], "count": 0, "limit": 100, "offset": 0}


def test_identity_on_update_and_status_route(live_catalog, registration):
    body = registration()
    register(live_catalog, body)
    path = f"/api/v1/services/{body.service_id}/status"
    payload = dict(schema_version=1, status="degraded", reason="demo", observed_at="2000-01-01T00:00:00Z")
    assert request(live_catalog, "PUT", path, payload)[0] == 403
    status, _, result = request(live_catalog, "PUT", path, payload, {"X-Service-ID": body.service_id})
    assert status == 200 and result["status"] == "degraded" and result["status_reason"] == "demo"
    healthy = request(live_catalog, "GET", "/api/v1/services/by-name/dashboard")[2]["items"]
    assert body.service_id not in [record["service_id"] for record in healthy]


def test_real_catalog_client(live_catalog, registration):
    from common.clients.service_catalog.client import CatalogClient
    _, port, _ = live_catalog
    settings = load_config(dict(SERVICE_NAME="dashboard", INSTANCE_ID="demo-01",
                                BASE_URL="http://dashboard:8090", SERVICE_CATALOG_URL=f"http://127.0.0.1:{port}"))
    client = CatalogClient(settings)
    body = registration(service_id=settings.service_id, instance_id="demo-01")
    assert client.register(body).status == "starting"
    assert client.global_config().mqtt.host == "mosquitto"
    client.heartbeat(ServiceHeartbeatRequest(schema_version=1, status="healthy", observed_at="2000-01-01T00:00:00Z"))
    assert settings.service_id in [record.service_id for record in client.discover("dashboard")]


def test_collection_filter_pagination_and_order(live_catalog, registration):
    identities = []
    for _ in range(3):
        body = registration(service_name="f03-page")
        register(live_catalog, body)
        identities.append(body.service_id)
    status, _, result = request(live_catalog, "GET", "/api/v1/services?service_name=f03-page&status=starting&capability=telemetry_view&limit=2&offset=1")
    assert status == 200 and result["count"] == 2 and result["limit"] == 2 and result["offset"] == 1
    assert [record["service_id"] for record in result["items"]] == sorted(identities)[1:]


def test_health_reflects_persistence_failure(live_catalog, monkeypatch):
    app, _, _ = live_catalog
    with monkeypatch.context() as patch:
        patch.setattr(app.store, "persistence_healthy", False)
        status, _, body = request(live_catalog, "GET", "/health")
        assert status == 503 and body["dependencies"] == {"snapshot": "unavailable"}


@pytest.mark.parametrize("failure", ["not-ready", "partial-config"])
def test_client_rejects_bad_http_provider_and_expires_cache(live_catalog, monkeypatch, failure):
    from types import SimpleNamespace
    from common.clients.service_catalog.client import CatalogClient, CatalogUnavailable
    app, port, _ = live_catalog
    settings = load_config(dict(SERVICE_NAME="dashboard", INSTANCE_ID="demo-01",
                                BASE_URL="http://dashboard:8090", SERVICE_CATALOG_URL=f"http://127.0.0.1:{port}"))
    now = [0.0]
    client = CatalogClient(settings, clock=lambda: now[0])
    good = client.global_config()
    with monkeypatch.context() as patch:
        if failure == "not-ready":
            patch.setattr(app, "ready", False)
        else:
            patch.setattr(app, "config", SimpleNamespace(model_dump=lambda: {"schema_version": 1}))
        now[0] = 30
        assert client.global_config() == good
        assert client.dependency_status == "degraded"
        now[0] = 300
        with pytest.raises(CatalogUnavailable):
            client.global_config()
        assert client.dependency_status == "unavailable"
    assert client.global_config() == good
    assert client.dependency_status == "healthy"


@pytest.mark.parametrize("path", [
    "/api/v1/services/by-name/dashboard?service_name=ingestion",
    "/api/v1/config/global?secret=ignored",
    "/health?status=healthy",
])
def test_router_rejects_undocumented_query_parameters(live_catalog, path):
    status, _, result = request(live_catalog, "GET", path)
    assert status == 400 and result["error"]["code"] == "invalid_query"


def test_query_cannot_override_service_id_from_path(live_catalog, registration):
    body = registration()
    register(live_catalog, body)
    path = f"/api/v1/services/{body.service_id}?service_id=svc_invalid"
    status, _, result = request(live_catalog, "GET", path)
    assert status == 400 and result["error"]["code"] == "invalid_query"


@pytest.mark.parametrize("failure", ["timeout", "oversized-response"])
def test_http_client_transport_limits(live_catalog, monkeypatch, failure):
    import time
    from types import SimpleNamespace
    from common.clients.service_catalog.client import CatalogClient, CatalogUnavailable
    app, port, _ = live_catalog
    settings = load_config(dict(SERVICE_NAME="dashboard", INSTANCE_ID="demo-01",
                                BASE_URL="http://dashboard:8090", SERVICE_CATALOG_URL=f"http://127.0.0.1:{port}"))
    client = CatalogClient(settings, timeout_s=0.05 if failure == "timeout" else 2)
    with monkeypatch.context() as patch:
        if failure == "timeout":
            good = app.config

            def slow_response():
                time.sleep(0.2)
                return good.model_dump()

            patch.setattr(app, "config", SimpleNamespace(model_dump=slow_response))
        else:
            patch.setattr(
                "common.rest.client.MAX_RESPONSE_BYTES",
                32,
            )
            from common.models.service_catalog import GlobalPlatformConfig
            with pytest.raises(CatalogUnavailable, match="too large"):
                client._request("GET", "/api/v1/config/global", GlobalPlatformConfig)
        with pytest.raises(CatalogUnavailable):
            client.global_config()
        assert client.dependency_status == "unavailable"
