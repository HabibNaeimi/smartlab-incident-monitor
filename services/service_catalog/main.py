"""Run with: python -m services.service_catalog.main (from the repository root)."""

import argparse
from pathlib import Path

import cherrypy
from cherrypy.process.plugins import Monitor

from common.config import load_config
from common.models.catalog import GlobalPlatformConfig, ServiceRegistration
from common.rest.server import APIError, MAX_BODY_BYTES, error_page
from services.service_catalog.api import CatalogAPI, VERSION
from services.service_catalog.store import CatalogStore


def create_app(config_path: Path, snapshot_path: Path) -> CatalogAPI:
    settings = load_config()
    if settings.bootstrap.service_name != "service-catalog":
        raise ValueError("SERVICE_NAME must be service-catalog")
    config = GlobalPlatformConfig.model_validate_json(config_path.read_bytes())
    store = CatalogStore(snapshot_path, config.service_heartbeat.stale_after_s)
    registration = ServiceRegistration(
        schema_version=1, service_id=settings.service_id,
        service_name=settings.bootstrap.service_name, instance_id=settings.bootstrap.instance_id,
        base_url=settings.bootstrap.base_url, health_url=settings.bootstrap.base_url + "/health",
        version=VERSION, capabilities=["service_discovery", "global_configuration"],
    )
    store.register(registration)
    return CatalogAPI(store, config, registration)


def mount_app(app: CatalogAPI, host: str, port: int) -> None:
    cherrypy.config.update({
        "server.socket_host": host, "server.socket_port": port,
        "server.max_request_body_size": MAX_BODY_BYTES,
        "server.socket_timeout": 5,
        "engine.autoreload.on": False, "log.screen": False,
    })
    cherrypy.tree.mount(app, "/", {"/": {
        "request.dispatch": app.dispatcher(),
        "tools.json_in.on": True,
        "tools.json_in.content_type": "application/json",
        "tools.json_in.force": False,
        "tools.json_out.on": True,
        "request.show_tracebacks": False,
        "error_page.default": error_page,
        "tools.trailing_slash.on": False,
    }})


def main():
    parser = argparse.ArgumentParser(description="SmartLab Service Catalog")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--config", type=Path, default=Path("services/service_catalog/config/global.json"))
    parser.add_argument("--snapshot", type=Path, default=Path(".runtime/service-catalog/catalog.json"))
    args = parser.parse_args()
    try:
        app = create_app(args.config, args.snapshot)
    except (ValueError, OSError, APIError):
        raise SystemExit("Service Catalog startup failed: check bootstrap, global config and snapshot") from None
    mount_app(app, args.host, args.port)
    cherrypy.engine.subscribe("start", app.start, priority=90)
    monitor = Monitor(cherrypy.engine, app.refresh_self,
                      frequency=app.config.service_heartbeat.interval_s)
    monitor.subscribe()
    cherrypy.engine.subscribe("stop", app.stop, priority=10)
    cherrypy.engine.signals.subscribe()
    cherrypy.engine.start()
    cherrypy.engine.block()


if __name__ == "__main__":
    main()
