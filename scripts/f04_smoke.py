"""Exercise both catalogs with test callers on the same Compose network."""

import argparse
import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from common.clients.device_catalog.client import DeviceCatalogClient
from common.clients.service_catalog.client import CatalogClient, CatalogRequestError, CatalogUnavailable
from common.config import AppConfig, ServiceBootstrap, ServiceSecrets, load_config
from common.models.device_catalog import DeviceRegistration, DeviceTopics, Heartbeat
from common.models.service_catalog import ServiceRegistration, ServiceStatusRequest
from common.models.validation import timestamp, utc_now


FIXTURES = Path(__file__).resolve().parents[1] / "services/device_catalog/config/registration_fixtures.json"
DEVICE_PREFIX = "f04-smoke-"


@contextmanager
def test_caller(catalog_url, name):
    """Use a starting service record for each short-lived diagnostic caller."""
    instance_id = DEVICE_PREFIX + name
    # Construct a diagnostic identity with no credentials or real Ingestion settings.
    bootstrap = ServiceBootstrap(name, instance_id, "http://127.0.0.1:8099", catalog_url)
    settings = AppConfig(bootstrap, "svc_" + str(uuid4()), ServiceSecrets())
    catalog = CatalogClient(settings)
    catalog.register(ServiceRegistration(
        schema_version=1, service_id=settings.service_id, service_name=name, instance_id=instance_id,
        base_url=bootstrap.base_url, health_url=bootstrap.base_url + "/health",
        version="0.1.0", capabilities=[],
    ))
    try:
        yield DeviceCatalogClient(catalog)
    finally:
        try:
            catalog.status(ServiceStatusRequest(
                schema_version=1, status="stopping", reason="smoke_test_completed",
                observed_at=timestamp(utc_now()),
            ))
        except (CatalogUnavailable, CatalogRequestError):
            print(f"Test caller {name} will expire through Service Catalog", file=sys.stderr)


def wait_for_status(client, device_id, status, timeout_s):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        record = client.get_device(device_id)
        if record.status == status:
            return record
        time.sleep(0.25)
    raise RuntimeError(f"Device {device_id} did not become {status}")


def device_registration(fixture, connector, site):
    return DeviceRegistration.model_validate({
        **fixture,
        "device_id": DEVICE_PREFIX + fixture["device_id"],
        "managed_by_service_id": connector.catalog.settings.service_id,
        "requested_settings": {**fixture["requested_settings"], "site_id": site},
    })


def exercise(catalog, provider):
    platform = catalog.global_config()
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    with test_caller(catalog.settings.bootstrap.service_catalog_url, "device-connector") as connector:
        device_ids = []
        for fixture in fixtures:
            body = device_registration(fixture, connector, platform.site_id)
            key = "register-" + body.device_id
            record = connector.register(body, idempotency_key=key)
            assert connector.register(body, idempotency_key=key) == record
            config = connector.get_config(body.device_id)
            assert config.topics == DeviceTopics.for_device(
                body.device_id, root=platform.mqtt.topic_root, site=platform.site_id,
            )
            actions = connector.get_actions(body.device_id)
            assert actions.items == body.allowed_actions and actions.config_version == config.config_version
            assert connector.get_device(body.device_id).capabilities == body.capabilities
            device_ids.append(body.device_id)

        page = connector.list_devices(managed_by_service_id=connector.catalog.settings.service_id)
        assert page.count == 4 and [record.device_id for record in page.items] == sorted(device_ids)

        temperature_id = DEVICE_PREFIX + "temp-lab-a-01"
        config = connector.get_config(temperature_id)
        stale_after_s = config.settings.heartbeat_policy.stale_after_s
        assert stale_after_s <= 30, "Run this bounded demonstration on the tracked smoke fixtures."

        with test_caller(catalog.settings.bootstrap.service_catalog_url, "ingestion") as ingestion:
            def send_heartbeat():
                return ingestion.heartbeat(Heartbeat(
                    schema_version=1, device_id=temperature_id, heartbeat_id="evt_" + str(uuid4()),
                    observed_at=timestamp(utc_now()),
                    connector_instance_id=connector.catalog.settings.bootstrap.instance_id,
                ))

            online = send_heartbeat()
            assert online.status == "online" and online.last_seen_at
            assert wait_for_status(connector, temperature_id, "stale", stale_after_s + 4).last_seen_at == online.last_seen_at
            assert wait_for_status(connector, temperature_id, "offline", stale_after_s + 4).last_seen_at == online.last_seen_at
            recovered = send_heartbeat()
            assert recovered.status == "online" and recovered.last_seen_at > online.last_seen_at

        return {
            "device_catalog_service_id": provider.service_id,
            "temperature_status_checks": ["online", "stale", "offline", "online"],
            "records": [
                {
                    "config": connector.get_config(device_id).model_dump(),
                    "registered_at": connector.get_device(device_id).registered_at,
                    "last_seen_at": connector.get_device(device_id).last_seen_at,
                }
                for device_id in sorted(device_ids)
            ],
        }


def verify_persisted(catalog, provider, receipt):
    assert provider.service_id != receipt["device_catalog_service_id"], "Device Catalog still has the original process ID"
    client = DeviceCatalogClient(catalog)
    assert len(receipt["records"]) == 4
    for result in receipt["records"]:
        config = result["config"]
        device_id = config["device_id"]
        assert device_id.startswith(DEVICE_PREFIX)
        record = client.get_device(device_id)
        assert client.get_config(device_id).model_dump() == config
        assert record.registered_at == result["registered_at"]
        assert record.last_seen_at == result["last_seen_at"]
    return {"device_catalog_service_id": provider.service_id, "persisted_devices_verified": 4}


def main():
    parser = argparse.ArgumentParser(description="Check discovery, registration, and device liveness over real HTTP.")
    parser.add_argument("--catalog-url", default="http://service-catalog:8081")
    parser.add_argument("--verify-persisted", action="store_true", help="Compare records after restart with JSON on stdin.")
    args = parser.parse_args()
    settings = load_config({
        "SERVICE_NAME": "f04-smoke", "INSTANCE_ID": "f04-smoke",
        "BASE_URL": "http://127.0.0.1:8099", "SERVICE_CATALOG_URL": args.catalog_url,
    })
    catalog = CatalogClient(settings)
    providers = catalog.discover("device-catalog")
    assert len(providers) == 1, "Expected one healthy Device Catalog from Service Catalog discovery"
    if args.verify_persisted:
        result = verify_persisted(catalog, providers[0], json.load(sys.stdin))
    else:
        result = exercise(catalog, providers[0])
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
