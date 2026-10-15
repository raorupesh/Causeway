"""Send synthetic traffic to Causeway as real OpenTelemetry traces.

Unlike POST /demo/seed, which writes spans straight into the store, this
emits them through the OpenTelemetry SDK and an OTLP/HTTP exporter, so the
whole ingestion path (SDK -> optional Collector -> /v1/traces -> pipeline)
is exercised exactly as it would be by an instrumented application.

    # backfill 24h of history with the planted incident, then keep streaming
    python -m causeway.synthetic.emitter --endpoint http://localhost:8000 --live

Requires the `demo` dependency group: `uv sync --group demo`.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone

import numpy as np
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

from causeway.models import Span
from causeway.synthetic.generator import _make_span, generate_incident, generate_normal_traffic

log = logging.getLogger("causeway.emitter")

SERVICES = ["db-pool", "auth-service", "payment-service", "cart-service", "notification-service"]
FLUSH_EVERY = 20_000


class OtlpEmitter:
    """One TracerProvider per service, since service.name is a resource
    attribute, all exporting to the same OTLP/HTTP endpoint."""

    def __init__(self, endpoint: str, services: list[str]):
        url = endpoint.rstrip("/") + "/v1/traces"
        self.providers: dict[str, TracerProvider] = {}
        self.tracers = {}
        for service in services:
            provider = TracerProvider(resource=Resource.create({"service.name": service}))
            provider.add_span_processor(
                BatchSpanProcessor(
                    OTLPSpanExporter(endpoint=url),
                    max_queue_size=FLUSH_EVERY * 2,
                    max_export_batch_size=2048,
                    schedule_delay_millis=1000,
                )
            )
            self.providers[service] = provider
            self.tracers[service] = provider.get_tracer("causeway.synthetic")
        self._since_flush = 0

    def emit(self, spans: list[Span]) -> None:
        for s in spans:
            span = self.tracers[s.service_name].start_span(
                s.operation_name,
                kind=SpanKind.SERVER,
                start_time=_unix_nanos(s.start_time),
                attributes={"http.response.status_code": s.status_code},
            )
            if s.error:
                span.set_status(Status(StatusCode.ERROR))
            span.end(end_time=_unix_nanos(s.end_time))
            self._since_flush += 1
            if self._since_flush >= FLUSH_EVERY:
                self.flush()

    def flush(self) -> None:
        for provider in self.providers.values():
            provider.force_flush()
        self._since_flush = 0

    def shutdown(self) -> None:
        for provider in self.providers.values():
            provider.shutdown()


class LiveTraffic:
    """Normal traffic one minute at a time, with the same shape as the
    backfill: log-normal latency around 50ms, ~0.5% errors, a daytime peak,
    and each service's latency weakly following its upstream's."""

    LAG_MINUTES = 2  # same coupling lag as the backfill

    def __init__(self, services: list[str], seed: int = 1234, base_rps: float = 0.5):
        self.services = services
        self.rng = np.random.default_rng(seed)
        self.base_rps = base_rps
        self.own_load = {s: 0.0 for s in services}
        # Each service's combined load for the last LAG_MINUTES + 1 minutes.
        self.history = {s: deque([0.0] * (self.LAG_MINUTES + 1), maxlen=self.LAG_MINUTES + 1) for s in services}

    def minute(self, start: datetime) -> list[Span]:
        spans: list[Span] = []
        daily_factor = 1.5 if 9 <= start.hour <= 17 else 0.6
        upstream: str | None = None
        for service in self.services:
            self.own_load[service] = 0.9 * self.own_load[service] + self.rng.normal(0, 1.0)
            # upstream already appended this minute's value, so the oldest
            # entry of its history is its load LAG_MINUTES ago.
            upstream_load = self.history[upstream][0] if upstream else 0.0
            combined = self.own_load[service] + 0.6 * upstream_load
            self.history[service].append(combined)
            upstream = service

            base_latency_ms = max(50.0 + combined * 25.0, 5.0)
            for _ in range(self.rng.poisson(self.base_rps * 60 * daily_factor)):
                span_start = start + timedelta(seconds=float(self.rng.uniform(0, 60)))
                duration = float(self.rng.lognormal(mean=np.log(base_latency_ms), sigma=0.4))
                error = bool(self.rng.random() < 0.005)
                spans.append(_make_span(service, "handle_request", span_start, duration, error))
        return spans


def _unix_nanos(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1_000_000_000)


def _already_has_data(causeway_url: str) -> bool:
    try:
        with urllib.request.urlopen(causeway_url.rstrip("/") + "/api/overview", timeout=5) as r:
            return bool(json.load(r).get("seeded"))
    except OSError:
        return False


def backfill(emitter: OtlpEmitter, hours: int, baseline_hours: int, now: datetime) -> datetime:
    """Emit `hours` of history ending at `now`, with a cascading db-pool
    incident planted `baseline_hours` in. Returns the incident time."""
    window_start = now - timedelta(hours=hours)
    incident_time = window_start + timedelta(hours=baseline_hours)
    spans = generate_normal_traffic(SERVICES, hours=hours, start=window_start, dependency_chain=SERVICES)
    spans += generate_incident(
        SERVICES,
        start_time=incident_time,
        root_cause_service="db-pool",
        downstream_chain=SERVICES[1:],
    )
    spans.sort(key=lambda s: s.start_time)
    log.info("backfilling %d spans from %s (incident at %s)", len(spans), window_start, incident_time)
    started = time.monotonic()
    emitter.emit(spans)
    emitter.flush()
    log.info("backfill sent in %.1fs", time.monotonic() - started)
    return incident_time


def stream(emitter: OtlpEmitter, start: datetime) -> None:
    """Emit each minute of live traffic once that minute has passed."""
    traffic = LiveTraffic(SERVICES)
    minute = start
    while True:
        wait = (minute + timedelta(minutes=1) - _utcnow()).total_seconds()
        if wait > 0:
            time.sleep(wait)
        spans = traffic.minute(minute)
        emitter.emit(spans)
        emitter.flush()
        log.info("sent %d live spans for %s", len(spans), minute.strftime("%H:%M"))
        minute += timedelta(minutes=1)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--endpoint",
        default="http://localhost:8000",
        help="OTLP/HTTP base URL: Causeway itself, or a Collector's :4318 receiver",
    )
    parser.add_argument("--hours", type=int, default=24, help="hours of history to backfill")
    parser.add_argument(
        "--baseline-hours", type=int, default=22, help="hours of normal traffic before the incident"
    )
    parser.add_argument("--no-backfill", action="store_true", help="only stream live traffic")
    parser.add_argument("--live", action="store_true", help="keep streaming normal traffic every minute")
    parser.add_argument(
        "--causeway-url",
        help="skip the backfill if this Causeway server already has data (e.g. on container restart)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    emitter = OtlpEmitter(args.endpoint, SERVICES)
    now = _utcnow().replace(second=0, microsecond=0)
    try:
        if args.no_backfill or (args.causeway_url and _already_has_data(args.causeway_url)):
            log.info("skipping backfill")
        else:
            backfill(emitter, args.hours, args.baseline_hours, now)
        if args.live:
            stream(emitter, now)
    except KeyboardInterrupt:
        pass
    finally:
        emitter.shutdown()


if __name__ == "__main__":
    main()
