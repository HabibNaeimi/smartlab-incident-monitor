from uuid import uuid4

import pytest
from pydantic import ValidationError

from common.models.device_catalog import DeviceRegistration, DeviceStatusUpdate, Heartbeat


@pytest.mark.parametrize("device_id", ["", "/temp", "temp/1", "temp+", "temp#", "Temp", "temp-", "x" * 65])
def test_device_id_is_a_single_safe_topic_fragment(registration, device_id):
    with pytest.raises(ValidationError):
        registration(device_id=device_id)


@pytest.mark.parametrize("device_id", ["a", "a" * 64, "dev_" + str(uuid4())])
def test_topic_safe_human_and_generated_ids(registration, device_id):
    assert registration(device_id=device_id).device_id == device_id


@pytest.mark.parametrize("changes", [
    {"allowed_actions": ["set_safe_mode"], "command_capable": False},
    {"allowed_actions": [], "command_capable": True},
    {"allowed_actions": ["set_safe_mode"], "command_capable": True},
    {"allowed_actions": ["set_safe_mode", "set_safe_mode"], "capabilities": ["set_safe_mode"], "command_capable": True},
    {"allowed_actions": ["exec_anything"], "capabilities": ["exec_anything"], "command_capable": True},
    {"allowed_actions": ["notify_operator_only"], "capabilities": ["notify_operator_only"], "command_capable": True},
    {"capabilities": ["sense", "sense"]},
    {"capabilities": ["Sense"]},
    {"schema_version": True},
    {"command_capable": "false"},
    {"detector_profile_id": "bad/profile"},
    {"display_name": " "},
])
def test_registration_rejects_bad_actions_and_invalid_metadata(registration, changes):
    with pytest.raises(ValidationError):
        registration(**changes)


@pytest.mark.parametrize("invalid_setting", [
    {"telemetry_interval_s": True},
    {"heartbeat_policy": {"expected_interval_s": 5, "stale_after_s": 9}},
    {"heartbeat_policy": {"expected_interval_s": 5, "stale_after_s": 3601}},
    {"zone": "lab/1"},
])
def test_registration_rejects_invalid_settings(registration, invalid_setting):
    data = registration().model_dump()
    data["requested_settings"].update(invalid_setting)
    with pytest.raises(ValidationError):
        DeviceRegistration.model_validate(data)


def test_device_metric_names_are_unique(registration):
    data = registration().model_dump()
    metrics = data["requested_settings"]["metrics"]
    metrics.append(metrics[0])
    with pytest.raises(ValidationError):
        DeviceRegistration.model_validate(data)


@pytest.mark.parametrize("changes", [
    {"observed_at": "2026-12-10T12:00:00"},
    {"observed_at": "2026-12-10T12:00:00+00:00"},
    {"heartbeat_id": "evt_1234"},
    {"sequence": -1},
    {"sequence": True},
    {"connector_instance_id": "lab/+/#"},
    {"unknown": "rejected"},
])
def test_heartbeat_rejects_invalid_fields(changes):
    fields = {
        "schema_version": 1, "device_id": "temp-lab-a-01", "heartbeat_id": "evt_" + str(uuid4()),
        "observed_at": "2026-12-10T12:00:00Z",
    }
    with pytest.raises(ValidationError):
        Heartbeat.model_validate(fields | changes)


@pytest.mark.parametrize("changes", [
    {"reason": "User input text"},
    {"status": "quarantined"},
    {"observed_at": "2026-12-10T12:00:00"},
])
def test_status_update_rejects_invalid_fields(changes):
    fields = {
        "schema_version": 1, "device_id": "temp-lab-a-01", "status_event_id": "evt_" + str(uuid4()),
        "status": "online", "reason": "normal_operation", "observed_at": "2026-12-10T12:00:00Z",
    }
    with pytest.raises(ValidationError):
        DeviceStatusUpdate.model_validate(fields | changes)
