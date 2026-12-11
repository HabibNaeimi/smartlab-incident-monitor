import copy

import pytest
from pydantic import ValidationError

from common.models.service_catalog import (
    GlobalPlatformConfig, ServiceHeartbeatRequest, ServiceRegistration, ServiceStatusRequest,
)


@pytest.mark.parametrize(("field", "value"), [
    ("schema_version", True), ("schema_version", "1"), ("schema_version", 2),
    ("service_id", "svc_123"), ("service_id", "svc_ffffffff-ffff-1fff-8fff-ffffffffffff"),
    ("service_name", "Service_Catalog"), ("service_name", "service--catalog"),
    ("instance_id", "-bad"), ("instance_id", "bad/one"), ("instance_id", "x" * 64),
    ("base_url", "http://user:password@dashboard:8090"),
    ("base_url", "http://dashboard:8090/"), ("base_url", " http://dashboard:8090"),
    ("base_url", "http://dashboard:8090?token=secret"), ("base_url", "ftp://dashboard:8090"),
    ("health_url", "http://somewhere-else/health"),
    ("version", "1.0"), ("version", "01.0.0"), ("version", "1.0.0-01"),
    ("capabilities", ["read", "read"]), ("capabilities", ["execute-anything"]),
    ("capabilities", "read"), ("INFLUXDB_TOKEN", "must-not-be-accepted"),
])
def test_registration_rejects_invalid_wire_values(registration, field, value):
    data = registration().model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        ServiceRegistration.model_validate(data)


@pytest.mark.parametrize("version", ["0.1.0", "1.0.0-rc.1", "1.2.3+build.001", "1.2.3-0.alpha+linux"])
def test_semantic_versions(registration, version):
    assert registration(version=version).version == version


@pytest.mark.parametrize("value", ["2026-11-21T01:02:03", "2026-11-21T01:02:03+00:00",
                                   "2026-11-21T01:02Z", "2026-13-21T01:02:03Z", 123])
def test_sender_timestamp_requires_complete_utc_string(value):
    with pytest.raises(ValidationError):
        ServiceHeartbeatRequest(schema_version=1, status="healthy", observed_at=value)


@pytest.mark.parametrize("status", ["starting", "stopping", "unavailable", "online"])
def test_heartbeat_accepts_only_ready_states(status):
    with pytest.raises(ValidationError):
        ServiceHeartbeatRequest(schema_version=1, status=status, observed_at="2026-11-21T01:02:03Z")


def test_status_requires_reason_and_rejects_extra_fields():
    with pytest.raises(ValidationError):
        ServiceStatusRequest(schema_version=1, status="stopping", observed_at="2026-11-21T01:02:03Z")
    with pytest.raises(ValidationError):
        ServiceHeartbeatRequest(schema_version=1, status="healthy", observed_at="2026-11-21T01:02:03Z", reason="extra")
    with pytest.raises(ValidationError):
        ServiceStatusRequest(schema_version=1, status="stopping", reason="   ", observed_at="2026-11-21T01:02:03Z")


@pytest.mark.parametrize(("path", "value"), [
    (("schema_version",), True), (("config_version",), 0), (("site_id",), "unknown"),
    (("mqtt", "port"), True), (("mqtt", "port"), 0), (("mqtt", "port"), "1883"),
    (("mqtt", "host"), "mqtt://mosquitto"), (("mqtt", "host"), "broker/secret"),
    (("mqtt", "topic_root"), "smartlab/#"), (("mqtt", "clean_session"), 1),
    (("mqtt", "tls_enabled"), 0), (("mqtt", "token"), "secret"),
    (("service_heartbeat", "interval_s"), 0), (("service_heartbeat", "stale_after_s"), 30),
    (("discovery_cache", "max_stale_s"), 29), (("discovery_cache", "ttl_s"), "30"),
    (("secret",), "must-not-be-accepted"),
])
def test_global_configuration_is_complete_and_strict(global_data, path, value):
    data = copy.deepcopy(global_data)
    parent = data
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(ValidationError):
        GlobalPlatformConfig.model_validate(data)


@pytest.mark.parametrize("field", ["schema_version", "config_version", "site_id", "mqtt", "service_heartbeat", "discovery_cache"])
def test_partial_global_configuration_is_rejected(global_data, field):
    del global_data[field]
    with pytest.raises(ValidationError):
        GlobalPlatformConfig.model_validate(global_data)
