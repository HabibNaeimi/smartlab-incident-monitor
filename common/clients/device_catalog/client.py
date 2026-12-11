"""Discover Device Catalog through service catalog, then call its typed REST API."""

from urllib.parse import urlencode

from common.clients.service_catalog.client import CatalogClient, CatalogRequestError, CatalogUnavailable
from common.models.device_catalog import (
    DeviceActions, DeviceCollection, DeviceConfig, DeviceListQuery, DeviceRecord, DeviceRegistration,
    DeviceStatusUpdate, Heartbeat, validate_device_id,
)
from common.models.validation import validate_idempotency_key
from common.rest.client import HTTPStatusError, TransportError, request_json, validate_timeout


class DeviceCatalogUnavailable(RuntimeError):
    """No Device Catalog provider or valid response could be used."""


class DeviceCatalogRequestError(RuntimeError):
    def __init__(self, status: int):
        super().__init__(f"Device Catalog rejected the request (HTTP {status})")
        self.status = status


class DeviceCatalogClient:
    def __init__(self, catalog: CatalogClient, *, timeout_s=2):
        self.catalog = catalog
        self.timeout_s = validate_timeout(timeout_s)

    def _request(self, method, path, model, *, body=None, headers=None):
        try:
            providers = self.catalog.discover("device-catalog")
        except (CatalogRequestError, CatalogUnavailable):
            raise DeviceCatalogUnavailable("Device Catalog discovery failed") from None
        if not providers:
            raise DeviceCatalogUnavailable("No healthy Device Catalog is registered")
        try:
            return request_json(
                method, providers[0].base_url + path, model,
                service_id=self.catalog.settings.service_id, timeout_s=self.timeout_s,
                body=body, headers=headers,
            )
        except HTTPStatusError as error:
            raise DeviceCatalogRequestError(error.status) from None
        except TransportError as error:
            raise DeviceCatalogUnavailable(f"Device Catalog {error}") from None

    def _device_request(self, method, device_id, model, *, suffix="", body=None):
        path = "/api/v1/devices/" + validate_device_id(device_id) + suffix
        result = self._request(method, path, model, body=body)
        if result.device_id != device_id:
            raise DeviceCatalogUnavailable("Device Catalog returned a different device ID")
        return result

    def register(self, body: DeviceRegistration, *, idempotency_key: str) -> DeviceRecord:
        validate_idempotency_key(idempotency_key)
        if body.managed_by_service_id != self.catalog.settings.service_id:
            raise ValueError("Registration must use this connector's service ID")
        record = self._request(
            "POST", "/api/v1/devices/register", DeviceRecord,
            body=body, headers={"Idempotency-Key": idempotency_key},
        )
        if (record.device_id != body.device_id or record.device_type != body.device_type
                or record.managed_by_service_id != body.managed_by_service_id):
            raise DeviceCatalogUnavailable("Device Catalog returned a different registration identity")
        return record

    def heartbeat(self, body: Heartbeat) -> DeviceRecord:
        return self._device_request("PUT", body.device_id, DeviceRecord, suffix="/heartbeat", body=body)

    def set_status(self, body: DeviceStatusUpdate) -> DeviceRecord:
        return self._device_request("PUT", body.device_id, DeviceRecord, suffix="/status", body=body)

    def get_device(self, device_id: str) -> DeviceRecord:
        return self._device_request("GET", device_id, DeviceRecord)

    def get_config(self, device_id: str) -> DeviceConfig:
        return self._device_request("GET", device_id, DeviceConfig, suffix="/config")

    def get_actions(self, device_id: str) -> DeviceActions:
        return self._device_request("GET", device_id, DeviceActions, suffix="/actions")

    def list_devices(self, **filters) -> DeviceCollection:
        query = DeviceListQuery.model_validate(filters)
        params = query.model_dump(exclude_none=True)
        if query.command_capable is not None:
            params["command_capable"] = str(query.command_capable).lower()
        return self._request("GET", "/api/v1/devices?" + urlencode(params), DeviceCollection)
