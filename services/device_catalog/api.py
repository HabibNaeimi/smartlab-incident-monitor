"""Device Catalog routes, caller checks, and service registration lifecycle."""

from threading import Lock

import cherrypy

from common.clients.service_catalog.client import CatalogClient, CatalogRequestError, CatalogUnavailable
from common.models.device_catalog import (
    DeviceActions, DeviceCollection, DeviceListQuery, DeviceRegistration, DeviceStatusUpdate,
    Heartbeat, validate_device_id,
)
from common.models.service_catalog import (
    HealthResponse, ServiceHeartbeatRequest, ServiceRegistration, ServiceStatusRequest,
)
from common.models.validation import timestamp, validate_idempotency_key, validate_uuid_id
from common.rest.server import APIError, NoQuery, json_endpoint, read_json, read_query
from services.device_catalog.store import DeviceStore


VERSION = "0.1.0"
INACTIVE_SERVICES = {"unavailable", "stopping"}


def check_path(device_id: str) -> None:
    try:
        validate_device_id(device_id)
    except ValueError:
        raise APIError(400, "validation_error", "Invalid device ID") from None


def read_idempotency_key() -> str:
    try:
        return validate_idempotency_key(cherrypy.request.headers.get("Idempotency-Key", ""))
    except ValueError:
        raise APIError(400, "validation_error", "Idempotency-Key must be 8–128 printable ASCII characters") from None


class DeviceCatalogAPI:
    def __init__(self, store: DeviceStore, catalog: CatalogClient, registration: ServiceRegistration):
        self.store = store
        self.catalog = catalog
        self.registration = registration
        self.announced = False
        self.stopping = False
        self.catalog_link_healthy = True
        self._lifecycle_lock = Lock()

    def dispatcher(self):
        routes = [
            ("GET", "/health", "health"),
            ("POST", "/api/v1/devices/register", "register_device"),
            ("PUT", "/api/v1/devices/{device_id}/heartbeat", "heartbeat"),
            ("PUT", "/api/v1/devices/{device_id}/status", "set_status"),
            ("GET", "/api/v1/devices", "list_devices"),
            ("GET", "/api/v1/devices/{device_id}/config", "get_config"),
            ("GET", "/api/v1/devices/{device_id}/actions", "get_actions"),
            ("GET", "/api/v1/devices/{device_id}", "get_device"),
        ]
        dispatcher = cherrypy.dispatch.RoutesDispatcher()
        for method, path, action in routes:
            dispatcher.connect(action, path, controller=self, action=action,
                               conditions={"method": [method]})
        return dispatcher

    def require_ready(self):
        if not self.announced or self.stopping:
            raise APIError(503, "not_ready", "Device Catalog is not ready")
        if self.catalog.configuration_status == "unavailable":
            raise APIError(503, "dependency_unavailable", "Global platform configuration is unavailable")

    def _service_record(self, service_id, *, live=False):
        try:
            record = self.catalog.get_service(service_id, live=live)
            if self.catalog.service_lookup_status(service_id) == "degraded":
                self.catalog_link_healthy = False
            return record
        except CatalogRequestError as error:
            if error.status == 404:
                return None
        except CatalogUnavailable:
            pass
        self.catalog_link_healthy = False
        raise APIError(503, "dependency_unavailable", "Service Catalog caller lookup is unavailable") from None

    def _caller(self, service_name, *, expected_id=None, live=False):
        service_id = cherrypy.request.headers.get("X-Service-ID", "")
        try:
            validate_uuid_id(service_id, "svc")
        except ValueError:
            raise APIError(403, "forbidden", "A registered caller identity is required") from None
        if expected_id is not None and service_id != expected_id:
            raise APIError(403, "forbidden", "Caller must match the managing service ID")
        record = self._service_record(service_id, live=live)
        if record is None or record.service_name != service_name or record.status in INACTIVE_SERVICES:
            raise APIError(403, "forbidden", "Caller is not an active instance of the permitted service")
        return record

    @json_endpoint
    def register_device(self, **params):
        self.require_ready()
        read_query(NoQuery)
        body = read_json(DeviceRegistration)
        key = read_idempotency_key()
        caller = self._caller("device-connector", expected_id=body.managed_by_service_id)
        released_owner = None
        owner = self.store.owner(body.device_id)
        if owner is not None and owner[0] != caller.service_id and owner[1] == caller.instance_id:
            # Handoffs use live evidence of both processes, never cached status.
            caller = self._caller("device-connector", expected_id=body.managed_by_service_id, live=True)
            previous = self._service_record(owner[0], live=True)
            if previous is None or previous.status in INACTIVE_SERVICES:
                released_owner = owner[0]

        result = self.store.register(body, key, caller.instance_id, released_owner_id=released_owner)
        cherrypy.response.status = 201 if result.created else 200
        if result.replayed:
            cherrypy.response.headers["Idempotent-Replay"] = "true"
        return result.record.model_dump()

    def _observation(self, device_id, model):
        self.require_ready()
        read_query(NoQuery)
        check_path(device_id)
        body = read_json(model)
        if body.device_id != device_id:
            raise APIError(400, "validation_error", "Path and body device IDs must match")
        self._caller("ingestion")
        return body

    @json_endpoint
    def heartbeat(self, device_id, **params):
        body = self._observation(device_id, Heartbeat)
        return self.store.heartbeat(body).model_dump()

    @json_endpoint
    def set_status(self, device_id, **params):
        body = self._observation(device_id, DeviceStatusUpdate)
        return self.store.set_status(body).model_dump()

    @json_endpoint
    def list_devices(self, **params):
        self.require_ready()
        query = read_query(DeviceListQuery)
        matches = [
            record for record in self.store.list()
            if (query.device_type is None or record.device_type == query.device_type)
            and (query.status is None or record.status == query.status)
            and (query.zone is None or record.settings.zone == query.zone)
            and (query.managed_by_service_id is None or record.managed_by_service_id == query.managed_by_service_id)
            and (query.command_capable is None or record.command_capable == query.command_capable)
        ]
        page = matches[query.offset:query.offset + query.limit]
        return DeviceCollection(items=page, count=len(page), limit=query.limit, offset=query.offset).model_dump()

    def _check_read(self, device_id):
        self.require_ready()
        read_query(NoQuery)
        check_path(device_id)

    @json_endpoint
    def get_device(self, device_id, **params):
        self._check_read(device_id)
        return self.store.get(device_id).model_dump()

    @json_endpoint
    def get_config(self, device_id, **params):
        self._check_read(device_id)
        return self.store.config(device_id).model_dump()

    @json_endpoint
    def get_actions(self, device_id, **params):
        self._check_read(device_id)
        config = self.store.config(device_id)
        return DeviceActions(
            device_id=device_id, items=config.allowed_actions,
            count=len(config.allowed_actions), config_version=config.config_version,
        ).model_dump()

    @json_endpoint
    def health(self, **params):
        read_query(NoQuery)
        snapshot = "healthy" if self.store.persistence_healthy else "unavailable"
        catalog = self.catalog.configuration_status
        if catalog == "healthy" and not self.catalog_link_healthy:
            catalog = "degraded"
        if self.stopping:
            status = "stopping"
        elif "unavailable" in {snapshot, catalog}:
            status = "unavailable"
        elif not self.announced:
            status = "starting"
        else:
            status = catalog
        cherrypy.response.status = 200 if status in {"healthy", "degraded"} else 503
        return HealthResponse(
            schema_version=1, service_name="device-catalog", service_id=self.registration.service_id,
            status=status, version=VERSION, checked_at=timestamp(self.store.clock()),
            dependencies={"snapshot": snapshot, "service_catalog": catalog},
        ).model_dump()

    def _publish_service_state(self, status):
        observed_at = timestamp(self.store.clock())
        if status in {"healthy", "degraded"}:
            self.catalog.heartbeat(ServiceHeartbeatRequest(
                schema_version=1, status=status, observed_at=observed_at,
            ))
        else:
            self.catalog.status(ServiceStatusRequest(
                schema_version=1, status=status, observed_at=observed_at,
                reason="snapshot_or_configuration_unavailable",
            ))

    def refresh_service(self):
        """Refresh global configuration and advertise the readiness of this process."""
        with self._lifecycle_lock:
            if self.stopping:
                return
            try:
                self.catalog.global_config()
                status = self.catalog.configuration_status
                if not self.store.persistence_healthy:
                    status = "unavailable"
                try:
                    self._publish_service_state(status)
                except CatalogRequestError as error:
                    if error.status != 404:
                        raise
                    # Reuse our process identity if Service Catalog lost its registration.
                    self.catalog.register(self.registration)
                    self._publish_service_state(status)
            except (CatalogUnavailable, CatalogRequestError):
                if self.catalog_link_healthy:
                    cherrypy.log("Device Catalog could not refresh its Service Catalog registration", severity=30)
                self.catalog_link_healthy = False
            else:
                self.catalog_link_healthy = True
                self.announced = self.announced or status in {"healthy", "degraded"}

    def stop(self):
        self.stopping = True
        # Serialize with an in-flight heartbeat so it cannot overwrite stopping.
        with self._lifecycle_lock:
            try:
                self.catalog.status(ServiceStatusRequest(
                    schema_version=1, status="stopping", reason="graceful_shutdown",
                    observed_at=timestamp(self.store.clock()),
                ))
            except (CatalogUnavailable, CatalogRequestError):
                cherrypy.log("Could not report Device Catalog shutdown to Service Catalog", severity=30)
