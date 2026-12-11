import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import requests

from common.clients.device_catalog.client import DeviceCatalogClient
from common.clients.service_catalog.client import CatalogClient
from common.config import AppConfig, ServiceBootstrap, ServiceSecrets
from common.models.device_catalog import DeviceRegistration
from common.models.service_catalog import ServiceRegistration


ROOT = Path(__file__).resolve().parents[3]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fixture_data():
    path = ROOT / "services/device_catalog/config/registration_fixtures.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def registration(fixture_data):
    def make(service_id=None, *, fixture=0, **overrides):
        data = fixture_data[fixture]
        return DeviceRegistration.model_validate({
            **data, "managed_by_service_id": service_id or "svc_" + str(uuid4()),
            "requested_settings": {**data["requested_settings"], "site_id": "polito-smartlab"},
            **overrides,
        })
    return make


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def http_port():
    return free_port()


@pytest.fixture(scope="module")
def run_catalog():
    @contextmanager
    def run(name, snapshot, *, catalog_url=None, port=None, config_path=None):
        port = port or free_port()
        base_url = f"http://127.0.0.1:{port}"
        env = dict(os.environ, SERVICE_NAME=name, INSTANCE_ID=name + "-01", BASE_URL=base_url,
                   SERVICE_CATALOG_URL=catalog_url or base_url, SERVICE_BOOTSTRAP_PATH="")
        module = "services." + name.replace("-", "_") + ".main"
        command = [sys.executable, "-m", module, "--port", str(port), "--snapshot", str(snapshot)]
        if config_path is not None:
            command.extend(["--config", str(config_path)])

        with snapshot.with_suffix(".log").open("w+") as log:
            process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 10
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        response = requests.get(base_url + "/health", timeout=0.4)
                        if response.status_code == 200 and response.json()["status"] == "healthy":
                            break
                    except requests.RequestException:
                        pass
                    time.sleep(0.05)
                else:
                    log.seek(0)
                    pytest.fail(f"{name} did not become healthy.\n{log.read()}")
                yield base_url, response.json()
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                        pytest.fail(f"{name} did not stop gracefully")
    return run


@pytest.fixture
def make_caller():
    def make(catalog_url, name, *, instance_id=None, register=True):
        instance_id = instance_id or name + "-" + uuid4().hex[:8]
        bootstrap = ServiceBootstrap(name, instance_id, "http://127.0.0.1:8099", catalog_url)
        settings = AppConfig(bootstrap, "svc_" + str(uuid4()), ServiceSecrets())
        client = CatalogClient(settings)
        if register:
            client.register(ServiceRegistration(
                schema_version=1, service_id=settings.service_id, service_name=name, instance_id=instance_id,
                base_url=bootstrap.base_url, health_url=bootstrap.base_url + "/health", version="0.1.0",
                capabilities=[],
            ))
        return DeviceCatalogClient(client)
    return make
