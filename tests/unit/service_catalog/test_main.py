"""Exercise the real executable, including SIGTERM and a second process startup."""

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from common.config import load_config
from common.clients.service_catalog.client import CatalogClient
from common.models.service_catalog import ServiceHeartbeatRequest, ServiceRegistration


def test_process_restart_keeps_registration_and_generates_new_catalog_id(tmp_path):
    root = Path(__file__).resolve().parents[3]
    snapshot = tmp_path / "catalog.json"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, SERVICE_NAME="service-catalog", INSTANCE_ID="catalog-01",
               BASE_URL=url, SERVICE_CATALOG_URL=url, SERVICE_BOOTSTRAP_PATH="")
    command = [sys.executable, "-m", "services.service_catalog.main", "--port", str(port),
               "--snapshot", str(snapshot)]

    def start():
        process = subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            try:
                connection.request("GET", "/health")
                response = connection.getresponse()
                body = json.loads(response.read())
                if response.status == 200:
                    return process, body
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.05)
        process.terminate()
        process.wait(timeout=5)
        raise AssertionError("Catalog executable did not become healthy")

    settings = load_config(dict(SERVICE_NAME="dashboard", INSTANCE_ID="demo-01",
                                BASE_URL="http://dashboard:8090", SERVICE_CATALOG_URL=url))
    body = ServiceRegistration(
        schema_version=1, service_id=settings.service_id, service_name="dashboard", instance_id="demo-01",
        base_url="http://dashboard:8090", health_url="http://dashboard:8090/health", version="0.1.0", capabilities=[])
    client = CatalogClient(settings)
    first, health = start()
    first_id = health["service_id"]
    try:
        original = client.register(body)
        healthy = client.heartbeat(ServiceHeartbeatRequest(schema_version=1, status="healthy", observed_at="2000-01-01T00:00:00Z"))
        smoke = subprocess.run(
            [sys.executable, "-m", "scripts.f03_smoke", "--catalog-url", url],
            cwd=root, text=True, capture_output=True, timeout=5,
        )
        assert smoke.returncode == 0 and "discovery: passed" in smoke.stdout
    finally:
        first.terminate()
        first.wait(timeout=5)
    state = json.loads(snapshot.read_text())
    assert state["records"][first_id]["status"] == "stopping"
    second, health = start()
    try:
        assert health["service_id"] != first_id
        current = client.register(body)
        assert current == healthy
        assert current.registered_at == original.registered_at
        assert settings.service_id in [record.service_id for record in client.discover("dashboard")]
    finally:
        second.terminate()
        second.wait(timeout=5)


def test_startup_validation_does_not_print_rejected_secrets(tmp_path):
    root = Path(__file__).resolve().parents[3]
    config = tmp_path / "bad-config.json"
    config.write_text('{"INFLUXDB_TOKEN":"secret-must-not-leak"}')
    env = dict(os.environ, SERVICE_NAME="service-catalog", INSTANCE_ID="catalog-01",
               BASE_URL="http://localhost:8081", SERVICE_CATALOG_URL="http://localhost:8081",
               SERVICE_BOOTSTRAP_PATH="")
    result = subprocess.run([sys.executable, "-m", "services.service_catalog.main", "--config", str(config),
                             "--snapshot", str(tmp_path / "catalog.json")], cwd=root, env=env,
                            text=True, capture_output=True, timeout=5)
    assert result.returncode != 0
    assert "startup failed" in result.stderr
    assert "secret-must-not-leak" not in result.stderr + result.stdout
    assert not (tmp_path / "catalog.json").exists()
