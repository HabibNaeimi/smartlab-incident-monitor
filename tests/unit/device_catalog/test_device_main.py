"""Cross process boundaries through the actual F03 and F04 module entry points."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from common.clients.device_catalog.client import DeviceCatalogClient
from common.clients.service_catalog.client import CatalogClient
from common.models.device_catalog import Heartbeat
from common.models.validation import timestamp, utc_now


ROOT = Path(__file__).resolve().parents[3]


def test_executable_sends_service_heartbeats_and_keeps_devices_after_restart(
    tmp_path, run_catalog, make_caller, registration,
):
    global_config = json.loads((ROOT / "services/service_catalog/config/global.json").read_bytes())
    global_config["service_heartbeat"] = {"interval_s": 1, "stale_after_s": 6}
    override = tmp_path / "global.json"
    override.write_text(json.dumps(global_config))
    snapshot = tmp_path / "devices.json"

    with run_catalog("service-catalog", tmp_path / "services.json", config_path=override) as (service_url, _):
        connector = make_caller(service_url, "device-connector")
        ingestion = make_caller(service_url, "ingestion")
        body = registration(connector.catalog.settings.service_id)
        with run_catalog("device-catalog", snapshot, catalog_url=service_url) as (_, health):
            first_service_id = health["service_id"]
            first = connector.register(body, idempotency_key="register-one")
            live = ingestion.heartbeat(Heartbeat(
                schema_version=1, device_id=body.device_id, heartbeat_id="evt_" + str(uuid4()),
                observed_at=timestamp(utc_now()),
            ))
            first_heartbeat = connector.catalog.get_service(first_service_id, live=True).last_seen_at
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                refreshed = connector.catalog.get_service(first_service_id, live=True)
                if refreshed.last_seen_at > first_heartbeat:
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("Device Catalog did not send a periodic service heartbeat")

        assert connector.catalog.get_service(first_service_id, live=True).status == "stopping"
        with run_catalog("device-catalog", snapshot, catalog_url=service_url) as (_, health):
            assert health["service_id"] != first_service_id
            reader = make_caller(service_url, "dashboard", register=False)
            assert [r.service_id for r in reader.catalog.discover("device-catalog")] == [health["service_id"]]
            after = reader.get_device(body.device_id)
            assert after.config_version == first.config_version
            assert after.registered_at == first.registered_at
            assert after.last_seen_at == live.last_seen_at
            fresh_connector_client = DeviceCatalogClient(CatalogClient(connector.catalog.settings))
            assert fresh_connector_client.register(body, idempotency_key="register-one") == first


def test_cold_start_fails_boundedly_when_service_catalog_is_unreachable(tmp_path, http_port):
    address = f"http://127.0.0.1:{http_port}"
    snapshot = tmp_path / "devices.json"
    env = dict(os.environ, SERVICE_NAME="device-catalog", INSTANCE_ID="device-catalog-01",
               BASE_URL=address, SERVICE_CATALOG_URL=address, SERVICE_BOOTSTRAP_PATH="")
    result = subprocess.run(
        [sys.executable, "-m", "services.device_catalog.main", "--snapshot", str(snapshot)],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=6,
    )
    assert result.returncode != 0
    assert "Service Catalog registration or global config unavailable" in result.stderr
    assert not snapshot.exists()
