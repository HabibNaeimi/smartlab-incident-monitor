"""Catalog messages: plain fields first, then the checks for that message."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from common.models.validation import (
    CAPABILITY_PATTERN, INSTANCE_ID_PATTERN, SERVICE_NAME_PATTERN,
    timestamp, utc_now, validate_timestamp, validate_url, validate_uuid_id, validate_version,
)


ServiceStatus = Literal["starting", "healthy", "degraded", "unavailable", "stopping"]
DependencyStatus = Literal["healthy", "degraded", "unavailable"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContractModel(StrictModel):
    schema_version: int = Field(ge=1, le=1)


class ServiceRegistration(ContractModel):
    service_id: str
    service_name: str = Field(min_length=1, max_length=63, pattern=SERVICE_NAME_PATTERN)
    instance_id: str = Field(min_length=1, max_length=63, pattern=INSTANCE_ID_PATTERN)
    base_url: str
    health_url: str
    version: str = Field(max_length=100)
    capabilities: list[str]

    @field_validator("service_id")
    @classmethod
    def check_id(cls, value):
        return validate_uuid_id(value, "svc")

    @field_validator("base_url", "health_url")
    @classmethod
    def check_urls(cls, value):
        return validate_url(value)

    @field_validator("version")
    @classmethod
    def check_version(cls, value):
        return validate_version(value)

    @field_validator("capabilities")
    @classmethod
    def check_capabilities(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Capabilities must be unique")
        for value in values:
            if not 1 <= len(value) <= 64 or not re.fullmatch(CAPABILITY_PATTERN, value):
                raise ValueError("Invalid capability name")
        return values

    @model_validator(mode="after")
    def check_health_url(self):
        if self.health_url != self.base_url + "/health":
            raise ValueError("health_url must equal base_url + /health")
        return self


class ServiceRecord(ServiceRegistration):
    status: ServiceStatus
    registered_at: str
    last_seen_at: str
    status_reason: str | None = Field(max_length=300)

    @field_validator("registered_at", "last_seen_at")
    @classmethod
    def check_timestamps(cls, value):
        return validate_timestamp(value)


class ServiceHeartbeatRequest(ContractModel):
    status: Literal["healthy", "degraded"]
    observed_at: str

    @field_validator("observed_at")
    @classmethod
    def check_timestamp(cls, value):
        return validate_timestamp(value)


class ServiceStatusRequest(ContractModel):
    status: ServiceStatus
    reason: str = Field(min_length=1, max_length=300)
    observed_at: str

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value):
        if not value.strip():
            raise ValueError("Status reason must not be blank")
        return value

    @field_validator("observed_at")
    @classmethod
    def check_timestamp(cls, value):
        return validate_timestamp(value)


class MQTTConfig(StrictModel):
    host: str = Field(min_length=1, max_length=253,
                      pattern=r"^[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?$")
    port: int = Field(ge=1, le=65535)
    topic_root: Literal["smartlab"]
    keepalive_s: int = Field(ge=1, le=65535)
    clean_session: bool
    tls_enabled: bool

    @model_validator(mode="after")
    def check_demo_policy(self):
        if not self.clean_session or self.tls_enabled:
            raise ValueError("Version 1 uses clean sessions without TLS")
        return self


class ServiceHeartbeatConfig(StrictModel):
    interval_s: int = Field(gt=0)
    stale_after_s: int = Field(gt=0)

    @model_validator(mode="after")
    def check_intervals(self):
        if self.stale_after_s <= self.interval_s:
            raise ValueError("stale_after_s must exceed interval_s")
        return self


class DiscoveryCacheConfig(StrictModel):
    ttl_s: int = Field(gt=0)
    max_stale_s: int = Field(gt=0)

    @model_validator(mode="after")
    def check_intervals(self):
        if self.max_stale_s < self.ttl_s:
            raise ValueError("max_stale_s must be at least ttl_s")
        return self


class GlobalPlatformConfig(ContractModel):
    config_version: int = Field(ge=1)
    site_id: Literal["polito-smartlab"]
    mqtt: MQTTConfig
    service_heartbeat: ServiceHeartbeatConfig
    discovery_cache: DiscoveryCacheConfig


class HealthResponse(ContractModel):
    service_name: str = Field(min_length=1, max_length=63, pattern=SERVICE_NAME_PATTERN)
    service_id: str
    status: ServiceStatus
    version: str = Field(max_length=100)
    checked_at: str
    dependencies: dict[str, DependencyStatus]

    @field_validator("service_id")
    @classmethod
    def check_id(cls, value):
        return validate_uuid_id(value, "svc")

    @field_validator("version")
    @classmethod
    def check_version(cls, value):
        return validate_version(value)

    @field_validator("checked_at")
    @classmethod
    def check_timestamp(cls, value):
        return validate_timestamp(value)


class ServiceCollection(StrictModel):
    items: list[ServiceRecord]
    count: int = Field(ge=0)

    @model_validator(mode="after")
    def check_count(self):
        if self.count != len(self.items):
            raise ValueError("Collection count does not match items")
        return self
