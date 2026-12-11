from uuid import uuid4

import cherrypy
import pytest
import requests

from common.clients.device_catalog.client import DeviceCatalogRequestError, DeviceCatalogUnavailable
from common.clients.service_catalog.client import CatalogUnavailable
from common.models.device_catalog import DeviceRegistration, DeviceStatusUpdate, DeviceTopics, Heartbeat
from common.models.service_catalog import ServiceStatusRequest
from common.models.validation import timestamp
from common.rest.server import mount_app
from services.device_catalog.main import create_app


@pytest.fixture(scope="module")
def service_url(tmp_path_factory, run_catalog):
    path = tmp_path_factory.mktemp("f04-service") / "catalog.json"
    with run_catalog("service-catalog", path) as (url, _health):
        yield url


@pytest.fixture
def live_device(tmp_path, clock, monkeypatch, service_url, http_port):
    port = http_port
    url = f"http://127.0.0.1:{port}"
    for key, value in {
        "SERVICE_NAME": "device-catalog", "INSTANCE_ID": "device-catalog-01",
        "BASE_URL": url, "SERVICE_CATALOG_URL": service_url, "SERVICE_BOOTSTRAP_PATH": "",
    }.items():
        monkeypatch.setenv(key, value)
    app, _ = create_app(tmp_path / "devices.json")
    app.store.clock = clock
    # CherryPy retains its server object after exit, including the old bind address.
    monkeypatch.setattr(cherrypy.server, "httpserver", None)
    mount_app(app, "127.0.0.1", port)
    cherrypy.engine.start()
    try:
        app.refresh_service()
        yield url, app
    finally:
        app.stop()
        cherrypy.engine.exit()
        cherrypy.tree.apps.clear()


def request(url, method, path, *, caller=None, key=None, body=None, raw=None, headers=None):
    request_headers = dict(headers or {})
    if caller is not None:
        request_headers["X-Service-ID"] = caller
    if key is not None:
        request_headers["Idempotency-Key"] = key
    return requests.request(
        method, url + path, json=body, data=raw, headers=request_headers, timeout=2,
    )


def post(url, body, *, caller=None, key="register-one"):
    return request(url, "POST", "/api/v1/devices/register",
                   caller=caller or body.managed_by_service_id, key=key, body=body.model_dump())


def error_is(response, status, code):
    assert response.status_code == status, response.text
    data = response.json()
    assert set(data) == {"error"}
    assert data["error"]["code"] == code
    assert data["error"]["request_id"] == response.headers["X-Request-ID"]


def observation(device_id, observed_at, **overrides):
    data = {
        "schema_version": 1, "device_id": device_id,
        "heartbeat_id": "evt_" + str(uuid4()), "observed_at": observed_at,
    }
    return Heartbeat.model_validate(data | overrides)


def test_four_registrations_discovery_and_filtering(live_device, service_url, make_caller, registration):
    url, app = live_device
    connector = make_caller(service_url, "device-connector")
    owner_id = connector.catalog.settings.service_id
    expected = []
    for index in range(4):
        body = registration(owner_id, fixture=index)
        record = connector.register(body, idempotency_key="register-" + body.device_id)
        cfg = connector.get_config(body.device_id)
        actions = connector.get_actions(body.device_id)
        expected.append(record.device_id)
        assert record.status == "offline" and record.last_seen_at is None
        assert record.managed_by_service_id == owner_id
        assert connector.get_device(record.device_id) == record
        assert set(record.model_dump()) - set(cfg.model_dump()) == {
            "status", "last_seen_at", "registered_at", "updated_at",
        }
        assert {"telemetry", "heartbeat", "status", "cmd", "ack"} == set(cfg.topics.model_dump())
        assert cfg.topics.telemetry == f"smartlab/polito-smartlab/devices/{record.device_id}/telemetry"
        assert actions.items == body.allowed_actions and actions.config_version == cfg.config_version == 1

    results = connector.list_devices(managed_by_service_id=owner_id)
    assert results.count == 4 and [record.device_id for record in results.items] == sorted(expected)
    page = connector.list_devices(limit=1, offset=1, zone="lab-a", status="offline", command_capable=False)
    assert (page.limit, page.offset, page.count, page.items[0].device_id) == (1, 1, 1, "temp-lab-a-01")
    assert connector.list_devices(command_capable=True).items[0].device_type == "smart_plug"
    assert connector.list_devices(device_type="broker_probe").count == 1

    assert request(url, "GET", "/health").json()["status"] == "healthy"
    assert connector.catalog.discover("device-catalog")[0].service_id == app.registration.service_id


def test_registration_replay_refresh_and_update_keep_runtime_state(
    live_device, service_url, make_caller, registration, clock,
):
    url, _ = live_device
    connector = make_caller(service_url, "device-connector")
    ingestion = make_caller(service_url, "ingestion")
    body = registration(connector.catalog.settings.service_id)
    first = post(url, body)
    assert first.status_code == 201
    assert "Idempotent-Replay" not in first.headers
    clock.advance(1)
    event = observation(body.device_id, "2026-01-01T10:00:00Z")
    online = ingestion.heartbeat(event)
    assert online.status == "online" and online.last_seen_at == timestamp(clock())

    replay = post(url, body)
    assert replay.status_code == 200 and replay.headers["Idempotent-Replay"] == "true"
    assert replay.json() == first.json()
    refreshed = post(url, body, key="register-fresh")
    assert refreshed.status_code == 200 and "Idempotent-Replay" not in refreshed.headers
    assert refreshed.json() == online.model_dump()

    change = body.model_copy(update={"display_name": "Updated lab sensor"})
    error_is(post(url, change), 409, "idempotency_conflict")
    clock.advance(1)
    changed = post(url, change, key="register-new-config")
    assert changed.status_code == 200
    updated = connector.get_device(body.device_id)
    assert updated.display_name == change.display_name and updated.config_version == 2
    assert updated.updated_at == timestamp(clock())
    assert updated.registered_at == online.registered_at
    assert (updated.status, updated.last_seen_at) == (online.status, online.last_seen_at)
    error_is(post(url, body.model_copy(update={"device_type": "broker_probe"}), key="register-type"),
             409, "resource_conflict")


def test_only_the_same_connector_deployment_can_reclaim_an_inactive_owner(
    live_device, service_url, make_caller, registration, clock,
):
    url, _ = live_device
    original = make_caller(service_url, "device-connector")
    old_settings = original.catalog.settings
    ingestion = make_caller(service_url, "ingestion")
    body = registration(old_settings.service_id)
    registered = original.register(body, idempotency_key="register-one")
    clock.advance(1)
    heartbeat = ingestion.heartbeat(observation(body.device_id, timestamp(clock()), sequence=101))
    other = make_caller(service_url, "device-connector")
    change = registration(other.catalog.settings.service_id)
    error_is(post(url, change), 409, "resource_conflict")

    restart = make_caller(service_url, "device-connector", instance_id=old_settings.bootstrap.instance_id)
    rebinding = registration(restart.catalog.settings.service_id)
    error_is(post(url, rebinding), 409, "resource_conflict")
    original.catalog.status(ServiceStatusRequest(
        schema_version=1, status="stopping", reason="graceful_shutdown", observed_at=timestamp(clock()),
    ))
    error_is(post(url, change), 409, "resource_conflict")
    rebound = restart.register(rebinding, idempotency_key="register-one")
    assert rebound.device_id == registered.device_id and rebound.registered_at == registered.registered_at
    assert rebound.managed_by_service_id != registered.managed_by_service_id
    assert (rebound.status, rebound.last_seen_at, rebound.config_version) == ("online", heartbeat.last_seen_at, 2)
    clock.advance(1)
    reset = observation(body.device_id, timestamp(clock()), sequence=0,
                        connector_instance_id=old_settings.bootstrap.instance_id)
    assert ingestion.heartbeat(reset).last_seen_at == timestamp(clock())


@pytest.mark.parametrize("topical_error", ["site", "wildcard", "device", "duplicate", "root"])
def test_registration_rejects_noncanonical_topics(
    live_device, service_url, make_caller, registration, topical_error,
):
    url, _ = live_device
    connector = make_caller(service_url, "device-connector")
    body = registration(connector.catalog.settings.service_id).model_dump()
    topics = DeviceTopics.for_device(body["device_id"], root="smartlab", site="polito-smartlab").model_dump()
    body["requested_settings"]["requested_topics"] = topics

    if topical_error == "site":
        body["requested_settings"]["site_id"] = "other-site"
    elif topical_error == "wildcard":
        topics["telemetry"] = "smartlab/polito-smartlab/devices/+/telemetry"
    elif topical_error == "device":
        topics["status"] = "smartlab/polito-smartlab/devices/other-device/status"
    elif topical_error == "duplicate":
        topics["ack"] = topics["cmd"]
    else:
        topics["telemetry"] = "alternate/polito-smartlab/devices/temp-lab-a-01/telemetry"

    error_is(post(url, DeviceRegistration.model_validate(body)), 400, "validation_error")
    assert connector.list_devices().count == 0


def test_exact_proposed_topics_resolve_to_the_same_config(live_device, service_url, make_caller, registration):
    url, _ = live_device
    connector = make_caller(service_url, "device-connector")
    original = registration(connector.catalog.settings.service_id)
    assert post(url, original).status_code == 201
    body = original.model_dump()
    body["requested_settings"]["requested_topics"] = connector.get_config(original.device_id).topics.model_dump()
    exact = post(url, DeviceRegistration.model_validate(body), key="exact-topics")
    assert exact.status_code == 200 and exact.json()["config_version"] == 1


def test_safe_errors_for_bad_http_unknown_devices_and_invalid_queries(
    live_device, service_url, make_caller, registration,
):
    url, _ = live_device
    connector = make_caller(service_url, "device-connector")
    body = registration(connector.catalog.settings.service_id)
    error_is(post(url, body, key=None), 400, "validation_error")
    error_is(post(url, body, key="short"), 400, "validation_error")
    error_is(request(url, "POST", "/api/v1/devices/register", raw="broken",
                     headers={"Content-Type": "application/json"}), 400, "validation_error")
    error_is(request(url, "POST", "/api/v1/devices/register", raw=body.model_dump_json(),
                     headers={"Content-Type": "text/plain"}), 400, "validation_error")
    for query in ("type=temperature_sensor", "limit=0", "offset=-1", "limit=1&limit=2", "command_capable=yes"):
        error_is(request(url, "GET", "/api/v1/devices?" + query), 400, "invalid_query")
    error_is(request(url, "GET", "/api/v1/devices/Temp-1"), 400, "validation_error")
    error_is(request(url, "GET", "/api/v1/devices/unknown?device_id=foo"), 400, "invalid_query")
    request_id = "req_" + str(uuid4())
    missing = request(url, "GET", "/api/v1/devices/unknown", headers={"X-Request-ID": request_id})
    error_is(missing, 404, "not_found")
    assert missing.headers["X-Request-ID"] == request_id
    assert "Traceback" not in missing.text
    for suffix in ("/config", "/actions"):
        error_is(request(url, "GET", "/api/v1/devices/unknown" + suffix), 404, "not_found")
    error_is(request(url, "GET", "/no-route"), 404, "not_found")


def test_observation_requires_ingestion_and_valid_device_identity(
    live_device, service_url, make_caller, registration, clock,
):
    url, _ = live_device
    connector = make_caller(service_url, "device-connector")
    ingestion = make_caller(service_url, "ingestion")
    nobody = make_caller(service_url, "device-connector", register=False)
    body = registration(connector.catalog.settings.service_id)
    error_is(post(url, body, caller=ingestion.catalog.settings.service_id), 403, "forbidden")
    error_is(post(url, registration(nobody.catalog.settings.service_id)), 403, "forbidden")
    error_is(post(url, registration(ingestion.catalog.settings.service_id)), 403, "forbidden")
    assert post(url, body).status_code == 201

    event = observation(body.device_id, "2001-01-01T00:00:00Z")
    path = f"/api/v1/devices/{body.device_id}/heartbeat"
    error_is(request(url, "PUT", path, body=event.model_dump()), 403, "forbidden")
    error_is(request(url, "PUT", path, caller=connector.catalog.settings.service_id,
                     body=event.model_dump()), 403, "forbidden")
    error_is(request(url, "PUT", "/api/v1/devices/unknown/heartbeat",
                     caller=ingestion.catalog.settings.service_id, body=event.model_dump()), 400, "validation_error")
    with pytest.raises(DeviceCatalogRequestError) as missing:
        ingestion.heartbeat(observation("unknown", timestamp(clock())))
    assert missing.value.status == 404
    with pytest.raises(DeviceCatalogRequestError) as wrong_instance:
        ingestion.heartbeat(event.model_copy(update={"connector_instance_id": "different-instance"}))
    assert wrong_instance.value.status == 400

    received = ingestion.heartbeat(event)
    assert received.last_seen_at == timestamp(clock())
    clock.advance(11)
    assert connector.get_device(body.device_id).status == "stale"
    assert ingestion.heartbeat(event).last_seen_at == received.last_seen_at
    clock.advance(10)
    assert connector.list_devices(status="offline").count == 1
    recovered = ingestion.heartbeat(observation(body.device_id, timestamp(clock())))
    assert recovered.status == "online" and recovered.last_seen_at == timestamp(clock())
    clock.advance(1)
    report = DeviceStatusUpdate(
        schema_version=1, status_event_id="evt_" + str(uuid4()), device_id=body.device_id,
        status="maintenance", reason="local_maintenance", observed_at=timestamp(clock()),
    )
    with pytest.raises(DeviceCatalogRequestError) as forbidden:
        connector.set_status(report)
    assert forbidden.value.status == 403
    held = ingestion.set_status(report)
    assert held.status == "maintenance" and held.last_seen_at == recovered.last_seen_at
    clock.advance(1)
    assert ingestion.heartbeat(observation(body.device_id, timestamp(clock()))).status == "maintenance"


def test_failed_snapshot_write_preserves_state_and_health_recovers(
    live_device, service_url, make_caller, registration, monkeypatch,
):
    url, app = live_device
    connector = make_caller(service_url, "device-connector")
    body = registration(connector.catalog.settings.service_id)
    initial = connector.register(body, idempotency_key="register-one")
    prior = app.store.path.read_bytes()
    change = body.model_copy(update={"display_name": "New display name"})

    def fail_replace(*args):
        raise OSError("private path must not be exposed")

    with monkeypatch.context() as patch:
        patch.setattr("services.device_catalog.store.os.replace", fail_replace)
        failed = post(url, change, key="register-update")
        error_is(failed, 503, "dependency_unavailable")
        assert "private path" not in failed.text
        assert app.store.path.read_bytes() == prior
        assert connector.get_device(body.device_id) == initial
        failed_health = request(url, "GET", "/health")
        assert failed_health.status_code == 503
        assert failed_health.json()["dependencies"]["snapshot"] == "unavailable"

    retry = post(url, change, key="register-update")
    assert retry.status_code == 200 and retry.json()["config_version"] == 2
    assert request(url, "GET", "/health").json()["status"] == "healthy"


def test_last_known_good_caller_and_config_are_bounded(live_device, service_url, make_caller, registration, monkeypatch):
    url, app = live_device
    now = [1000.0]
    app.catalog.cache.clock = lambda: now[0]
    app.catalog.cache.entries["global"].saved_at = now[0]
    connector = make_caller(service_url, "device-connector")
    body = registration(connector.catalog.settings.service_id)
    assert post(url, body).status_code == 201
    cold = make_caller(service_url, "device-connector")

    def fail_catalog(*args):
        raise CatalogUnavailable("simulated network error")

    with monkeypatch.context() as patch:
        patch.setattr(app.catalog, "_request", fail_catalog)
        now[0] += 30
        assert post(url, body, key="register-again").status_code == 200
        assert request(url, "GET", "/health").json()["status"] == "degraded"
        app.refresh_service()
        error_is(post(url, registration(cold.catalog.settings.service_id)), 503, "dependency_unavailable")
        now[0] += 270
        app.refresh_service()
        assert request(url, "GET", "/health").status_code == 503
        error_is(request(url, "GET", "/api/v1/devices"), 503, "dependency_unavailable")
    app.refresh_service()
    assert request(url, "GET", "/health").json()["status"] == "healthy"


def test_device_client_requires_discovery_and_checks_returned_identity(
    live_device, service_url, make_caller, monkeypatch, registration,
):
    _, app = live_device
    connector = make_caller(service_url, "device-connector")
    client = make_caller(service_url, "dashboard")
    record = connector.register(registration(connector.catalog.settings.service_id), idempotency_key="register-one")
    monkeypatch.setattr(app.store, "get", lambda _id: record)
    with pytest.raises(DeviceCatalogUnavailable, match="different device ID"):
        client.get_device("other-device")

    monkeypatch.setattr(client.catalog, "discover", lambda _name: [])
    with pytest.raises(DeviceCatalogUnavailable, match="No healthy Device Catalog"):
        client.get_device(record.device_id)

    with pytest.raises(ValueError):
        client.get_device("bad/id")
