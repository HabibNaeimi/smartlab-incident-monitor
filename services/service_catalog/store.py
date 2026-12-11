"""Catalog state: lock, check the operation, save a snapshot, publish the change."""

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock

from pydantic import Field

from common.models.service_catalog import (
    ServiceHeartbeatRequest, ServiceRecord, ServiceRegistration, ServiceStatusRequest,
)
from common.models.validation import StrictModel, timestamp, utc_now
from common.rest.server import APIError

@dataclass
class RegistrationResult:
    record: ServiceRecord
    created: bool


class Snapshot(StrictModel):
    snapshot_version: int = Field(ge=2, le=2)
    records: dict[str, ServiceRecord]


class CatalogStore:
    def __init__(self, path: Path, stale_after_s: int, clock=utc_now):
        self.path = path
        self.stale_after_s = stale_after_s
        self.clock = clock
        self._lock = Lock()
        self._records = {}
        self.persistence_healthy = True
        if path.exists():
            self._load()

    def _load(self):
        # Invalid persisted state fails startup instead of erasing registrations.
        data = json.loads(self.path.read_text(encoding="utf-8"))
        # Version 1 also stored exact-replay history. Retain its service records.
        if isinstance(data, dict) and type(data.get("snapshot_version")) is int and data["snapshot_version"] == 1:
            if not isinstance(data.get("registrations"), list):
                raise ValueError("Invalid legacy snapshot")
            del data["registrations"]
            data["snapshot_version"] = 2
        state = Snapshot.model_validate(data)
        for service_id, record in state.records.items():
            if service_id != record.service_id:
                raise ValueError("Snapshot record identity mismatch")
        self._records = state.records

    def _save(self, records):
        """Called under the lock. Memory changes only after file replacement succeeds."""
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            snapshot = Snapshot(snapshot_version=2, records=records)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.path.parent, delete=False) as file:
                temporary = Path(file.name)
                file.write(snapshot.model_dump_json(indent=2))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except OSError:
            self.persistence_healthy = False
            raise APIError(503, "dependency_unavailable", "Catalog snapshot could not be saved") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._records = records
        self.persistence_healthy = True

    def _visible_record(self, record):
        result = record.model_copy(deep=True)
        age = (self.clock() - datetime.fromisoformat(record.last_seen_at)).total_seconds()
        if age >= self.stale_after_s:
            result.status = "unavailable"
            result.status_reason = "heartbeat_expired"
        return result

    def register(self, body: ServiceRegistration) -> RegistrationResult:
        with self._lock:
            old = self._records.get(body.service_id)
            if old is not None:
                server_fields = {"status", "registered_at", "last_seen_at", "status_reason"}
                if old.model_dump(exclude=server_fields) != body.model_dump():
                    raise APIError(409, "resource_conflict", "Service ID already has different registration content")
                # A repeat is a read: it never keeps a silent process alive.
                return RegistrationResult(record=self._visible_record(old), created=False)

            now = timestamp(self.clock())
            record = ServiceRecord(**body.model_dump(), status="starting", registered_at=now,
                                   last_seen_at=now, status_reason=None)
            records = dict(self._records)
            records[body.service_id] = record
            self._save(records)
            return RegistrationResult(record=record.model_copy(deep=True), created=True)

    def get(self, service_id: str) -> ServiceRecord:
        with self._lock:
            if service_id not in self._records:
                raise APIError(404, "not_found", "Service not found")
            return self._visible_record(self._records[service_id])

    def list(self) -> list[ServiceRecord]:
        with self._lock:
            return [self._visible_record(self._records[key]) for key in sorted(self._records)]

    def _record_receipt(self, service_id: str, status: str, reason: str | None):
        with self._lock:
            if service_id not in self._records:
                raise APIError(404, "not_found", "Service not found")
            record = self._records[service_id].model_copy(deep=True)
            record.status = status
            record.status_reason = reason
            record.last_seen_at = timestamp(self.clock())
            records = dict(self._records)
            records[service_id] = record
            self._save(records)
            return record.model_copy(deep=True)

    def heartbeat(self, service_id: str, body: ServiceHeartbeatRequest) -> ServiceRecord:
        return self._record_receipt(service_id, body.status, None)

    def set_status(self, service_id: str, body: ServiceStatusRequest) -> ServiceRecord:
        return self._record_receipt(service_id, body.status, body.reason)
