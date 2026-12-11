"""Run from the repository root with python -m services.device_catalog.main."""

import argparse
from pathlib import Path

import cherrypy
from cherrypy.process.plugins import Monitor

from common.clients.service_catalog.client import CatalogClient, CatalogRequestError, CatalogUnavailable
from common.config import load_config
from common.models.service_catalog import ServiceRegistration
from common.rest.server import APIError, mount_app
from services.device_catalog.api import DeviceCatalogAPI, VERSION
from services.device_catalog.store import DeviceStore


def create_app(snapshot_path: Path):
    settings = load_config()
    bootstrap = settings.bootstrap
    if bootstrap.service_name != "device-catalog":
        raise ValueError("SERVICE_NAME must be device-catalog")
    catalog = CatalogClient(settings)
    registration = ServiceRegistration(
        schema_version=1, service_id=settings.service_id,
        service_name=bootstrap.service_name, instance_id=bootstrap.instance_id,
        base_url=bootstrap.base_url, health_url=bootstrap.base_url + "/health",
        version=VERSION, capabilities=["device_configuration", "device_registry", "device_liveness"],
    )
    catalog.register(registration)
    config = catalog.global_config()
    store = DeviceStore(snapshot_path, site=config.site_id, root=config.mqtt.topic_root)
    return DeviceCatalogAPI(store, catalog, registration), config


def main():
    parser = argparse.ArgumentParser(description="SmartLab Device Catalog")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8082)
    parser.add_argument("--snapshot", type=Path, default=Path(".runtime/device-catalog/catalog.json"))
    args = parser.parse_args()
    try:
        app, config = create_app(args.snapshot)
    except (CatalogUnavailable, CatalogRequestError):
        raise SystemExit("Device Catalog startup failed: Service Catalog registration or global config unavailable") from None
    except (ValueError, OSError, APIError):
        raise SystemExit("Device Catalog startup failed: check bootstrap and Device Catalog snapshot") from None

    mount_app(app, args.host, args.port)
    frequency = min(config.service_heartbeat.interval_s, config.discovery_cache.ttl_s)
    Monitor(cherrypy.engine, app.refresh_service, frequency=frequency).subscribe()
    # The HTTP listener is started before the first healthy heartbeat.
    cherrypy.engine.subscribe("start", app.refresh_service, priority=90)
    cherrypy.engine.subscribe("stop", app.stop, priority=10)
    cherrypy.engine.signals.subscribe()
    cherrypy.engine.start()
    cherrypy.engine.block()


if __name__ == "__main__":
    main()
