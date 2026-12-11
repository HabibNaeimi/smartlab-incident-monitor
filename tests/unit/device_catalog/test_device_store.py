import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from common.models.device_catalog import DeviceStatusUpdate, Heartbeat
from common.models.validation import timestamp
from common.rest.server import APIError
from services.device_catalog.store import DeviceStore


@pytest.fixture
def store(tmp_path, clock):
    return DeviceStore(tmp_path / "device-catalog.json", site="polito-smartlab", root="smartlab", clock=clock)


def heartbeat(device_id, observed_at, **overrides):
    data = {
        "schema_version": 1, "device_id": device_id,
        "heartbeat_id": "evt_" + str(uuid4()), "observed_at": observed_at,
    }
    return Heartbeat.model_validate(data | overrides)


def status_update(device_id, observed_at, status, **overrides):
    data = {
        "schema_version": 1, "device_id": device_id, "status_event_id": "evt_" + str(uuid4()),
        "observed_at": observed_at, "reason": "operator_update", "status": status,
    }
    return DeviceStatusUpdate.model_validate(data | overrides)


def test_threshold_boundaries_and_server_receipt_time(store, registration, clock):
    body = registration()
    device_id = body.device_id
    original = store.register(body, "register-one", "connector-01").record
    assert original.status == "offline" and original.last_seen_at is None

    accepted = store.heartbeat(heartbeat(device_id, "2026-12-10T11:59:00Z"))
    assert accepted.last_seen_at == timestamp(clock())
    assert accepted.status == "online"
    clock.advance(10)
    assert store.get(device_id).status == "online"
    clock.advance(1)
    assert store.get(device_id).status == "stale"
    clock.advance(9)
    assert store.list()[0].status == "stale"
    clock.advance(1)
    assert store.get(device_id).status == "offline"
    assert store.get(device_id).updated_at == accepted.updated_at

    recovered = store.heartbeat(heartbeat(device_id, "2026-12-10T11:59:01Z"))
    assert (recovered.status, recovered.last_seen_at) == ("online", timestamp(clock()))


@pytest.mark.parametrize("status", ["safe_mode", "isolated", "maintenance"])
def test_heartbeat_and_recovery_preserve_protected_operation(store, registration, clock, status):
    device_id = store.register(registration(), "register-one", "connector-01").record.device_id
    first = store.heartbeat(heartbeat(device_id, timestamp(clock())))
    clock.advance(1)
    reported = store.set_status(status_update(device_id, timestamp(clock()), status))
    assert reported.status == status
    assert reported.last_seen_at == first.last_seen_at

    clock.advance(21)
    assert store.get(device_id).status == "offline"
    assert store.heartbeat(heartbeat(device_id, timestamp(clock()))).status == status
    clock.advance(1)
    assert store.set_status(status_update(device_id, timestamp(clock()), "online")).status == "online"


def test_shutdown_and_degraded_reports_recover_after_a_newer_heartbeat(store, registration, clock):
    device_id = store.register(registration(), "register-one", "connector-01").record.device_id
    initial = store.heartbeat(heartbeat(device_id, timestamp(clock())))
    clock.advance(2)
    shutdown = store.set_status(status_update(device_id, timestamp(clock()), "offline"))
    assert shutdown.status == "offline"
    delayed = store.heartbeat(heartbeat(device_id, "2026-12-10T12:00:01Z"))
    assert delayed.last_seen_at == initial.last_seen_at and delayed.status == "offline"
    clock.advance(1)
    recovered = store.heartbeat(heartbeat(device_id, timestamp(clock())))
    assert recovered.status == "online"
    clock.advance(1)
    assert store.set_status(status_update(device_id, timestamp(clock()), "degraded")).status == "degraded"
    clock.advance(1)
    assert store.heartbeat(heartbeat(device_id, timestamp(clock()))).status == "online"


def test_duplicate_older_observations_and_post_replay_survive_snapshot_reload(store, registration, clock):
    body = registration()
    device_id = body.device_id
    original = store.register(body, "register-one", "connector-01").record
    first_heartbeat = heartbeat(device_id, timestamp(clock()), sequence=200)
    store.heartbeat(first_heartbeat)
    clock.advance(1)
    last = store.heartbeat(heartbeat(device_id, timestamp(clock()), sequence=201))
    clock.advance(1)
    first_report = status_update(device_id, timestamp(clock()), "safe_mode")
    store.set_status(first_report)
    clock.advance(1)
    last_report = store.set_status(status_update(device_id, timestamp(clock()), "maintenance"))

    restored = DeviceStore(store.path, site=store.site, root=store.root, clock=clock)
    clock.advance(1)
    assert restored.get(device_id) == last_report
    assert restored.register(body, "register-one", "connector-01").record == original
    assert restored.heartbeat(first_heartbeat).last_seen_at == last.last_seen_at
    assert restored.heartbeat(heartbeat(device_id, first_heartbeat.observed_at)).last_seen_at == last.last_seen_at
    assert restored.set_status(first_report) == last_report
    assert restored.set_status(status_update(device_id, first_report.observed_at, "online")) == last_report
    assert restored.set_status(first_report.model_copy(update={"observed_at": timestamp(clock())})) == last_report


def test_registration_updates_are_serialized_for_the_same_device_and_key(store, registration):
    body = registration()
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(
            lambda _: store.register(body, "register-one", "connector-01"),
            range(8),
        ))
    assert sum(result.created for result in results) == 1
    assert sum(result.replayed for result in results) == 7
    assert store.get(body.device_id).config_version == 1


@pytest.mark.parametrize("failure", ["invalid_json", "wrong_map_key", "inconsistent_event"])
def test_snapshot_validation_fails_without_overwriting_bad_state(store, registration, clock, failure):
    device_id = store.register(registration(), "register-one", "connector-01").record.device_id
    store.heartbeat(heartbeat(device_id, timestamp(clock())))
    snapshot = json.loads(store.path.read_bytes())
    if failure == "invalid_json":
        broken = "{"
    elif failure == "wrong_map_key":
        snapshot["devices"]["different-device"] = snapshot["devices"].pop(device_id)
        broken = json.dumps(snapshot)
    else:
        snapshot["devices"][device_id]["seen_event_ids"] = []
        broken = json.dumps(snapshot)
    store.path.write_text(broken)

    with pytest.raises(ValueError):
        DeviceStore(store.path, site=store.site, root=store.root, clock=clock)
    assert store.path.read_text() == broken


def test_store_will_not_rebind_using_a_stale_ownership_precondition(store, registration):
    original = registration()
    store.register(original, "register-one", "connector")
    second = registration()
    store.register(second, "register-two", "connector", released_owner_id=original.managed_by_service_id)

    with pytest.raises(APIError) as error:
        store.register(registration(), "register-three", "connector", released_owner_id=original.managed_by_service_id)
    assert error.value.code == "resource_conflict"
    assert store.config(original.device_id).managed_by_service_id == second.managed_by_service_id


def test_event_order_preserves_submicrosecond_producer_times(store, registration, clock):
    device_id = store.register(registration(), "register-one", "connector-01").record.device_id
    initial = store.heartbeat(heartbeat(device_id, "2026-12-10T12:00:00.00000010Z"))
    clock.advance(1)
    newer = store.heartbeat(heartbeat(device_id, "2026-12-10T12:00:00.00000011Z"))
    assert newer.last_seen_at != initial.last_seen_at

    clock.advance(1)
    duplicate_time = store.heartbeat(heartbeat(device_id, "2026-12-10T12:00:00.000000110Z"))
    assert duplicate_time.last_seen_at == newer.last_seen_at
