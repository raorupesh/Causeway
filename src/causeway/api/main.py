from __future__ import annotations

import hmac
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from causeway.db.repository import SpanRepository
from causeway.ingest import otlp
from causeway.pipeline import NoDataError, Pipeline, SeriesBundle
from causeway.synthetic.generator import generate_incident, generate_normal_traffic


@asynccontextmanager
async def _lifespan(_: FastAPI):
    # A hosted demo on ephemeral storage comes back up empty after every
    # restart; CAUSEWAY_SEED_ON_START=1 reseeds it in the background.
    if SEED_ON_START and repo.get_time_range() is None:
        threading.Thread(target=lambda: (seed_demo(), get_pipeline().warm()), daemon=True).start()
    yield


app = FastAPI(title="Causeway", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("CAUSEWAY_CORS_ORIGINS", "*").split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)

repo = SpanRepository(os.environ.get("CAUSEWAY_DB", "causeway.db"))

DEMO_SERVICES = ["db-pool", "auth-service", "payment-service", "cart-service", "notification-service"]
DEMO_HOURS = 24
DEMO_BASELINE_HOURS = 22
# Analysis window, and the oldest part of it used as the causal-graph /
# anomaly-detector baseline. The defaults match the demo dataset.
TOTAL_HOURS = int(os.environ.get("CAUSEWAY_WINDOW_HOURS", 24))
NORMAL_HOURS = int(os.environ.get("CAUSEWAY_BASELINE_HOURS", 22))
# After OTLP ingestion, rebuild derived data at most this often.
REFRESH_SECONDS = float(os.environ.get("CAUSEWAY_REFRESH_SECONDS", 30))
# Demo seeding wipes the store; disable it on a deployment fed by real traces.
ALLOW_DEMO_SEED = os.environ.get("CAUSEWAY_ALLOW_DEMO_SEED", "1") != "0"
SEED_ON_START = os.environ.get("CAUSEWAY_SEED_ON_START", "0") == "1"
# Seeding is CPU-heavy; on a public demo, don't let it be triggered in a loop.
SEED_COOLDOWN_SECONDS = float(os.environ.get("CAUSEWAY_SEED_COOLDOWN_SECONDS", 60))
# When set, /v1/traces requires "Authorization: Bearer <token>". Exporters
# send it via OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <token>".
INGEST_TOKEN = os.environ.get("CAUSEWAY_INGEST_TOKEN") or None

_pipeline: Pipeline | None = None
_pipeline_lock = threading.Lock()
_pipeline_built_at = 0.0
_stale = False  # spans ingested since _pipeline was created
_seed_lock = threading.Lock()
_last_seed_at: float | None = None
# Bumped on every seed / ingest; the dashboard polls it to offer a reload.
data_version = 0


def get_pipeline() -> Pipeline:
    """The pipeline cache is tied to the current repo, so swapping `repo`
    (as the tests do) or reseeding always starts from a fresh cache.

    After OTLP ingestion the pipeline is replaced at most every
    REFRESH_SECONDS; the replacement keeps the causal graph and detector
    when the baseline window they were fit on has not changed."""
    global _pipeline, _pipeline_built_at, _stale
    with _pipeline_lock:
        if _pipeline is None or _pipeline.repo is not repo:
            _pipeline = _new_pipeline()
        elif _stale and time.monotonic() - _pipeline_built_at >= REFRESH_SECONDS:
            _pipeline = _new_pipeline(previous=_pipeline)
        return _pipeline


def _new_pipeline(previous: Pipeline | None = None) -> Pipeline:
    global _pipeline_built_at, _stale
    _pipeline_built_at = time.monotonic()
    _stale = False
    pipeline = Pipeline(repo, total_hours=TOTAL_HOURS, normal_hours=NORMAL_HOURS, previous=previous)
    pipeline.data_version = data_version
    return pipeline


def _data_changed(reset: bool) -> None:
    global _pipeline, _stale, data_version
    with _pipeline_lock:
        data_version += 1
        if reset:
            _pipeline = None
        else:
            _stale = True


@app.exception_handler(NoDataError)
def _no_data_handler(_: Request, exc: NoDataError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def _parse_time(value: str, name: str) -> datetime:
    """Parse an ISO timestamp into naive UTC (the representation spans use)."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, f"{name} must be an ISO-8601 timestamp")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _range(bundle: SeriesBundle, start: str | None, end: str | None) -> tuple[int, int]:
    start_idx = bundle.index_of(_parse_time(start, "start")) if start else 0
    end_idx = (
        bundle.index_of(_parse_time(end, "end")) + 1 if end else len(bundle.timestamps)
    )
    if end_idx <= start_idx:
        raise HTTPException(422, "end must be after start")
    return start_idx, end_idx


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/traces")
async def ingest_otlp_traces(request: Request, background_tasks: BackgroundTasks):
    """OTLP/HTTP trace receiver (protobuf or JSON, optionally gzipped).

    Point an OpenTelemetry SDK exporter or Collector `otlphttp` exporter at
    this server: OTEL_EXPORTER_OTLP_ENDPOINT=http://<host>:8000"""
    _check_ingest_token(request)
    body = await _read_body(request, otlp.MAX_REQUEST_BYTES)
    try:
        data = otlp.decompress(body, request.headers.get("content-encoding"))
        result = otlp.decode(data, request.headers.get("content-type"))
    except otlp.OtlpDecodeError as exc:
        status = 415 if "unsupported" in str(exc) else 400
        raise HTTPException(status, str(exc))

    if result.spans:
        await run_in_threadpool(repo.insert_spans, result.spans)
        _data_changed(reset=False)
        background_tasks.add_task(lambda: get_pipeline().warm(graph=False))

    content, media_type = otlp.success_response(request.headers.get("content-type"))
    return Response(content=content, media_type=media_type)


def _check_ingest_token(request: Request) -> None:
    if INGEST_TOKEN is None:
        return
    supplied = request.headers.get("authorization", "")
    if not hmac.compare_digest(supplied.encode(), f"Bearer {INGEST_TOKEN}".encode()):
        raise HTTPException(401, "Missing or invalid ingest token")


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, refusing anything over `limit` bytes before it is
    all in memory."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "Request body too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "Request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/demo/seed")
def seed_demo_data(background_tasks: BackgroundTasks):
    """Generate synthetic normal traffic plus a planted cascading incident
    and store it, so the pipeline can be exercised without a real tracing
    backend. The causal graph is then precomputed in the background."""
    global _last_seed_at
    if not ALLOW_DEMO_SEED:
        raise HTTPException(403, "Demo seeding is disabled on this server")
    if not _seed_lock.acquire(blocking=False):
        raise HTTPException(429, "Demo data is already being generated")
    try:
        now = time.monotonic()
        if _last_seed_at is not None and now - _last_seed_at < SEED_COOLDOWN_SECONDS:
            wait = int(SEED_COOLDOWN_SECONDS - (now - _last_seed_at)) + 1
            raise HTTPException(429, f"Demo data was just regenerated; try again in {wait}s")
        result = seed_demo()
        _last_seed_at = time.monotonic()
    finally:
        _seed_lock.release()
    background_tasks.add_task(get_pipeline().warm)
    return result


def seed_demo() -> dict:
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    window_start = now_utc - timedelta(hours=DEMO_HOURS)
    incident_time = window_start + timedelta(hours=DEMO_BASELINE_HOURS)

    spans = generate_normal_traffic(
        DEMO_SERVICES, hours=DEMO_HOURS, start=window_start, dependency_chain=DEMO_SERVICES
    )
    spans += generate_incident(
        DEMO_SERVICES,
        start_time=incident_time,
        root_cause_service="db-pool",
        downstream_chain=["auth-service", "payment-service", "cart-service", "notification-service"],
    )

    repo.reset()
    repo.insert_spans(spans)
    _data_changed(reset=True)

    return {
        "services": DEMO_SERVICES,
        "window_start": window_start.isoformat(),
        "incident_time": incident_time.isoformat(),
        "span_count": len(spans),
    }


@app.get("/api/overview")
def get_overview():
    """Everything the dashboard needs to lay out its time axis, plus whether
    the (slow) causal graph has finished building yet."""
    if repo.get_time_range() is None:
        return {"seeded": False, "data_version": data_version, "demo_seed": ALLOW_DEMO_SEED}

    pipeline = get_pipeline()
    bundle = pipeline.bundle()
    return {
        "seeded": True,
        # The version this pipeline reflects, not the latest ingest: with
        # refresh throttling, a reload only shows new data once this changes.
        "data_version": pipeline.data_version,
        "demo_seed": ALLOW_DEMO_SEED,
        "services": sorted(bundle.series),
        "window_start": bundle.window_start.isoformat(),
        "window_end": bundle.window_end.isoformat(),
        "baseline_end": pipeline.baseline_end.isoformat(),
        "default_incident_time": pipeline.baseline_end.isoformat(),
        "bucket_minutes": 1,
        "graph_ready": pipeline.is_ready("graph"),
    }


@app.get("/api/causal-graph")
def get_causal_graph():
    graph = get_pipeline().graph()
    return {
        "nodes": list(graph.nodes),
        "edges": [{"source": u, "target": v, **data} for u, v, data in graph.edges(data=True)],
    }


@app.get("/api/root-cause")
def get_root_cause(incident_time: str | None = None):
    pipeline = get_pipeline()
    incident_dt = (
        _parse_time(incident_time, "incident_time") if incident_time else pipeline.baseline_end
    )
    # Snap to the 1-minute bucket: reports are cached per incident time, so
    # arbitrary timestamps would otherwise grow the cache without bound.
    bundle = pipeline.bundle()
    incident_dt = bundle.timestamps[bundle.index_of(incident_dt)]
    report = pipeline.root_cause(incident_dt)

    return {
        "status": report.status,
        "incident_time": incident_dt.isoformat(),
        "root_cause": report.root_cause,
        "confidence": report.confidence,
        "causal_chain": report.causal_chain,
        "anomalous_services": report.anomalous_services,
        "explained_services": report.explained_services,
        "total_propagation_minutes": report.total_propagation_minutes,
        "message": report.message,
    }


def _service_payload(pipeline: Pipeline, service: str, start_idx: int, end_idx: int) -> dict:
    ts = pipeline.bundle().series[service]
    health = pipeline.health()
    return {
        "latency_p99": [round(float(v), 2) for v in ts.latency_p99[start_idx:end_idx]],
        "error_rate": [round(float(v), 4) for v in ts.error_rate[start_idx:end_idx]],
        "throughput": [float(v) for v in ts.throughput[start_idx:end_idx]],
        "anomaly_score": [
            round(float(v), 4) for v in health.decision[service][start_idx:end_idx]
        ],
        "health": health.status[service][start_idx:end_idx],
    }


@app.get("/api/timeseries")
def get_timeseries(start: str | None = None, end: str | None = None):
    """Per-minute metrics and health for every service in [start, end].

    anomaly_score is the Isolation Forest decision function: negative is
    anomalous. health is healthy / degraded / critical."""
    pipeline = get_pipeline()
    bundle = pipeline.bundle()
    start_idx, end_idx = _range(bundle, start, end)
    return {
        "timestamps": [t.isoformat() for t in bundle.timestamps[start_idx:end_idx]],
        "services": {
            s: _service_payload(pipeline, s, start_idx, end_idx) for s in sorted(bundle.series)
        },
    }


@app.get("/api/services/{service}/timeseries")
def get_service_timeseries(service: str, start: str | None = None, end: str | None = None):
    pipeline = get_pipeline()
    bundle = pipeline.bundle()
    if service not in bundle.series:
        raise HTTPException(404, f"Unknown service: {service}")
    start_idx, end_idx = _range(bundle, start, end)
    return {
        "service": service,
        "timestamps": [t.isoformat() for t in bundle.timestamps[start_idx:end_idx]],
        **_service_payload(pipeline, service, start_idx, end_idx),
    }


@app.get("/api/health")
def get_health(at: str | None = None):
    """Health of every service at a single point in time (defaults to the
    latest minute). The dashboard uses this to color graph nodes."""
    pipeline = get_pipeline()
    bundle = pipeline.bundle()
    idx = bundle.index_of(_parse_time(at, "at")) if at else len(bundle.timestamps) - 1
    health = pipeline.health()
    return {
        "at": bundle.timestamps[idx].isoformat(),
        "services": {
            s: {
                "status": health.status[s][idx],
                "anomaly_score": round(float(health.decision[s][idx]), 4),
            }
            for s in sorted(bundle.series)
        },
    }


@app.get("/api/incidents")
def get_incidents():
    """Incidents detected after the baseline window: stretches where at
    least one service is critical."""
    return {
        "incidents": [
            {"start": i.start.isoformat(), "end": i.end.isoformat(), "services": i.services}
            for i in get_pipeline().incidents()
        ]
    }


# Serve the built dashboard (frontend/dist) from the same origin when present,
# so `uvicorn causeway.api.main:app` alone is enough for a demo.
_frontend_dist = Path(
    os.environ.get(
        "CAUSEWAY_FRONTEND_DIST", Path(__file__).resolve().parents[3] / "frontend" / "dist"
    )
)
if _frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=_frontend_dist, html=True), name="frontend")
