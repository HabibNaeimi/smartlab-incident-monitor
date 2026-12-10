import pytest

from common.clients.service_catalog.client import CatalogClient, CatalogUnavailable
from common.config import load_config


@pytest.fixture
def client():
    settings = load_config(dict(SERVICE_NAME="dashboard", INSTANCE_ID="test-01",
                                BASE_URL="http://dashboard:8090", SERVICE_CATALOG_URL="http://service-catalog:8081"))
    return CatalogClient(settings)


def test_bounded_cache_degrades_expires_and_recovers(client, global_config, monkeypatch):
    now = [0.0]
    client.cache.clock = lambda: now[0]
    calls = []

    def available(*args):
        calls.append(args)
        return global_config

    def unavailable(*args):
        raise CatalogUnavailable("simulated catalog outage")

    monkeypatch.setattr(client, "_request", available)
    assert client.global_config() == global_config
    assert client.dependency_status == "healthy"
    now[0] = 29
    client.global_config()
    assert len(calls) == 1
    monkeypatch.setattr(client, "_request", unavailable)
    now[0] = 30
    assert client.global_config() == global_config
    assert client.dependency_status == "degraded"
    now[0] = 299
    assert client.global_config() == global_config
    now[0] = 300
    with pytest.raises(CatalogUnavailable):
        client.global_config()
    assert client.dependency_status == "unavailable"
    monkeypatch.setattr(client, "_request", available)
    assert client.global_config() == global_config
    assert client.dependency_status == "healthy"


def test_outage_without_cached_configuration_never_invents_fallback(client, monkeypatch):
    def unavailable(*args):
        raise CatalogUnavailable("outage")
    monkeypatch.setattr(client, "_request", unavailable)
    with pytest.raises(CatalogUnavailable):
        client.global_config()
    with pytest.raises(CatalogUnavailable):
        client.discover("ingestion")
    assert client.dependency_status == "unavailable"


def test_registration_retry_keeps_same_identity_without_a_key(client, registration, monkeypatch):
    calls = []
    body = registration(service_id=client.settings.service_id, instance_id="test-01")

    def unavailable(*args, **kwargs):
        calls.append((args, kwargs))
        raise CatalogUnavailable("ambiguous timeout")

    monkeypatch.setattr(client, "_request", unavailable)
    for _ in range(2):
        with pytest.raises(CatalogUnavailable):
            client.register(body)
    assert calls[0] == calls[1]
    assert calls[0][0][3].service_id == client.settings.service_id
    assert calls[0][1] == {}


@pytest.mark.parametrize("timeout", [0, -1, 11])
def test_client_timeout_is_bounded(client, timeout):
    with pytest.raises(ValueError):
        CatalogClient(client.settings, timeout_s=timeout)


@pytest.mark.parametrize("change", ["rollback", "same-version-different-content"])
def test_inconsistent_config_refresh_keeps_last_valid_version(client, global_config, monkeypatch, change):
    now = [0.0]
    client.cache.clock = lambda: now[0]
    good = global_config.model_copy(update={"config_version": 2})
    monkeypatch.setattr(client, "_request", lambda *args: good)
    client.global_config()
    now[0] = 30
    if change == "rollback":
        bad = global_config
    else:
        bad = good.model_copy(update={"mqtt": good.mqtt.model_copy(update={"port": 1884})})
    monkeypatch.setattr(client, "_request", lambda *args: bad)
    assert client.global_config() == good
    assert client.dependency_status == "degraded"
