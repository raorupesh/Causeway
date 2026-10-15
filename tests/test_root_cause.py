from __future__ import annotations

from datetime import datetime, timedelta

import networkx as nx

from causeway.analysis.root_cause import RootCauseAnalyzer


T0 = datetime(2026, 1, 1)


class _StubDetector:
    """Reports fixed anomaly onsets, so root-cause scoring can be tested
    independent of Isolation Forest statistics. A list means every service
    went anomalous in that order, two minutes apart."""

    def __init__(self, anomalous: list[str] | dict[str, int]):
        if isinstance(anomalous, list):
            anomalous = {s: 2 * i for i, s in enumerate(anomalous)}
        self._onsets = {s: T0 + timedelta(minutes=m) for s, m in anomalous.items()}

    def anomaly_onsets(self, current_metrics, incident_time):
        return self._onsets


def _analyze(graph, anomalous):
    return RootCauseAnalyzer(_StubDetector(anomalous)).analyze(
        graph, current_metrics={}, incident_time=T0
    )


def _chain_graph() -> nx.DiGraph:
    graph = nx.DiGraph()
    edges = [
        ("db-pool", "auth-service", 2, 10.0),
        ("auth-service", "payment-service", 1, 8.0),
        ("payment-service", "cart-service", 2, 6.0),
    ]
    for source, target, lag, f_stat in edges:
        graph.add_edge(
            source,
            target,
            lag_minutes=lag,
            f_statistic=f_stat,
            p_value=0.001,
            strength=f_stat,
            metrics=["latency_p99"],
        )
    return graph


def test_identifies_the_service_that_started_a_cascade():
    graph = _chain_graph()

    report = _analyze(graph, ["db-pool", "auth-service", "payment-service", "cart-service"])

    assert report.status == "ROOT_CAUSE_IDENTIFIED"
    assert report.root_cause == "db-pool"
    assert [step["source"] for step in report.causal_chain] == ["db-pool", "auth-service", "payment-service"]
    assert report.explained_services == ["auth-service", "payment-service", "cart-service"]
    assert report.total_propagation_minutes == 5
    assert 0.5 < report.confidence < 0.99


def test_healthy_upstream_service_is_never_blamed():
    """Only cart-service misbehaved: its healthy ancestors are not candidates."""
    report = _analyze(_chain_graph(), ["cart-service"])

    assert report.status == "ROOT_CAUSE_IDENTIFIED"
    assert report.root_cause == "cart-service"
    assert report.causal_chain == []


def test_timing_rules_out_a_candidate_whose_effects_came_first():
    """A causal cycle makes both services ancestors of each other; the one
    that went anomalous first is the root cause."""
    graph = _chain_graph()
    graph.add_edge(
        "payment-service", "db-pool",
        lag_minutes=2, f_statistic=50.0, p_value=0.001, strength=50.0, metrics=["throughput"],
    )

    report = _analyze(graph, {"payment-service": 4, "db-pool": 0, "auth-service": 2})

    assert report.root_cause == "db-pool"
    scores = {c.service: c.score for c in report.all_candidates}
    assert scores["payment-service"] < scores["db-pool"]


def test_simultaneous_onset_gets_less_credit_than_ordered_onset():
    ordered = _analyze(_chain_graph(), {"db-pool": 0, "auth-service": 2})
    simultaneous = _analyze(_chain_graph(), {"db-pool": 0, "auth-service": 0})

    assert simultaneous.confidence < ordered.confidence


def test_no_anomaly_when_detector_finds_nothing():
    report = _analyze(_chain_graph(), [])

    assert report.status == "NO_ANOMALY"
    assert report.root_cause is None


def test_independent_failures_when_anomalous_services_have_no_common_ancestor():
    graph = nx.DiGraph()
    graph.add_node("isolated-a")
    graph.add_node("isolated-b")

    report = _analyze(graph, ["isolated-a", "isolated-b"])

    assert report.status == "INDEPENDENT_FAILURES"
    assert set(report.anomalous_services) == {"isolated-a", "isolated-b"}
