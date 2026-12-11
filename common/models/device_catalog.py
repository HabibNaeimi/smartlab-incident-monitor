"""Version 1 Device Catalog requests, responses, and device-event payloads."""

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from common.clients.mqtt import topics
from common.models.validation import (
    CAPABILITY_PATTERN, INSTANCE_ID_PATTERN, ContractModel, StrictModel,
    validate_timestamp, validate_uuid_id,
)


TOPIC_ID_PATTERN = r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$"
DeviceStatus = Literal["online", "offline", "stale", "degraded", "safe_mode", "isolated", "maintenance"]
DeviceAction = Literal["increase_monitoring", "set_safe_mode", "logical_isolation"]


def validate_device_id(value: str) -> str:
    if not re.fullmatch(TOPIC_ID_PATTERN, value):
        raise ValueError("Invalid device ID")
    return value


class MetricDefinition(StrictModel):
    metric: str = Field(max_length=64, pattern=CAPABILITY_PATTERN)
    unit: str = Field(max_length=32, pattern=CAPABILITY_PATTERN)
    value_type: Literal["number"]
    required: bool


class HeartbeatPolicy(StrictModel):
    expected_interval_s: int = Field(ge=1, le=300)
    stale_after_s: int = Field(ge=2, le=3600)

    @model_validator(mode="after")
    def check_stale_interval(self):
        if self.stale_after_s < 2 * self.expected_interval_s:
            raise ValueError("stale_after_s must be at least twice expected_interval_s")
        return self


class DeviceTopics(StrictModel):
    telemetry: str
    heartbeat: str
    status: str
    cmd: str
    ack: str

    @classmethod
    def for_device(cls, device_id: str, *, root: str, site: str):
        return cls(
            telemetry=topics.raw_telemetry(device_id, root=root, site=site),
            heartbeat=topics.raw_heartbeat(device_id, root=root, site=site),
            status=topics.raw_status(device_id, root=root, site=site),
            cmd=topics.device_cmd(device_id, root=root, site=site),
            ack=topics.device_ack(device_id, root=root, site=site),
        )


class DeviceSettings(StrictModel):
    site_id: str = Field(pattern=TOPIC_ID_PATTERN)
    zone: str = Field(pattern=TOPIC_ID_PATTERN)
    telemetry_interval_s: int = Field(ge=1, le=3600)
    heartbeat_policy: HeartbeatPolicy
    metrics: list[MetricDefinition] = Field(min_length=1, max_length=32)

    @field_validator("metrics")
    @classmethod
    def check_unique_metrics(cls, values):
        if len(values) != len({metric.metric for metric in values}):
            raise ValueError("Metric names must be unique")
        return values


class DeviceRequestedSettings(DeviceSettings):
    requested_topics: DeviceTopics | None = None


class DeviceMetadata(ContractModel):
    device_id: str = Field(pattern=TOPIC_ID_PATTERN)
    display_name: str = Field(min_length=1, max_length=100)
    device_type: str = Field(max_length=64, pattern=CAPABILITY_PATTERN)
    managed_by_service_id: str
    capabilities: list[str]
    command_capable: bool
    allowed_actions: list[DeviceAction]
    detector_profile_id: str = Field(max_length=64, pattern=CAPABILITY_PATTERN)

    @field_validator("display_name")
    @classmethod
    def check_display_name(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("Display name must contain printable text")
        return value

    @field_validator("managed_by_service_id")
    @classmethod
    def check_managing_service_id(cls, value):
        return validate_uuid_id(value, "svc")

    @field_validator("capabilities")
    @classmethod
    def check_capabilities(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Capabilities must be unique")
        for value in values:
            if len(value) > 64 or not re.fullmatch(CAPABILITY_PATTERN, value):
                raise ValueError("Invalid capability name")
        return values

    @field_validator("allowed_actions")
    @classmethod
    def check_unique_actions(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Allowed actions must be unique")
        return values

    @model_validator(mode="after")
    def check_command_capability(self):
        if self.command_capable != bool(self.allowed_actions):
            raise ValueError("Command capability must agree with the action whitelist")
        if not set(self.allowed_actions).issubset(self.capabilities):
            raise ValueError("Every allowed action must have a corresponding capability")
        return self


class DeviceRegistration(DeviceMetadata):
    requested_settings: DeviceRequestedSettings


class DeviceConfig(DeviceMetadata):
    settings: DeviceSettings
    topics: DeviceTopics
    config_version: int = Field(ge=1)

    @model_validator(mode="after")
    def check_topic_identity(self):
        root = self.topics.telemetry.split("/", 1)[0]
        if not re.fullmatch(TOPIC_ID_PATTERN, root):
            raise ValueError("Invalid topic root")
        expected = DeviceTopics.for_device(self.device_id, root=root, site=self.settings.site_id)
        if self.topics != expected:
            raise ValueError("Topics must agree with the device and site IDs")
        return self


class DeviceRecord(DeviceConfig):
    status: DeviceStatus
    last_seen_at: str | None
    registered_at: str
    updated_at: str

    @field_validator("last_seen_at", "registered_at", "updated_at")
    @classmethod
    def check_timestamps(cls, value):
        return validate_timestamp(value) if value is not None else None


class ObservedDeviceEvent(ContractModel):
    device_id: str = Field(pattern=TOPIC_ID_PATTERN)
    observed_at: str

    @field_validator("observed_at")
    @classmethod
    def check_observed_at(cls, value):
        return validate_timestamp(value)


class Heartbeat(ObservedDeviceEvent):
    heartbeat_id: str
    sequence: int | None = Field(default=None, ge=0)
    connector_instance_id: str | None = Field(default=None, max_length=63, pattern=INSTANCE_ID_PATTERN)

    @field_validator("heartbeat_id")
    @classmethod
    def check_heartbeat_id(cls, value):
        return validate_uuid_id(value, "evt")


class DeviceStatusUpdate(ObservedDeviceEvent):
    status_event_id: str
    status: DeviceStatus
    reason: str = Field(max_length=64, pattern=CAPABILITY_PATTERN)

    @field_validator("status_event_id")
    @classmethod
    def check_status_event_id(cls, value):
        return validate_uuid_id(value, "evt")


class DeviceListQuery(StrictModel):
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    device_type: str | None = Field(default=None, max_length=64, pattern=CAPABILITY_PATTERN)
    status: DeviceStatus | None = None
    zone: str | None = Field(default=None, pattern=TOPIC_ID_PATTERN)
    managed_by_service_id: str | None = None
    command_capable: bool | None = None

    @field_validator("managed_by_service_id")
    @classmethod
    def check_managing_service_id(cls, value):
        return validate_uuid_id(value, "svc") if value is not None else None

    @field_validator("command_capable", mode="before")
    @classmethod
    def parse_query_bool(cls, value):
        if value == "true":
            return True
        if value == "false":
            return False
        return value


class DeviceCollection(StrictModel):
    items: list[DeviceRecord]
    count: int = Field(ge=0)
    limit: int = Field(ge=1, le=500)
    offset: int = Field(ge=0)

    @model_validator(mode="after")
    def check_count(self):
        if self.count != len(self.items) or self.count > self.limit:
            raise ValueError("Collection count does not match the page")
        return self


class DeviceActions(StrictModel):
    device_id: str = Field(pattern=TOPIC_ID_PATTERN)
    items: list[DeviceAction]
    count: int = Field(ge=0)
    config_version: int = Field(ge=1)

    @model_validator(mode="after")
    def check_items(self):
        if self.count != len(self.items) or self.count != len(set(self.items)):
            raise ValueError("Action count must match the unique actions")
        return self
