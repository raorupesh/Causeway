<img src="docs/branding/causeway-icon.svg" alt="Causeway logo" width="96" />

# Causeway

**Datadog shows you what broke. Causeway shows you why.**

Causeway is a distributed-systems root cause analyzer. It ingests service
traces, builds a statistical causal graph between services using Granger
causality, and when an incident hits walks that graph backwards from the
anomalous services to point at the one that actually started the cascade,
instead of just listing everything that turned red at the same time.

![Replaying a cascading incident: db-pool fails first, the causal chain reveals itself hop by hop](docs/screens/replay.gif)

> **How the statistics work** (Granger causality, Isolation Forest, the
> root-cause score, live-data caching): [ARCHITECTURE.md](ARCHITECTURE.md).

---

## How it works

```
Spans: OpenTelemetry traces over OTLP (or the synthetic demo dataset)
        │
        ▼
1. Ingestion            POST /v1/traces (OTLP/HTTP protobuf or JSON)
                         → SpanRepository (SQLite, WAL)
        │
        ▼
2. Time series extraction   1-minute buckets per service:
                             latency p99 / error rate / throughput
        │
        ▼
3. Causal graph builder      Granger causality across every ordered
                              service pair × 3 metrics × N lags,
                              Bonferroni-corrected → networkx.DiGraph
        │
        ▼
4. Anomaly detection          Isolation Forest, trained per-service on
                               a normal-traffic baseline window
        │
        ▼
5. Root cause analysis        Score each anomalous service by how many
                               other anomalous services it explains through
                               the graph × path strength × onset order
        │
        ▼
6. Dashboard                  React + D3 causal graph, root cause panel,
                               service timeline, incident replay
```

## Current status

**All phases complete.** Causeway ingests real OpenTelemetry traces, runs the
full pipeline on them, and explains incidents in a live dashboard. It ships
with Docker, docker-compose (with an OTel Collector), CI and a one-click
hosted-demo config.

| Layer | Module | Notes |
|---|---|---|
| Data models | [`causeway/models.py`](src/causeway/models.py) | `Span`, `ServiceTimeSeries`, `CausalEdge`, `MetricWindow`, `RootCauseReport`, ... |
| OTLP ingestion | [`causeway/ingest/otlp.py`](src/causeway/ingest/otlp.py) | Decodes OTLP/HTTP protobuf + JSON (gzip too); keeps SERVER/CONSUMER/entry spans |
| Storage | [`causeway/db/repository.py`](src/causeway/db/repository.py) | `SpanRepository`: SQLite in WAL mode, safe under concurrent ingest |
| Synthetic data | [`causeway/synthetic/generator.py`](src/causeway/synthetic/generator.py) | Normal traffic with a real weak causal coupling, plus a planted cascading incident with known ground truth |
| Trace emitter | [`causeway/synthetic/emitter.py`](src/causeway/synthetic/emitter.py) | Sends that traffic through the OpenTelemetry SDK + OTLP exporter, as backfill and then live, every minute |
| Time series extraction | [`causeway/timeseries/extractor.py`](src/causeway/timeseries/extractor.py) | Buckets spans into 1-minute windows, carries gaps forward |
| Causal graph | [`causeway/causal/graph_builder.py`](src/causeway/causal/graph_builder.py) | `CausalGraphBuilder`: ADF stationarity check, Granger causality, Bonferroni correction |
| Anomaly detection | [`causeway/detection/anomaly.py`](src/causeway/detection/anomaly.py) | `IsolationForestDetector`, trained per service; reports anomaly onsets |
| Root cause analysis | [`causeway/analysis/root_cause.py`](src/causeway/analysis/root_cause.py) | `RootCauseAnalyzer`: anomalous-only candidates scored by explained services, path strength and onset timing |
| Pipeline cache | [`causeway/pipeline.py`](src/causeway/pipeline.py) | `Pipeline`: builds each artifact once per dataset; throttled refresh on live data that keeps models while the baseline is unchanged |
| API | [`causeway/api/main.py`](src/causeway/api/main.py) | FastAPI: OTLP receiver, analysis endpoints, serves the built dashboard |
| Dashboard | [`frontend/`](frontend/) | React + TypeScript + D3: causal graph, root cause panel, metrics timeline, incident replay, live-data reload |

## Project plan

- [x] **Phase 1: Backend pipeline.** Span model + SQLite storage, synthetic
      traffic/incident generator, time series extraction, Granger-causality
      graph builder with Bonferroni correction, Isolation Forest anomaly
      detection, root cause analyzer, FastAPI endpoints, unit + end-to-end tests.
- [x] **Phase 2: Real trace ingestion.** OTLP/HTTP receiver at
      `POST /v1/traces` (protobuf + JSON, gzip), OpenTelemetry Collector config,
      an OTel-SDK trace emitter, a sliding analysis window, and throttled
      pipeline refresh that keeps the causal graph while the baseline is
      unchanged. SQLite in WAL mode handles concurrent ingest; TimescaleDB
      wasn't needed at this volume (see [ARCHITECTURE.md](ARCHITECTURE.md#limitations)).
- [x] **Phase 3: Dashboard.** React app, D3 force-directed causal graph
      (edge thickness = F-statistic, label = lag), root cause panel with
      causal chain display, service metrics timeline, incident replay (play /
      scrub through time, `?t=<minutes>` deep links).
- [x] **Phase 4: Demo polish.** README demo GIF, [ARCHITECTURE.md](ARCHITECTURE.md),
      GitHub Actions CI, Dockerfile + docker-compose, Render blueprint for a
      hosted demo. Root cause scoring reworked: only anomalous services are
      candidates, onset timing is scored, and confidence no longer saturates.

## Tech stack

Python 3.12 · FastAPI · statsmodels (Granger causality, ADF test) ·
networkx (causal graph + traversal) · scikit-learn (Isolation Forest) ·
NumPy/pandas · SQLite · `uv` for dependency management · pytest.
Dashboard: React 19 · TypeScript · D3.js · Vite.

Ingestion: OpenTelemetry (OTLP/HTTP receiver, SDK-based emitter,
Collector). Ops: Docker, docker-compose, GitHub Actions, Render.

## Getting started

### Everything in Docker (real OpenTelemetry pipeline)

```bash
docker compose up --build
```

Open http://localhost:8000. The emitter sends 24 hours of history (22 hours
normal, then a db-pool cascade) through the OpenTelemetry SDK into an OTel
Collector, which forwards it to Causeway. It then keeps streaming live
traffic every minute. The dashboard loads the data as it arrives. The first
analysis takes about a minute (backfill plus causal graph).

To analyze **your own services** instead of synthetic traffic, see
[Using Causeway on a real system](#using-causeway-on-a-real-system).

### Local development

```bash
# install dependencies
uv sync

# run the API
uv run uvicorn causeway.api.main:app --reload

# seed synthetic demo data (normal traffic + a planted db-pool incident)
curl -X POST http://127.0.0.1:8000/demo/seed

# fetch the learned causal graph
curl http://127.0.0.1:8000/api/causal-graph

# ask for the root cause of the planted incident
curl http://127.0.0.1:8000/api/root-cause

# or send the same traffic as real OTLP traces instead of seeding directly
uv run python -m causeway.synthetic.emitter --endpoint http://127.0.0.1:8000
```

### Dashboard

```bash
cd frontend
npm install

# development: hot reload on :5173, proxies /api and /demo to the API on :8000
npm run dev

# or build once and let the API serve it at http://127.0.0.1:8000/
npm run build
```

Open the dashboard, click **Generate demo data** (or POST `/demo/seed`), then
press play (or the space bar) to watch the cascade spread. Click or drag on the
timeline to scrub, use ← / → to step a minute (Shift for 10), click a node or
service to focus it, and hover an edge for its Granger statistics.
`?t=<minutes>` in the URL opens the replay at that offset from the incident,
e.g. `/?t=6`.

### Tests

```bash
uv run pytest                # fast tests only
uv run pytest -m slow        # includes the full pipeline / Granger causality run
uv run pytest -m ""          # everything (what CI runs)
```

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CAUSEWAY_DB` | `causeway.db` | SQLite file path |
| `CAUSEWAY_WINDOW_HOURS` | `24` | Analysis window; slides forward once data exceeds it |
| `CAUSEWAY_BASELINE_HOURS` | `22` | Oldest part of the window treated as normal (graph + detector training) |
| `CAUSEWAY_REFRESH_SECONDS` | `30` | Minimum time between pipeline rebuilds while traces stream in |
| `CAUSEWAY_ALLOW_DEMO_SEED` | `1` | `0` disables `POST /demo/seed`, which wipes the store |
| `CAUSEWAY_SEED_ON_START` | `0` | `1` seeds the demo dataset at startup when the store is empty |
| `CAUSEWAY_SEED_COOLDOWN_SECONDS` | `60` | Minimum time between `POST /demo/seed` calls (it is CPU-heavy) |
| `CAUSEWAY_INGEST_TOKEN` | unset | When set, `/v1/traces` requires `Authorization: Bearer <token>` |
| `CAUSEWAY_CORS_ORIGINS` | `*` | Comma-separated allowed origins |
| `CAUSEWAY_FRONTEND_DIST` | `frontend/dist` | Built dashboard to serve at `/` |

### Hosted demo

[`render.yaml`](render.yaml) deploys the Docker image to Render's free tier:
New → Blueprint → select this repo. The disk there is ephemeral, so it
reseeds the demo dataset on every start (about 1 minute after a cold boot).

## Using Causeway on a real system

Causeway runs continuously next to your services. They send traces over
OpenTelemetry. Causeway learns how the services normally influence each
other, then explains incidents as they happen.

```
your services ──OTLP──▶ (OTel Collector) ──▶ Causeway /v1/traces ──▶ dashboard / API
                         optional
```

### How it behaves on live data

| Phase | What happens |
|---|---|
| **Baseline** (the first `CAUSEWAY_BASELINE_HOURS`) | Traces are stored. The causal graph and anomaly detector are fit on this period, which is assumed to be normal. Nothing can be flagged as an incident yet. |
| **Monitoring** (after the baseline) | Every minute of traffic is scored against the baseline. Two or more consecutive anomalous minutes make a service *critical*, and critical stretches become incidents with a root cause. |
| **Sliding** (once data exceeds `CAUSEWAY_WINDOW_HOURS`) | The window moves forward minute by minute, and so does the baseline. Models are kept for up to an hour of drift, then retrained on the newer baseline. |

New traces are folded into the analysis at most every
`CAUSEWAY_REFRESH_SECONDS`. The dashboard checks every 15 seconds and shows
**New traces received → Reload** when a fresh analysis is ready.

### 1. Run Causeway

Use a dedicated database, and disable demo seeding so nobody can wipe real
traces with the "Regenerate demo data" button:

```bash
docker build -t causeway .
docker run -d --name causeway -p 8000:8000 -v causeway-data:/data \
  -e CAUSEWAY_ALLOW_DEMO_SEED=0 \
  -e CAUSEWAY_INGEST_TOKEN=<a long random string> \
  -e CAUSEWAY_WINDOW_HOURS=24 \
  -e CAUSEWAY_BASELINE_HOURS=22 \
  causeway
```

Or without Docker (PowerShell: set each variable with `$env:NAME = "value"`):

```bash
CAUSEWAY_DB=real.db CAUSEWAY_ALLOW_DEMO_SEED=0 \
  uv run uvicorn causeway.api.main:app --host 0.0.0.0 --port 8000
```

**Choosing the window.** The baseline must cover the traffic patterns you
consider normal: at least 1 hour, and ideally a full day so daily peaks
aren't flagged as anomalies. The part of the window after the baseline is how
far back incidents stay explainable. For a quick trial, use
`WINDOW_HOURS=3` with `BASELINE_HOURS=2`.

### 2. Send traces

**Option A: straight to Causeway.** Set these on every service instrumented
with an OpenTelemetry SDK or auto-instrumentation agent:

```bash
OTEL_SERVICE_NAME=payment-service                    # one name per service
OTEL_EXPORTER_OTLP_ENDPOINT=http://<causeway-host>:8000
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf            # Causeway speaks OTLP/HTTP, not gRPC
OTEL_TRACES_EXPORTER=otlp
OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <token>"   # if CAUSEWAY_INGEST_TOKEN is set
```

**Option B: through an OpenTelemetry Collector** (needed for gRPC exporters,
or to keep sending traces to your existing backend as well). Add Causeway
as a second exporter on the traces pipeline:

```yaml
exporters:
  otlphttp/causeway:
    endpoint: http://<causeway-host>:8000   # /v1/traces is appended automatically

service:
  pipelines:
    traces:
      exporters: [<your existing exporters>, otlphttp/causeway]
```

[`deploy/otel-collector.yaml`](deploy/otel-collector.yaml) is a complete
Collector config that receives gRPC on `:4317` and HTTP on `:4318`, then
forwards to Causeway. `docker compose up causeway otel-collector` runs both
without the synthetic emitter.

**Check it's arriving.** `curl http://<causeway-host>:8000/api/overview`
should show `"seeded": true` with your service names, within a minute or two.

**What Causeway uses from your traces.** Only `SERVER` and `CONSUMER` spans
(plus root spans) count: they measure each service doing work. From them it
computes per-minute p99 latency, error rate (span status `ERROR`, or HTTP 5xx
when the status is unset) and throughput.

### 3. Let the baseline fill

Leave the system on normal traffic for the whole baseline period. Anything
that goes wrong during the baseline is learned as normal, so don't start the
baseline in the middle of an incident or a deploy.

### 4. When an incident happens

- **Dashboard:** open `http://<causeway-host>:8000`, click **Reload** when
  prompted, and pick the incident under **Detected incidents**. The root cause
  panel shows the service that started it, the confidence, the causal chain
  with learned and observed delays, and how many of the other failing
  services it explains.
- **API:** the same data is available for scripts, chat-ops or alerting:

  ```bash
  curl http://<causeway-host>:8000/api/incidents
  curl "http://<causeway-host>:8000/api/root-cause?incident_time=<incident start>"
  ```

  Causeway doesn't send alerts itself. To post root causes into Slack or
  PagerDuty, poll `/api/incidents` on a schedule and call `/api/root-cause` for
  each new incident.

Read the result in context. `ROOT_CAUSE_IDENTIFIED` names the anomalous
service that failed first and best explains the others.
`INDEPENDENT_FAILURES` means several services failed with no learned causal
path between them, which often points to shared infrastructure (a host,
network or cloud dependency) that isn't instrumented.

### Trying it safely: rehearse a real incident

Before relying on it, inject a known failure and check that Causeway blames
the right service. The [OpenTelemetry Demo](https://github.com/open-telemetry/opentelemetry-demo)
is a good target. It is a ~15-service shop with OpenTelemetry built in, a
load generator, and feature flags that inject real failures.

1. Start Causeway with `CAUSEWAY_WINDOW_HOURS=3` and
   `CAUSEWAY_BASELINE_HOURS=2` (step 1).
2. Clone the demo. Add the `otlphttp/causeway` exporter from step 2 to
   `src/otel-collector/otelcol-config-extras.yml`, using
   `http://host.docker.internal:8000` as the endpoint. Copy the traces
   exporters list from `otelcol-config.yml`, because lists are replaced, not
   merged. Then start it with `docker compose up --detach`.
3. Wait two hours for the baseline.
4. Turn on a failure flag such as `paymentServiceFailure` at
   `http://localhost:8080/feature` for 10–20 minutes, then turn it off.
5. Check the incident in the dashboard within the next hour. Causeway should
   name the flagged service, not the checkout or frontend services that failed
   because of it.

On your own services, the same rehearsal can be done by deliberately slowing
down or stopping a dependency (a database, cache or downstream API) in a
staging environment.

### Operating notes

- **Scale.** The causal graph tests every ordered pair of services, so build
  time grows with the square of the service count. That is about 15 s for 5
  services and a few minutes for 15–20. Busy systems: SQLite comfortably
  holds a few hundred thousand spans per day. Beyond that, sample traces
  (keep at least 5 spans per service per minute) or see
  [ARCHITECTURE.md](ARCHITECTURE.md#limitations).
- **Quiet services.** A service with fewer than 5 requests in a minute has its
  values carried forward for that minute, so its signals are weaker.
- **New services and dependencies.** Anything that didn't exist during the
  baseline has no learned causal edges until the window slides past it, up to
  `CAUSEWAY_WINDOW_HOURS` later.
- **Restarts.** Traces persist in the database (the `/data` volume in Docker).
  Derived models are rebuilt on the first request after a restart.
- **Security.** Set `CAUSEWAY_INGEST_TOKEN` so only your exporters can
  write traces. Exporters send it with
  `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <token>"`, and the
  Collector's `otlphttp` exporter with `headers: {Authorization: "Bearer <token>"}`.
  Ingest requests over 16 MB are rejected. The dashboard and read API have
  no login, so keep them on a private network (or behind a proxy that adds
  one) if your service names or traffic patterns are sensitive. Set
  `CAUSEWAY_CORS_ORIGINS` to your dashboard's origin.

## API

| Endpoint | Method | Description |
|---|---|---|
| `/health` | GET | Liveness check |
| `/v1/traces` | POST | OTLP/HTTP trace receiver: `application/x-protobuf` or `application/json`, optional `Content-Encoding: gzip` |
| `/demo/seed` | POST | Generates and stores synthetic normal traffic plus a planted cascading incident (`db-pool` → `auth-service` → `payment-service` → `cart-service` → `notification-service`) |
| `/api/overview` | GET | Time window, baseline end, service list, whether the causal graph has finished building, and the `data_version` the analysis reflects (`seeded: false` before any data) |
| `/api/causal-graph` | GET | Causal graph learned from the baseline window: nodes/edges (lag, F-statistic, p-value, contributing metrics). Built once per dataset, then cached |
| `/api/root-cause` | GET | Root cause, confidence, causal chain and the anomalous services it explains, for the given `incident_time` (defaults to the end of the baseline window) |
| `/api/timeseries` | GET | Per-minute latency p99, error rate, throughput, anomaly score and health (`healthy` / `degraded` / `critical`) for every service; optional `start` / `end` |
| `/api/services/{service}/timeseries` | GET | Same, for one service |
| `/api/health` | GET | Every service's health at one minute (`at`, defaults to the latest) |
| `/api/incidents` | GET | Incidents detected after the baseline: runs where any service is critical, with short gaps merged |

Health comes from the Isolation Forest: a single anomalous minute is
`degraded` (that happens ~2% of the time in normal traffic), two or more
consecutive anomalous minutes are `critical`.

## Project layout

```
src/causeway/
├── api/            FastAPI app and routes
├── ingest/          OTLP/HTTP decoding
├── analysis/        Root cause analyzer
├── causal/           Granger-causality graph builder
├── db/                SQLite span repository
├── detection/         Isolation Forest anomaly detector
├── synthetic/          Synthetic traffic / incident generator, OTel emitter
├── timeseries/          Span → time series extraction
├── pipeline.py          Cached pipeline: graph, detector, health, incidents
└── models.py            Shared dataclasses
tests/
deploy/                   OpenTelemetry Collector config
frontend/
├── src/components/      CausalGraph, RootCausePanel, Timeline, ReplayControls
├── src/App.tsx          Data loading, replay state, layout
└── src/api.ts           Typed API client
```

## Known limitations

- **Granger causality is a statistical proxy for causality, not proof.** It
  tests whether a service's past values help predict another's future
  values — a good approximation for time-lagged propagation effects between
  services, not a philosophical guarantee.
- **Requires a training baseline.** The causal graph and anomaly detector are
  both fit on a window of "normal" traffic; a new service or a major
  architecture change needs that baseline rebuilt.
- **Doesn't catch novel failure modes.** A causal relationship that has never
  occurred in the baseline window won't appear in the graph — this is
  complementary to traditional alerting, not a replacement for it.
- **Lags are a loose guide.** Learned Granger lags (4–8 min on the demo)
  overstate the true per-hop delay (2 min). The root cause scorer therefore
  uses onset *order* and treats lags only as an upper bound.
- **Single node.** SQLite and in-process caching suit one instance and a few
  hundred thousand spans per day. See [ARCHITECTURE.md](ARCHITECTURE.md#limitations)
  for what a production version would change.

## Project guide

[Business requirements](ENGINEERING.md#business-requirements) · [Architecture](ENGINEERING.md#architecture) · [SDLC](ENGINEERING.md#software-development-lifecycle) · [Future enhancements](ENGINEERING.md#future-enhancements)

The [MIT license](LICENSE) covers original contributions by Rupeshwar Rao. Other contributors retain their rights. Third-party code, course materials, datasets, media and dependencies remain subject to their respective terms.
