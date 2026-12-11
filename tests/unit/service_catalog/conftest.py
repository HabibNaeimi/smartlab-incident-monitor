import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from common.models.service_catalog import GlobalPlatformConfig, ServiceRegistration
from services.service_catalog.store import CatalogStore


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 21, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def global_data():
    path = Path(__file__).resolve().parents[3] / "services/service_catalog/config/global.json"
    return json.loads(path.read_text())


@pytest.fixture
def global_config(global_data):
    return GlobalPlatformConfig.model_validate(global_data)


@pytest.fixture
def registration():
    def make(service_name="dashboard", **overrides):
        data = dict(schema_version=1, service_id="svc_" + str(uuid4()), service_name=service_name,
                    instance_id="test-01", base_url="http://dashboard:8090",
                    health_url="http://dashboard:8090/health", version="0.1.0",
                    capabilities=["telemetry_view"])
        data.update(overrides)
        return ServiceRegistration.model_validate(data)
    return make


@pytest.fixture
def store(tmp_path, clock):
    return CatalogStore(tmp_path / "catalog.json", stale_after_s=90, clock=clock)
