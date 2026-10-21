# Causeway architecture

How Causeway turns raw traces into "this service started it", and why each
statistical choice was made. For setup and the API, see the [README](README.md).

```
 instrumented services ──OTLP──▶ OTel Collector ──OTLP/HTTP──▶ POST /v1/traces
 (or the synthetic emitter)      (optional)                         │
                                                                    ▼
                                                        SpanRepository (SQLite, WAL)
                                                                    │
                    ┌──────────────── Pipeline (cached per dataset) ┴──────────────┐
                    │  1-minute series ─▶ Granger causal graph (baseline only)     │
                    │                 └─▶ Isolation Forest per service (baseline)  │
                    │                       └─▶ per-minute health ─▶ incidents     │
                    │  incident time ─▶ anomaly onsets ─▶ root cause scoring       │
                    └──────────────────────────────────────────────────────────────┘
                                                                    │
                                                    FastAPI JSON ─▶ React + D3 dashboard
```

## 1. Ingestion

**Endpoint.** `POST /v1/traces` implements the OTLP/HTTP receiver spec: binary
protobuf (the default for every OTel SDK exporter and the Collector's
`otlphttp` exporter) or OTLP/JSON, optionally gzip-compressed. Responses are an
empty `ExportTraceServiceResponse` in the request's encoding, so standard
exporters treat them as success. gRPC is left to the Collector, which
translates it; the repo ships a Collector config that does exactly that
([deploy/otel-collector.yaml](deploy/otel-collector.yaml)).

**Which spans count.** Only `SERVER` and `CONSUMER` spans, plus parentless entry
spans, are stored. These measure a service *doing work*. `CLIENT` spans would
double-count: a client span's duration includes the downstream service's time,
so a slow database would also show up as a slow caller. That would blur exactly
the distinction Causeway exists to make.

**Errors.** A span is an error if its OTel status is `ERROR`. If the status is
unset, a span is an error when its HTTP status code is 5xx, which mirrors the
OTel HTTP semantic conventions.

**Storage.** SQLite runs in WAL mode, with a busy timeout and serialized
writes. Exporters send batches concurrently while the pipeline reads. Without
WAL, a live backfill of 214k spans hit `database is locked` on about 40
batches, and the OTel exporter does not retry a 500, so those batches were
silently dropped. With WAL, all 214,202 spans land in about 45s.

## 2. Time series

Spans are bucketed into 1-minute windows per service, giving three series:
latency p99, error rate and throughput. Buckets with fewer than 5 spans
carry the previous value forward, because Granger tests can't handle gaps.

The analysis window covers the data actually present, up to
`CAUSEWAY_WINDOW_HOURS` (24h). Once data runs past that, the window slides
forward in whole minutes. The oldest `CAUSEWAY_BASELINE_HOURS` (22h) of the
window are the **baseline**: the period assumed to be normal, on which both
models are fit.

## 3. Causal graph: Granger causality

*Does knowing A's recent past improve the prediction of B's future, beyond
what B's own past already gives?* If so, A "Granger-causes" B. Between
services this is a reasonable stand-in for "A's behavior propagates to B with
a delay", which is what a cascading failure is.

For every ordered pair of services (A, B), every metric and every lag from 1
to 10 minutes:

1. **Stationarity.** An augmented Dickey-Fuller test runs on each series.
   Non-stationary series are first-differenced, because Granger tests on
   trending series produce spurious causality.
2. **F-test.** A restricted model (B's own lags) is compared with an
   unrestricted model (B's lags plus A's lags). The `ssr_ftest` p-value
   measures how much A's past helps.
3. **Bonferroni correction.** Five services give 20 ordered pairs × 3
   metrics × 10 lags = 600 tests, so the significance threshold is
   0.05 / 600 ≈ 8.3 × 10⁻⁵. Without the correction, about 30 edges would be
   expected from pure noise.
4. **Edge.** The lag with the smallest significant p-value becomes the edge's
   `lag_minutes`, with its F-statistic. Several significant metrics merge into
   one edge, whose `strength` is the sum of their F-statistics.

The graph is fit **only on the baseline**. It describes how the system
normally couples, which is the knowledge needed to explain an abnormal
period. The synthetic generator gives that baseline a real, weak, lagged
latency coupling along the call chain, so the graph has something genuine to
find. Without it, Granger would only discover the incident itself.

> **Lags are noisy.** The planted coupling has a 2-minute delay per hop, but
> the learned lags come out at 4–8 minutes, because the AR(1) smoothing
> spreads the signal across lags. The root-cause scorer therefore uses lags
> only as a loose upper bound (see §5).

## 4. Anomaly detection: Isolation Forest

There is one Isolation Forest per service (200 trees, 2% contamination),
trained on baseline windows with eight features: the three metrics, their
minute-over-minute deltas, the hour of day and the day of week. The deltas
matter: 500 ms might be normal for a service, but a jump from 50 ms to 500 ms
is not. Isolation Forest is unsupervised (it needs no labeled incidents),
handles small data, and scores a full day in one vectorized pass.

**Health.** At 2% contamination, about one baseline minute in fifty is flagged
anyway. So a single anomalous minute is only `degraded`. Two or more
consecutive anomalous minutes make it `critical`.

**Incidents** are runs after the baseline where any service is critical. Gaps
of 5 minutes or less are merged. Each incident is backed up to its first
anomalous minute, so it starts at onset rather than at confirmation.

## 5. Root cause scoring

Input: the causal graph, plus each service's **anomaly onset**: the first
minute of a *sustained* anomaly (two or more consecutive anomalous minutes)
starting within 15 minutes after the incident time. Lone anomalous minutes
are ignored. At 2% contamination they are routine noise, and one landing just
before a service's real failure would make it look like it failed earlier
than it did, scrambling the order the scorer relies on.

**Candidates are anomalous services only.** A service that never misbehaved
cannot be the root cause, however many edges leave it. (An earlier version
walked to any graph ancestor. On a single-service blip, that blamed a healthy
upstream service.)

For a candidate R, every other anomalous service d that is reachable from R in
the graph gets a support value:

```
support(R → d) = path_strength × timing

path_strength  = Π over the strongest path (≤ 5 hops) of  F / (F + 5)
timing         = 0                      if d went anomalous before R  (R can't have caused it)
                 0.5                    if in the same minute         (consistent with either direction)
                 1                      if d followed within the path's learned lag
                 exp(−excess / lag)     if d followed later than that
```

```
score(R) = (1 + Σ support) / n_anomalous  ×  precedence(R)
precedence(R) = fraction of the other anomalous services that did not fail before R
```

`F / (F + 5)` maps an F-statistic into (0, 1), with F = 5 at half strength.
Path strengths therefore decay with distance and stay comparable across
paths. The old score was a raw product of F-statistics, which grew with path
length and reported 99% for nearly everything.

The score is in (0, 1] and is reported as **confidence**: 1.0 would mean R
failed first and strongly explains every other anomalous service. On the
planted cascade, `db-pool` scores 0.78 and explains all four downstream
services. The runner-up is `auth-service` at 0.49.

**Why timing matters.** The learned graph contains cycle edges, such as
`payment-service → db-pool`, a throughput feedback loop. By graph structure
alone, `payment-service` could explain `db-pool`. Its onset is 4 minutes
*after* db-pool's, so timing zeroes that support, and precedence halves
payment-service's score.

**Outcomes:**
- `ROOT_CAUSE_IDENTIFIED`: the top candidate, with the strongest path to the
  latest-onset service it explains as the displayed causal chain.
- `INDEPENDENT_FAILURES`: several anomalous services, none explaining any
  other (suspect shared infrastructure).
- `NO_ANOMALY`: no service was anomalous.

## 6. Pipeline caching and live data

Building the Granger graph means hundreds of regressions, about 15 s for five
services. `Pipeline` therefore computes each artifact lazily, once per
dataset, behind a per-artifact lock. A slow graph build never blocks cheap
requests such as health.

With OTLP data arriving continuously:

- Each ingest marks the pipeline stale. A replacement is built at most every
  `CAUSEWAY_REFRESH_SECONDS` (30 s).
- The replacement **inherits the graph and detector** when the baseline they
  were fit on is complete, and the window has moved less than an hour. A
  sliding window therefore retrains at most hourly instead of every refresh.
  While the baseline is still filling up, models are always refit.
- `/api/overview` reports the `data_version` the *current pipeline* reflects,
  not the latest ingest. The dashboard polls it and offers a reload only once
  a refreshed analysis actually exists, so a reload never shows stale data.

## 7. Deployment

- **`Dockerfile`**: a multi-stage build. Node builds the dashboard; uv installs
  the locked Python dependencies. A single non-root image serves the API and
  the dashboard on `$PORT`, and can also run the trace emitter.
- **`docker-compose.yml`**: Causeway, an OpenTelemetry Collector and the
  synthetic emitter. The emitter backfills 24 h of history through the OTel
  SDK (so it goes through the real ingestion path), then streams live traffic
  every minute.
- **`render.yaml`**: a one-click public demo on Render's free tier. Its disk
  is ephemeral, so `CAUSEWAY_SEED_ON_START=1` reseeds the demo on every boot.
- **CI** ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs every
  test, including the slow end-to-end pipeline tests, type-checks and builds
  the dashboard, then builds the Docker image and smoke-tests it.

## Limitations

- **Granger causality is predictive, not interventional.** A hidden common
  cause (shared host, shared network) that drives two services with different
  delays can produce an edge between them.
- **The baseline must be normal.** An incident inside the baseline window is
  learned as normal coupling and as normal anomaly-detector behavior.
- **New failure paths are invisible.** A dependency that never coupled during
  the baseline has no edge. Its failure surfaces as `INDEPENDENT_FAILURES`
  rather than as a chain.
- **Single node.** SQLite and in-process caching suit one instance and a few
  hundred thousand spans a day. A production version would put spans in a
  columnar or time-series store (TimescaleDB, ClickHouse), and pre-aggregate
  the per-minute series at ingest instead of re-reading spans.
- **Synthetic traces don't carry context across services.** The emitter's
  spans are independent root spans per service. Causeway doesn't use trace
  parentage, but a real trace graph could complement Granger edges with
  observed call edges.
