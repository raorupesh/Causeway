from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from causeway.db.repository import SpanRepository
from causeway.models import Span
from causeway.pipeline import CRITICAL, DEGRADED, HEALTHY, Pipeline, classify_health


def test_single_anomalous_minute_is_only_degraded():
    status = classify_health(np.array([False, True, False]))
    assert status == [HEALTHY, DEGRADED, HEALTHY]


def test_sustained_anomaly_escalates_to_critical():
    status = classify_health(np.array([False, True, True, True, False]))
    assert status == [HEALTHY, DEGRADED, CRITICAL, CRITICAL, HEALTHY]


def test_anomaly_at_first_minute_is_degraded():
    assert classify_health(np.array([True]))[0] == DEGRADED


def _spans(service: str, start: datetime, minutes: int, per_minute: int = 6) -> list[Span]:
    spans = []
    for m in range(minutes):
        for i in range(per_minute):
            t = start + timedelta(minutes=m, seconds=i * 5)
            spans.append(
                Span(
                    trace_id=f"{service}-{t.isoformat()}",
                    span_id="1",
                    parent_span_id=None,
                    service_name=service,
                    operation_name="op",
                    start_time=t,
                    end_time=t + timedelta(milliseconds=50),
                    duration_ms=50.0,
                    status_code=200,
                    error=False,
                )
            )
    return spans


def test_window_covers_only_the_data_present(tmp_path):
    repo = SpanRepository(str(tmp_path / "p.db"))
    start = datetime(2026, 1, 1, 12, 0)
    repo.insert_spans(_spans("svc", start, minutes=90))

    pipeline = Pipeline(repo, total_hours=24, normal_hours=22)
    bundle = pipeline.bundle()

    assert len(bundle.timestamps) == 90
    assert bundle.window_start == start
    # Less data than the baseline length: everything so far is baseline.
    assert pipeline.baseline_end == bundle.window_end


def test_window_slides_once_data_exceeds_total_hours(tmp_path):
    repo = SpanRepository(str(tmp_path / "p.db"))
    start = datetime(2026, 1, 1, 0, 0)
    repo.insert_spans(_spans("svc", start, minutes=150, per_minute=1))

    bundle = Pipeline(repo, total_hours=2, normal_hours=1).bundle()

    assert len(bundle.timestamps) == 120
    assert bundle.window_start == start + timedelta(minutes=30)


def test_refreshed_pipeline_keeps_models_when_baseline_is_unchanged(tmp_path):
    repo = SpanRepository(str(tmp_path / "p.db"))
    start = datetime(2026, 1, 1, 0, 0)
    repo.insert_spans(_spans("svc", start, minutes=70))
    first = Pipeline(repo, total_hours=2, normal_hours=1)
    detector = first.detector()

    repo.insert_spans(_spans("svc", start + timedelta(minutes=70), minutes=5))
    refreshed = Pipeline(repo, total_hours=2, normal_hours=1, previous=first)

    assert len(refreshed.bundle().timestamps) == 75
    assert refreshed.detector() is detector


def test_refreshed_pipeline_retrains_while_baseline_is_still_filling(tmp_path):
    repo = SpanRepository(str(tmp_path / "p.db"))
    start = datetime(2026, 1, 1, 0, 0)
    repo.insert_spans(_spans("svc", start, minutes=30))
    first = Pipeline(repo, total_hours=2, normal_hours=1)
    detector = first.detector()

    repo.insert_spans(_spans("svc", start + timedelta(minutes=30), minutes=5))
    refreshed = Pipeline(repo, total_hours=2, normal_hours=1, previous=first)

    assert refreshed.detector() is not detector


def test_anomaly_onset_ignores_a_lone_noise_minute():
    """A one-minute blip before the real failure must not count as the
    onset: it would put the service's failure too early and scramble the
    order root cause analysis relies on."""
    from causeway.detection.anomaly import IsolationForestDetector
    from causeway.models import AnomalyScore, ServiceTimeSeries

    start = datetime(2026, 1, 1, 12, 0)
    #               blip            sustained from minute 5
    flags = [False, True, False, False, False, True, True, True, False, False]
    ts = ServiceTimeSeries(
        service="svc",
        timestamps=[start + timedelta(minutes=i) for i in range(len(flags))],
        latency_p99=np.zeros(len(flags)),
        error_rate=np.zeros(len(flags)),
        throughput=np.zeros(len(flags)),
    )
    detector = IsolationForestDetector()
    detector.score = lambda service, w: AnomalyScore(
        service=service, is_anomalous=flags[int((w.timestamp - start).total_seconds() // 60)], score=0.0
    )

    onsets = detector.anomaly_onsets({"svc": ts}, start)
    assert onsets == {"svc": start + timedelta(minutes=5)}

    only_blips = [False, True, False, True, False, False, False, False, False, False]
    flags[:] = only_blips
    assert detector.anomaly_onsets({"svc": ts}, start) == {}
