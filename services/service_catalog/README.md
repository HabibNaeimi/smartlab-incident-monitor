# Service Catalog — F03

The Service Catalog is the platform directory. A service registers its identity
and address, obtains shared configuration, reports readiness, and becomes
available for discovery by its logical name.

## Follow one request through the code

Start with `scripts/f03_smoke.py`. It demonstrates registration by ID, repeated
registration, configuration, heartbeat, and discovery over real HTTP. A repeat
after the heartbeat returns the current healthy record.

| Next file | What to read |
| --- | --- |
| `services/service_catalog/api.py` | The route table and the named handler for that operation. |
| `common/models/service_catalog.py` | Its request fields and explicit validation methods. |
| `common/models/validation.py` | Small UUID, URL, UTC timestamp and version checks. |
| `services/service_catalog/store.py` | Identity checks, state changes, liveness and persistence. |
| `common/clients/service_catalog/client.py` | The caller's HTTP request and response validation. |
| `common/clients/service_catalog/cache.py` | Fresh values, bounded fallback, and expiry. |
| `services/service_catalog/main.py` | Bootstrap, JSON tools, server startup and self-heartbeats. |
| `common/rest/server.py` | Shared request-ID handling, input parsing and safe errors. |

The route table maps every URL to a normal method such as `register_service()`
or `discover_services()`. CherryPy and Routes handle dispatch. CherryPy parses
JSON; Pydantic validates the resulting object. Requests handles outbound HTTP,
and semver validates versions. Custom code contains the platform's actual rules.

## The runtime workflow

1. The catalog validates its F01 bootstrap, loads `config/global.json`, restores
   its snapshot, and registers its own new process identity.
2. Another service registers with its stable process `service_id`. The catalog
   creates one record with `starting`, `registered_at`, and `last_seen_at`.
3. That service obtains complete global configuration and discovers its required
   peers. It finishes its own initialization before reporting `healthy`.
4. Healthy heartbeats refresh the server receipt time. By-name discovery returns
   only healthy instances, sorted by service ID. No healthy instance means an
   empty collection.
5. At a receipt age of 90 seconds, reads return `unavailable`. A valid heartbeat
   restores the explicitly reported healthy/degraded state.
6. Restart loads the same records and receipt times. The restarted process gets
   a new service ID; old process records expire normally.

`service_name` is the role (`ingestion`), `instance_id` is the deployment identity
(`ingestion-01`), and `service_id` identifies a running process (`svc_<UUIDv4>`).
The Python package uses `service_catalog`; the logical/network name uses
`service-catalog`.

## Registration and persistence rules

- Unknown fields and wrong types are rejected. Numeric booleans do not pass as
  integers or as MQTT flags. URLs, IDs, versions and UTC timestamps are checked.
- First registration returns 201. Repeating the same ID and registration content
  returns the current record with HTTP 200, without refreshing liveness. A stale
  record stays unavailable until a valid heartbeat restores it.
- Changed registration content for an existing ID returns 409 `resource_conflict`.
- Service Catalog registration needs no `Idempotency-Key` and sends no
  `Idempotent-Replay` header. Keys sent by older callers are ignored. Consequential
  operations in other services retain their documented duplicate protection.
- Heartbeat and status writes require the matching `X-Service-ID`. They use
  server receipt time; sender `observed_at` never becomes `last_seen_at`.
- The store returns `RegistrationResult` with named `record` and `created`
  fields. Heartbeat and explicit status changes have separate methods.
- Each mutation holds one lock, writes a candidate snapshot through atomic file
  replacement, then publishes its new dictionaries. A failed write leaves the
  previous memory and file intact and returns 503.
- Store/cache results are copies. Editing a returned model cannot change the
  authoritative state. This remains a single-process catalog with one snapshot.
- New snapshots contain only `snapshot_version: 2` and the current service
  records. Invalid service records or malformed snapshots fail startup.
- Version 1 snapshots are read without their old replay history. The next
  successful save writes version 2; existing records and timestamps are retained.
- Tools return an empty approved collection until actual provider routes are
  implemented. Registering capabilities cannot add arbitrary AI tools.

The global JSON is non-secret configuration loaded at startup. To change it,
increase `config_version` and restart the catalog. Clients reject a rollback or
changed content with the same version. The broker address is `mosquitto:1883`
inside Docker; host MQTT access remains `127.0.0.1:18883`.

## Client cache behavior

Each HTTP call has a two-second socket timeout, a one-MiB response limit, and one
attempt. Redirects are not followed. Retrying registration reuses the same ID
and receives the current record. Mutation failures are returned to the caller.

`CatalogCache` stores named `CacheEntry(value, saved_at)` objects:

- Under 30 seconds: use the fresh value.
- After a failed refresh: use the last validated value while total age is under
  300 seconds and report `degraded`.
- At 300 seconds, or with no valid cached value: raise `CatalogUnavailable` and
  report `unavailable`.
- After successful validation: replace the entry and clear its failure state.

Fallback does not reset the saved time. Consumers map `CatalogUnavailable` to
HTTP 503 for dependent operations and expose `dependency_status` in `/health`.
An empty discovery list is valid; a consumer still needs a healthy instance of
any required peer before it can declare itself ready.

## Run the checks

From the repository root in your Python 3.11 environment:

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q tests/unit
```

Expected: **318 passed**. Registration tests follow the revised contract, including
current-record responses, no duplicate keepalive, ignored legacy keys and version 1
snapshot upgrades. Tests also cover real HTTP, process restart/SIGTERM, expiry and
recovery, concurrent writes, failed file replacement, safe errors, transport
limits and bounded cache recovery. All 198 F01 tests remain unchanged.

For a local provider, use this in one terminal:

```bash
SERVICE_NAME=service-catalog INSTANCE_ID=service-catalog-01 \
BASE_URL=http://localhost:8081 SERVICE_CATALOG_URL=http://localhost:8081 \
SERVICE_BOOTSTRAP_PATH= \
python -m services.service_catalog.main
```

In another terminal, run the demonstration:

```bash
python -m scripts.f03_smoke --catalog-url http://127.0.0.1:8081
```

The local snapshot is under ignored `.runtime/service-catalog/`. Stop with
Ctrl+C before starting Docker on the same host port.

## Run in your existing Compose stack

Keep your existing `.env`, infrastructure blocks and MQTT mapping. The catalog
receives only its four explicit bootstrap values, and its state has a separate
named volume.

```bash
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 120 service-catalog
docker compose ps
curl --fail --silent --show-error http://127.0.0.1:8081/health
curl --fail --silent --show-error http://127.0.0.1:8081/api/v1/config/global
docker compose exec -T service-catalog python -m scripts.f03_smoke
```

The smoke client creates a short-lived diagnostic `f03-probe` record and prints
its ID. Its advertised health URL is diagnostic metadata; the probe provides
readiness through its heartbeat and expires after it exits. The catalog uses
reported heartbeats rather than polling each registered health URL.

Copy the printed ID, then check that it survives container recreation:

```bash
probe_id='svc_REPLACE_WITH_PRINTED_ID'
curl --fail --silent --show-error "http://127.0.0.1:8081/api/v1/services/$probe_id"
docker compose up -d --force-recreate --wait --wait-timeout 120 service-catalog
curl --fail --silent --show-error "http://127.0.0.1:8081/api/v1/services/$probe_id"
```

The same probe ID and `registered_at` must remain. A new catalog process ID is
expected. After the probe has been silent for at least 90 seconds, its record
must be unavailable and healthy discovery must exclude it:

```bash
curl --fail --silent --show-error "http://127.0.0.1:8081/api/v1/services/$probe_id"
curl --fail --silent --show-error http://127.0.0.1:8081/api/v1/services/by-name/f03-probe
```

An empty discovery list is expected once all probes have expired. Running the
smoke client again demonstrates a new healthy instance. Existing-ID recovery is
covered by the HTTP tests. Keep persisted volumes when stopping the stack;
`docker compose down -v` deletes them.

F03 runtime acceptance finishes when these container checks pass on your host.
