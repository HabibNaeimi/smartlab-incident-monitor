"""Catalog calls: request, validate, then update or fall back to a bounded cache."""

import time
from threading import Lock
from urllib.parse import quote

import requests
from pydantic import ValidationError

from common.clients.service_catalog.cache import CatalogCache, CatalogUnavailable
from common.config import AppConfig
from common.models.catalog import (
    GlobalPlatformConfig, ServiceCollection, ServiceHeartbeatRequest,
    ServiceRecord, ServiceRegistration, ServiceStatusRequest,
)
from common.models.validation import validate_service_name


MAX_RESPONSE_BYTES = 1024 * 1024


class CatalogRequestError(RuntimeError):
    def __init__(self, status: int):
        super().__init__(f"Service Catalog rejected the request (HTTP {status})")
        self.status = status


class CatalogClient:
    def __init__(self, settings: AppConfig, *, timeout_s=2, clock=time.monotonic):
        if not 0 < timeout_s <= 10:
            raise ValueError("timeout_s must be greater than 0 and at most 10")
        self.settings = settings
        self.timeout_s = timeout_s
        self.cache = CatalogCache(clock)
        self._lock = Lock()

    def _request(self, method, path, model, body=None):
        headers = {"Accept": "application/json", "X-Service-ID": self.settings.service_id}
        data = body.model_dump() if body is not None else None
        url = self.settings.bootstrap.service_catalog_url + path
        try:
            with requests.request(method, url, headers=headers, json=data,
                                  timeout=self.timeout_s, allow_redirects=False, stream=True) as response:
                if response.status_code >= 500:
                    raise CatalogUnavailable("Service Catalog is unavailable")
                if response.status_code not in {200, 201}:
                    raise CatalogRequestError(response.status_code)
                content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                if content_type != "application/json":
                    raise CatalogUnavailable("Service Catalog returned invalid content")
                chunks = []
                size = 0
                for chunk in response.iter_content(chunk_size=8192):
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise CatalogUnavailable("Service Catalog response is too large")
                    chunks.append(chunk)
                return model.model_validate_json(b"".join(chunks))
        except (requests.RequestException, ValidationError):
            raise CatalogUnavailable("Service Catalog request failed or returned invalid data") from None

    def _check_identity(self, record):
        bootstrap = self.settings.bootstrap
        if (record.service_id != self.settings.service_id
                or record.service_name != bootstrap.service_name
                or record.instance_id != bootstrap.instance_id
                or record.base_url != bootstrap.base_url):
            raise ValueError("Record must use this process's bootstrap identity")

    def _own_record(self, record):
        try:
            self._check_identity(record)
        except ValueError:
            raise CatalogUnavailable("Service Catalog returned a different process identity") from None
        return record

    def register(self, registration: ServiceRegistration) -> ServiceRecord:
        self._check_identity(registration)
        # Reusing the process ID makes a retry return the current record.
        record = self._request("POST", "/api/v1/services/register", ServiceRecord, registration)
        return self._own_record(record)

    def heartbeat(self, body: ServiceHeartbeatRequest) -> ServiceRecord:
        path = f"/api/v1/services/{self.settings.service_id}/heartbeat"
        return self._own_record(self._request("PUT", path, ServiceRecord, body))

    def status(self, body: ServiceStatusRequest) -> ServiceRecord:
        path = f"/api/v1/services/{self.settings.service_id}/status"
        return self._own_record(self._request("PUT", path, ServiceRecord, body))

    def global_config(self) -> GlobalPlatformConfig:
        with self._lock:
            cached = self.cache.fresh("global")
            if cached is not None:
                return cached
            try:
                config = self._request("GET", "/api/v1/config/global", GlobalPlatformConfig)
                previous = self.cache.entries.get("global")
                if previous is not None:
                    old = previous.value
                    if config.config_version < old.config_version:
                        raise CatalogUnavailable("Global configuration version went backwards")
                    if config.config_version == old.config_version and config != old:
                        raise CatalogUnavailable("Changed global configuration needs a new version")
            except CatalogUnavailable:
                return self.cache.fallback("global")
            self.cache.remember("global", config)
            self.cache.ttl_s = config.discovery_cache.ttl_s
            self.cache.max_stale_s = config.discovery_cache.max_stale_s
            return config

    def discover(self, service_name: str) -> list[ServiceRecord]:
        validate_service_name(service_name)
        key = "service:" + service_name
        path = "/api/v1/services/by-name/" + quote(service_name, safe="")
        with self._lock:
            cached = self.cache.fresh(key)
            if cached is not None:
                return cached
            try:
                collection = self._request("GET", path, ServiceCollection)
                for record in collection.items:
                    if record.service_name != service_name or record.status != "healthy":
                        raise CatalogUnavailable("Discovery returned a different identity or state")
            except CatalogUnavailable:
                return self.cache.fallback(key)
            self.cache.remember(key, collection.items)
            return collection.items

    @property
    def dependency_status(self):
        with self._lock:
            return self.cache.status
