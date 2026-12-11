"""A short-lived diagnostic client that demonstrates the F03 workflow.

Run in the catalog container: python -m scripts.f03_smoke
The record intentionally expires after this short-lived probe stops heartbeating.
"""

import argparse

from common.clients.service_catalog.client import CatalogClient
from common.config import load_config
from common.models.service_catalog import ServiceHeartbeatRequest, ServiceRegistration
from common.models.validation import timestamp, utc_now


def main():
    parser = argparse.ArgumentParser(description="Check Service Catalog over real HTTP")
    parser.add_argument("--catalog-url", default="http://service-catalog:8081")
    args = parser.parse_args()

    # 1. Load this process's identity and catalog address.
    settings = load_config({
        "SERVICE_NAME": "f03-probe", "INSTANCE_ID": "f03-probe-01",
        "BASE_URL": "http://f03-probe:8099",
        "SERVICE_CATALOG_URL": args.catalog_url,
    })
    client = CatalogClient(settings)

    # 2. Register as starting; a repeat finds the same record by service ID.
    body = ServiceRegistration(
        schema_version=1, service_id=settings.service_id,
        service_name=settings.bootstrap.service_name, instance_id=settings.bootstrap.instance_id,
        base_url=settings.bootstrap.base_url, health_url=settings.bootstrap.base_url + "/health",
        version="0.1.0", capabilities=[],
    )
    registered = client.register(body)
    assert registered.status == "starting"
    assert client.register(body) == registered

    # 3. Obtain the complete non-secret platform configuration.
    config = client.global_config()

    # 4. Report readiness using the same process ID.
    healthy = client.heartbeat(ServiceHeartbeatRequest(
        schema_version=1, status="healthy", observed_at=timestamp(utc_now())))
    assert client.register(body) == healthy

    # 5. Discover this now-healthy instance by its logical service name.
    assert settings.service_id in [record.service_id for record in client.discover("f03-probe")]
    print(f"service_id={settings.service_id}")
    print(f"global_config_version={config.config_version}")
    print("registration, current-record retry, global config, heartbeat and discovery: passed")


if __name__ == "__main__":
    main()
