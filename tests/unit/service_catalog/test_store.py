import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from common.models.service_catalog import ServiceHeartbeatRequest, ServiceStatusRequest
from common.models.validation import timestamp
from common.rest.server import APIError
from services.service_catalog.store import CatalogStore


def heartbeat(status="healthy"):
    return ServiceHeartbeatRequest(schema_version=1, status=status, observed_at="2020-01-01T00:00:00Z")


def test_registration_repeat_returns_current_record_without_refresh(store, registration, clock):
    body = registration()
    first = store.register(body)
    assert first.created and first.record.status == "starting"
    before = store.path.read_bytes()
    clock.advance(10)
    repeated = store.register(body)
    assert not repeated.created and repeated.record == first.record
    assert store.path.read_bytes() == before

    healthy = store.heartbeat(body.service_id, heartbeat())
    clock.advance(10)
    repeated = store.register(body)
    assert not repeated.created and repeated.record == healthy
    assert repeated.record.registered_at == first.record.registered_at
    assert repeated.record.last_seen_at != timestamp(clock())


@pytest.mark.parametrize(("field", "value"), [
    ("instance_id", "different"), ("service_name", "another-role"), ("version", "0.2.0"),
])
def test_registration_conflicts(store, registration, field, value):
    body = registration()
    store.register(body)
    changed = body.model_copy(update={field: value})
    with pytest.raises(APIError) as error:
        store.register(changed)
    assert error.value.status == 409 and error.value.code == "resource_conflict"
    assert getattr(store.get(body.service_id), field) == getattr(body, field)


def test_liveness_uses_server_time_and_repeat_registration_cannot_restore_it(store, registration, clock):
    body = registration()
    store.register(body)
    record = store.heartbeat(body.service_id, heartbeat())
    assert record.status == "healthy" and record.last_seen_at == timestamp(clock())
    clock.advance(89)
    assert store.get(body.service_id).status == "healthy"
    clock.advance(1)
    assert store.get(body.service_id).status == "unavailable"
    repeated = store.register(body)
    assert repeated.record.status == "unavailable"
    assert repeated.record.last_seen_at == record.last_seen_at
    recovered = store.heartbeat(body.service_id, heartbeat("degraded"))
    assert recovered.status == "degraded" and recovered.status_reason is None


def test_status_is_explicit_and_last_seen_is_server_receipt(store, registration, clock):
    body = registration()
    store.register(body)
    clock.advance(5)
    record = store.set_status(body.service_id, ServiceStatusRequest(
        schema_version=1, status="stopping", reason="graceful_shutdown", observed_at="2020-01-01T00:00:00Z"))
    assert (record.status, record.status_reason, record.last_seen_at) == ("stopping", "graceful_shutdown", timestamp(clock()))


def test_snapshot_restores_current_records_and_liveness(store, registration, clock):
    body = registration()
    store.register(body)
    healthy = store.heartbeat(body.service_id, heartbeat())
    state = json.loads(store.path.read_text())
    assert set(state) == {"snapshot_version", "records"} and state["snapshot_version"] == 2
    loaded = CatalogStore(store.path, stale_after_s=90, clock=clock)
    repeated = loaded.register(body)
    assert not repeated.created and repeated.record == healthy
    assert len(loaded.list()) == 1
    clock.advance(90)
    restarted = CatalogStore(store.path, stale_after_s=90, clock=clock)
    assert restarted.register(body).record.status == "unavailable"


def test_repeat_registration_does_not_need_a_snapshot_write(store, registration, monkeypatch):
    body = registration()
    first = store.register(body)

    def unavailable(*args):
        raise APIError(503, "dependency_unavailable", "Snapshot write unavailable")

    monkeypatch.setattr(store, "_save", unavailable)
    assert store.register(body).record == first.record
    with pytest.raises(APIError):
        store.register(registration())


def test_version_one_snapshot_keeps_current_record_and_drops_old_history(store, registration, clock):
    body = registration()
    first = store.register(body).record
    clock.advance(5)
    healthy = store.heartbeat(body.service_id, heartbeat())
    old = {
        "snapshot_version": 1,
        "records": {body.service_id: healthy.model_dump()},
        "registrations": [{"caller_id": body.service_id, "key": "old-retry-key",
                           "registration": body.model_dump(), "response": first.model_dump()}],
    }
    store.path.write_text(json.dumps(old))
    loaded = CatalogStore(store.path, stale_after_s=90, clock=clock)
    assert loaded.register(body).record == healthy
    loaded.heartbeat(body.service_id, heartbeat())
    saved = json.loads(store.path.read_text())
    assert set(saved) == {"snapshot_version", "records"} and saved["snapshot_version"] == 2


@pytest.mark.parametrize("legacy", [
    {"snapshot_version": True, "records": {}, "registrations": []},
    {"snapshot_version": 1, "records": {}, "registrations": "invalid"},
    {"snapshot_version": 1, "records": {}, "registrations": [], "unexpected": "value"},
])
def test_invalid_legacy_snapshot_fails_startup(tmp_path, legacy):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(legacy))
    with pytest.raises(ValueError):
        CatalogStore(path, stale_after_s=90)


def test_corrupt_snapshot_fails_startup(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text('{"snapshot_version": 2, "records":')
    with pytest.raises(ValueError):
        CatalogStore(path, stale_after_s=90)


def test_failed_atomic_replace_keeps_previous_memory_and_file(store, registration, monkeypatch):
    first = registration()
    store.register(first)
    before = store.path.read_bytes()
    with monkeypatch.context() as patch:
        def fail_replace(*args):
            raise OSError("simulated disk failure")
        patch.setattr("services.service_catalog.store.os.replace", fail_replace)
        with pytest.raises(APIError) as error:
            store.register(registration())
        assert error.value.status == 503
        assert not store.persistence_healthy
        assert len(store.list()) == 1
        assert store.path.read_bytes() == before
        assert list(store.path.parent.iterdir()) == [store.path]
    store.heartbeat(first.service_id, heartbeat())
    assert store.persistence_healthy


def test_parallel_mutations_are_not_lost(store, registration):
    bodies = [registration() for _ in range(8)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(store.register, bodies))
    loaded = CatalogStore(store.path, stale_after_s=90, clock=store.clock)
    assert [r.service_id for r in loaded.list()] == sorted(body.service_id for body in bodies)


def test_parallel_registration_of_one_id_creates_only_one_record(store, registration):
    body = registration()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(store.register, [body] * 8))
    assert sum(result.created for result in results) == 1
    assert all(result.record.service_id == body.service_id for result in results)
    assert len(store.list()) == 1


def test_returned_models_cannot_mutate_stored_lists(store, registration):
    body = registration()
    returned = store.register(body).record
    returned.capabilities.append("should_not_leak")
    returned.status = "stopping"
    assert store.get(body.service_id).capabilities == ["telemetry_view"]
    assert store.get(body.service_id).status == "starting"
