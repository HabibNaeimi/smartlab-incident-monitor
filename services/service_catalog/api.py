"""Named HTTP endpoints for registration, discovery, and configuration."""

import cherrypy
from pydantic import Field

from common.models.catalog import (
    GlobalPlatformConfig, HealthResponse, ServiceHeartbeatRequest,
    ServiceRegistration, ServiceStatus, ServiceStatusRequest, StrictModel,
)
from common.models.validation import (
    CAPABILITY_PATTERN, SERVICE_NAME_PATTERN, timestamp,
    validate_service_name, validate_uuid_id,
)
from common.rest.server import APIError, json_endpoint, read_json, read_query
from services.service_catalog.store import CatalogStore


VERSION = "0.1.0"


class NoQuery(StrictModel):
    """An endpoint that accepts no query parameters."""


class PaginationQuery(StrictModel):
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class ServicesQuery(PaginationQuery):
    service_name: str | None = Field(default=None, min_length=1, max_length=63,
                                     pattern=SERVICE_NAME_PATTERN)
    status: ServiceStatus | None = None
    capability: str | None = Field(default=None, min_length=1, max_length=64,
                                   pattern=CAPABILITY_PATTERN)


class ToolsQuery(PaginationQuery):
    tool_name: str | None = Field(default=None, min_length=1, max_length=64,
                                  pattern=CAPABILITY_PATTERN)
    service_name: str | None = Field(default=None, min_length=1, max_length=63,
                                     pattern=SERVICE_NAME_PATTERN)


def check_service_id(value: str) -> None:
    try:
        validate_uuid_id(value, "svc")
    except ValueError:
        raise APIError(400, "validation_error", "Invalid service ID") from None


def require_identity(service_id: str) -> None:
    if cherrypy.request.headers.get("X-Service-ID") != service_id:
        raise APIError(403, "forbidden", "Caller must match the service identity")


class CatalogAPI:
    def __init__(self, store: CatalogStore, config: GlobalPlatformConfig, registration: ServiceRegistration):
        self.store = store
        self.config = config
        self.registration = registration
        self.ready = False

    def dispatcher(self):
        routes = [
            ("GET", "/health", "health"),
            ("POST", "/api/v1/services/register", "register_service"),
            ("PUT", "/api/v1/services/{service_id}/heartbeat", "heartbeat_service"),
            ("PUT", "/api/v1/services/{service_id}/status", "set_service_status"),
            ("GET", "/api/v1/services", "list_services"),
            ("GET", "/api/v1/services/by-name/{service_name}", "discover_services"),
            ("GET", "/api/v1/services/{service_id}", "get_service"),
            ("GET", "/api/v1/config/global", "global_config"),
            ("GET", "/api/v1/tools", "tools"),
        ]
        dispatcher = cherrypy.dispatch.RoutesDispatcher()
        for method, path, action in routes:
            dispatcher.connect(action, path, controller=self, action=action,
                               conditions={"method": [method]})
        return dispatcher

    def require_ready(self):
        if not self.ready:
            raise APIError(503, "not_ready", "Service Catalog is starting or stopping")

    @json_endpoint
    def register_service(self, **params):
        self.require_ready()
        read_query(NoQuery)
        body = read_json(ServiceRegistration)
        require_identity(body.service_id)
        result = self.store.register(body)
        cherrypy.response.status = 201 if result.created else 200
        return result.record.model_dump()

    @json_endpoint
    def heartbeat_service(self, service_id, **params):
        self.require_ready()
        read_query(NoQuery)
        check_service_id(service_id)
        require_identity(service_id)
        body = read_json(ServiceHeartbeatRequest)
        return self.store.heartbeat(service_id, body).model_dump()

    @json_endpoint
    def set_service_status(self, service_id, **params):
        self.require_ready()
        read_query(NoQuery)
        check_service_id(service_id)
        require_identity(service_id)
        body = read_json(ServiceStatusRequest)
        return self.store.set_status(service_id, body).model_dump()

    @json_endpoint
    def get_service(self, service_id, **params):
        self.require_ready()
        read_query(NoQuery)
        check_service_id(service_id)
        return self.store.get(service_id).model_dump()

    @json_endpoint
    def list_services(self, **params):
        self.require_ready()
        query = read_query(ServicesQuery)
        records = self.store.list()
        if query.service_name is not None:
            records = [record for record in records if record.service_name == query.service_name]
        if query.status is not None:
            records = [record for record in records if record.status == query.status]
        if query.capability is not None:
            records = [record for record in records if query.capability in record.capabilities]
        page = records[query.offset:query.offset + query.limit]
        return {"items": [record.model_dump() for record in page], "count": len(page),
                "limit": query.limit, "offset": query.offset}

    @json_endpoint
    def discover_services(self, service_name, **params):
        self.require_ready()
        read_query(NoQuery)
        try:
            validate_service_name(service_name)
        except ValueError:
            raise APIError(400, "validation_error", "Invalid service name") from None
        records = [record for record in self.store.list()
                   if record.service_name == service_name and record.status == "healthy"]
        return {"items": [record.model_dump() for record in records], "count": len(records)}

    @json_endpoint
    def global_config(self, **params):
        self.require_ready()
        read_query(NoQuery)
        return self.config.model_dump()

    @json_endpoint
    def tools(self, **params):
        self.require_ready()
        query = read_query(ToolsQuery)
        # Add approved tools when their provider endpoints are implemented.
        return {"items": [], "count": 0, "limit": query.limit, "offset": query.offset}

    @json_endpoint
    def health(self, **params):
        read_query(NoQuery)
        if not self.store.persistence_healthy:
            status = "unavailable"
        else:
            status = "healthy" if self.ready else "starting"
        cherrypy.response.status = 200 if status == "healthy" else 503
        return HealthResponse(
            schema_version=1, service_name=self.registration.service_name,
            service_id=self.registration.service_id, status=status, version=VERSION,
            checked_at=timestamp(self.store.clock()),
            dependencies={"snapshot": "healthy" if self.store.persistence_healthy else "unavailable"},
        ).model_dump()

    def start(self):
        self.refresh_self()
        self.ready = True

    def refresh_self(self):
        try:
            self.store.heartbeat(self.registration.service_id, ServiceHeartbeatRequest(
                schema_version=1, status="healthy", observed_at=timestamp(self.store.clock())))
        except APIError:
            cherrypy.log("Service Catalog snapshot is unavailable", severity=40)

    def stop(self):
        self.ready = False
        try:
            self.store.set_status(self.registration.service_id, ServiceStatusRequest(
                schema_version=1, status="stopping", reason="graceful_shutdown",
                observed_at=timestamp(self.store.clock())))
        except APIError:
            cherrypy.log("Could not save Service Catalog shutdown status", severity=40)
