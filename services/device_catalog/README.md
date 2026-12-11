# Device Catalog

The Device Catalog serves logical device identities, configuration, MQTT topics, and the most recent observed state. One Connector process can register several logical devices. The Catalog derives communication availability when a device record is read.

| Module | Responsibility |
| --- | --- |
| `main.py` | Load bootstrap, register this process with Service Catalog, fetch global configuration, load the independent snapshot, and run CherryPy. |
| `api.py` | Expose the eight REST routes, check permitted caller identities, and publish this service's health to Service Catalog. |
| `store.py` | Resolve canonical topics, version device configuration, track observations, and commit state to a JSON snapshot. |
| `config/registration_fixtures.json` | Proposed settings for the temperature sensor, occupancy sensor, smart plug, and broker probe. The smoke script adds a real test caller and the platform site at runtime. |

The wire models are in [common/models/device_catalog.py](../../common/models/device_catalog.py). The consumer client is in [common/clients/device_catalog/client.py](../../common/clients/device_catalog/client.py). The authoritative API and state rules are in [docs/contracts](../../docs/contracts).

## Startup and health

Compose maps the service to `127.0.0.1:8082`. Container clients discover `http://device-catalog:8082` through Service Catalog. The process uses the four shared bootstrap values and receives site and MQTT namespace from `GET /api/v1/config/global`. Its independent `device_catalog_data` volume holds the snapshot.

At cold startup an unreachable Service Catalog or invalid snapshot fails startup with a bounded error. After startup, the heartbeat monitor refreshes global configuration and the service registration. Its cadence is set from the startup heartbeat interval and cache TTL. During a temporary dependency outage, known caller identities and global configuration can be used within the F03 cache window. Cold caller lookups and expired configuration fail with HTTP 503. On a snapshot write failure, `/health` returns 503 and reads can still use the prior committed state. A successful write restores snapshot health.

Mutation identity checks assume the trusted local Compose network. Service Catalog registers logical service names and process IDs for the demo. Production authentication would require a separate design.

## Device records

`device_id` stays with the logical device. `managed_by_service_id` identifies the running Connector. A new Connector process may reuse the same logical devices after confirming that its predecessor for the same `instance_id` has stopped or expired. Different managing deployments conflict.

Reuse the same registration request and `Idempotency-Key` after an ambiguous failure. Use a new key for updated settings or to return the current DeviceRecord. Fetch `/config` to read the current `config_version` and all five canonical topics. Device capabilities and the action list gate command-topic use.

Ingestion forwards device heartbeat and status observations using its own registered service identity. Heartbeat receipt updates server-owned `last_seen_at`. An explicit status event retains its producer time and changes the operating mode without refreshing receipt time. The read projection applies the device's heartbeat policy while retaining protected operating modes in the snapshot.

## Run locally

From the repository root with the development dependencies installed, use the following when Service Catalog is running on the host.

```bash
SERVICE_NAME=device-catalog INSTANCE_ID=device-catalog-01 \
BASE_URL=http://127.0.0.1:8082 SERVICE_CATALOG_URL=http://127.0.0.1:8081 \
python -m services.device_catalog.main
```

With the Compose stack running, these commands exercise real HTTP and discovery. The script waits through the temperature fixture's 10-second stale interval and 20-second offline interval.

```bash
curl -fsS http://127.0.0.1:8082/health
docker compose exec -T device-catalog python -m scripts.f04_smoke
```

The smoke uses two short-lived diagnostic callers and `f04-smoke-` device IDs. This leaves `temp-lab-a-01` available for the F05 publisher. Smoke records persist in the Device Catalog volume.

```bash
python -m pytest -q tests/unit/device_catalog
```
