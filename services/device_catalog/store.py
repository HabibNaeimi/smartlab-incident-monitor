"""Resolve device settings and commit each catalog change in one snapshot."""

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock

from pydantic import Field, field_validator, model_validator

from common.models.device_catalog import (
    DeviceConfig, DeviceRecord, DeviceRegistration, DeviceStatusUpdate, DeviceTopics, Heartbeat,
)
from common.models.validation import (
    INSTANCE_ID_PATTERN, StrictModel, timestamp, utc_now, validate_idempotency_key,
    validate_timestamp, validate_uuid_id,
)
from common.rest.server import APIError


PROTECTED_STATUSES = {"safe_mode", "isolated", "maintenance"}


class DeviceState(StrictModel):
    config: DeviceConfig
    owner_instance_id: str = Field(max_length=63, pattern=INSTANCE_ID_PATTERN)
    registered_at: str
    updated_at: str
    last_seen_at: str | None = None
    heartbeat: Heartbeat | None = None
    reported_status: DeviceStatusUpdate | None = None
    seen_event_ids: set[str] = Field(default_factory=set)

    @field_validator("registered_at", "updated_at", "last_seen_at")
    @classmethod
    def check_timestamps(cls, value):
        return validate_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def check_observations(self):
        if (self.heartbeat is None) != (self.last_seen_at is None):
            raise ValueError("A heartbeat and its receipt time must be stored together")
        for event_id in self.seen_event_ids:
            validate_uuid_id(event_id, "evt")
        if self.heartbeat is not None:
            if (self.heartbeat.device_id != self.config.device_id
                    or self.heartbeat.heartbeat_id not in self.seen_event_ids
                    or self.heartbeat.connector_instance_id not in {None, self.owner_instance_id}):
                raise ValueError("Stored heartbeat identity mismatch")
        if self.reported_status is not None:
            if (self.reported_status.device_id != self.config.device_id
                    or self.reported_status.status_event_id not in self.seen_event_ids):
                raise ValueError("Stored status identity mismatch")
        return self


class RegistrationReceipt(StrictModel):
    request_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    response: DeviceRecord


class Snapshot(StrictModel):
    snapshot_version: int = Field(ge=1, le=1)
    devices: dict[str, DeviceState]
    registrations: dict[str, dict[str, RegistrationReceipt]]


@dataclass(frozen=True)
class RegistrationResult:
    record: DeviceRecord
    created: bool = False
    replayed: bool = False


def observation_time(event: Heartbeat | DeviceStatusUpdate):
    # Compare complete UTC timestamp precision, including fractions beyond microseconds.
    second, _, fraction = event.observed_at[:-1].partition(".")
    return second, fraction.rstrip("0")


def effective_status(state: DeviceState, now: datetime):
    heartbeat = state.heartbeat
    if heartbeat is None:
        return "offline"
    report = state.reported_status
    # Ties go to the explicit report. A newer heartbeat may recover shutdown or degradation.
    report_is_current = report is not None and (
        observation_time(report) >= observation_time(heartbeat)
    )
    if report_is_current and report.status == "offline":
        return "offline"
    age_s = (now - datetime.fromisoformat(state.last_seen_at)).total_seconds()
    stale_after_s = state.config.settings.heartbeat_policy.stale_after_s
    if age_s > 2 * stale_after_s:
        return "offline"
    if age_s > stale_after_s:
        return "stale"
    if report is not None and (report_is_current or report.status in PROTECTED_STATUSES):
        return report.status
    return "online"


class DeviceStore:
    def __init__(self, path: Path, *, site: str, root: str, clock=utc_now):
        self.path = path
        self.site = site
        self.root = root
        self.clock = clock
        self._lock = Lock()
        self.persistence_healthy = True
        if path.exists():
            self._state = self._load()
        else:
            self._commit(Snapshot(snapshot_version=1, devices={}, registrations={}))

    def _load(self):
        snapshot = Snapshot.model_validate_json(self.path.read_bytes())
        for device_id, state in snapshot.devices.items():
            if device_id != state.config.device_id:
                raise ValueError("Snapshot device identity mismatch")
            self._check_namespace(state.config)
        for caller, receipts in snapshot.registrations.items():
            validate_uuid_id(caller, "svc")
            for key, receipt in receipts.items():
                validate_idempotency_key(key)
                record = receipt.response
                if caller != record.managed_by_service_id or record.device_id not in snapshot.devices:
                    raise ValueError("Snapshot registration receipt identity mismatch")
                self._check_namespace(record)
        return snapshot

    def _check_namespace(self, config: DeviceConfig):
        expected = DeviceTopics.for_device(config.device_id, root=self.root, site=self.site)
        if config.settings.site_id != self.site or config.topics != expected:
            raise ValueError("Snapshot topics do not match global platform configuration")

    def _commit(self, snapshot: Snapshot):
        """Hold the store lock during writes and publish memory after atomic replacement."""
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                file.write(snapshot.model_dump_json())
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except OSError:
            self.persistence_healthy = False
            raise APIError(503, "dependency_unavailable", "Device snapshot could not be saved") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass  # Preserve the save error and the prior committed state.
        self._state = snapshot
        self.persistence_healthy = True

    def _get(self, device_id: str):
        state = self._state.devices.get(device_id)
        if state is None:
            raise APIError(404, "not_found", "Device not found")
        return state

    def owner(self, device_id: str) -> tuple[str, str] | None:
        with self._lock:
            state = self._state.devices.get(device_id)
            if state is None:
                return None
            return state.config.managed_by_service_id, state.owner_instance_id

    def _record(self, state: DeviceState, now: datetime):
        return DeviceRecord(
            **state.config.model_dump(), status=effective_status(state, now),
            last_seen_at=state.last_seen_at, registered_at=state.registered_at,
            updated_at=state.updated_at,
        )

    def get(self, device_id: str) -> DeviceRecord:
        with self._lock:
            return self._record(self._get(device_id), self.clock())

    def config(self, device_id: str) -> DeviceConfig:
        with self._lock:
            return self._get(device_id).config.model_copy(deep=True)

    def list(self) -> list[DeviceRecord]:
        with self._lock:
            now = self.clock()
            return [self._record(self._state.devices[key], now) for key in sorted(self._state.devices)]

    def _resolve_config(self, body: DeviceRegistration) -> DeviceConfig:
        requested = body.requested_settings
        if requested.site_id != self.site:
            raise APIError(400, "validation_error", "Device site does not match the platform site")
        canonical = DeviceTopics.for_device(body.device_id, root=self.root, site=self.site)
        if requested.requested_topics is not None and requested.requested_topics != canonical:
            raise APIError(400, "validation_error", "Requested topics must match the canonical device topics")
        return DeviceConfig(
            **body.model_dump(exclude={"requested_settings"}),
            settings=requested.model_dump(exclude={"requested_topics"}),
            topics=canonical, config_version=1,
        )

    def register(
        self, body: DeviceRegistration, key: str, owner_instance_id: str, *,
        released_owner_id: str | None = None,
    ) -> RegistrationResult:
        config = self._resolve_config(body)
        fingerprint = sha256(body.model_dump_json().encode("utf-8")).hexdigest()
        caller = body.managed_by_service_id
        with self._lock:
            receipts = self._state.registrations.get(caller, {})
            receipt = receipts.get(key)
            if receipt is not None:
                if receipt.request_hash != fingerprint:
                    raise APIError(409, "idempotency_conflict", "Key was used with different registration content")
                return RegistrationResult(receipt.response.model_copy(deep=True), replayed=True)

            now = self.clock()
            now_text = timestamp(now)
            old = self._state.devices.get(body.device_id)
            if old is None:
                state = DeviceState(
                    config=config, owner_instance_id=owner_instance_id,
                    registered_at=now_text, updated_at=now_text,
                )
            else:
                if old.config.device_type != body.device_type:
                    raise APIError(409, "resource_conflict", "Device ID already has a different type")
                if (old.owner_instance_id != owner_instance_id
                        or old.config.managed_by_service_id not in {caller, released_owner_id}):
                    raise APIError(409, "resource_conflict", "Device ID is owned by a different managing service")
                config.config_version = old.config.config_version
                state = old
                if config != old.config:
                    config.config_version += 1
                    state = old.model_copy(update={"config": config, "updated_at": now_text})

            response = self._record(state, now)
            receipt = RegistrationReceipt(request_hash=fingerprint, response=response)
            devices = {**self._state.devices, body.device_id: state}
            registrations = {**self._state.registrations, caller: {**receipts, key: receipt}}
            self._commit(self._state.model_copy(update={"devices": devices, "registrations": registrations}))
            return RegistrationResult(response.model_copy(deep=True), created=old is None)

    def _save_observation(self, state: DeviceState, event_id: str, now: datetime, **changes) -> DeviceRecord:
        device_id = state.config.device_id
        updated = state.model_copy(update={
            **changes, "seen_event_ids": state.seen_event_ids | {event_id}, "updated_at": timestamp(now),
        })
        devices = {**self._state.devices, device_id: updated}
        self._commit(self._state.model_copy(update={"devices": devices}))
        return self._record(updated, now)

    def heartbeat(self, body: Heartbeat) -> DeviceRecord:
        with self._lock:
            state = self._get(body.device_id)
            if body.connector_instance_id not in {None, state.owner_instance_id}:
                raise APIError(400, "validation_error", "Heartbeat connector instance does not manage this device")
            now = self.clock()
            if body.heartbeat_id in state.seen_event_ids:
                return self._record(state, now)
            observed_at = observation_time(body)
            previous = state.heartbeat
            if previous is not None:
                previous_at = observation_time(previous)
                newer_sequence = (
                    body.sequence is not None and previous.sequence is not None
                    and body.sequence > previous.sequence
                )
                if observed_at < previous_at or (observed_at == previous_at and not newer_sequence):
                    return self._record(state, now)
            report = state.reported_status
            if report is not None and report.status == "offline":
                if observed_at <= observation_time(report):
                    return self._record(state, now)
            return self._save_observation(
                state, body.heartbeat_id, now,
                heartbeat=body.model_copy(deep=True), last_seen_at=timestamp(now),
            )

    def set_status(self, body: DeviceStatusUpdate) -> DeviceRecord:
        with self._lock:
            state = self._get(body.device_id)
            now = self.clock()
            previous = state.reported_status
            if body.status_event_id in state.seen_event_ids:
                return self._record(state, now)
            if previous is not None:
                if observation_time(body) <= observation_time(previous):
                    return self._record(state, now)
            return self._save_observation(
                state, body.status_event_id, now, reported_status=body.model_copy(deep=True),
            )
