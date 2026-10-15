from __future__ import annotations

import math
from datetime import datetime

import networkx as nx

from causeway.detection.anomaly import IsolationForestDetector
from causeway.models import RootCauseCandidate, RootCauseReport, ServiceTimeSeries

# Edge weight is F / (F + F_HALF): an F-statistic of F_HALF counts as half
# strength, and weights stay in (0, 1) so path strengths are comparable.
F_HALF = 5.0
MAX_PATH_LENGTH = 5
# Timing weight when a downstream service went anomalous in the same minute
# as the candidate: consistent with either direction, so only half credit.
SIMULTANEOUS_WEIGHT = 0.5


class RootCauseAnalyzer:
    """
    Given a causal graph (built from normal traffic), the services that
    went anomalous around an incident and *when* each one did, identifies
    the anomalous service that best explains the rest.

    Only anomalous services are candidates: a service that never misbehaved
    cannot be the root cause, however many causal edges leave it. For each
    candidate R, every other anomalous service d reachable from R in the
    graph is "explained" by R with support

        path_strength(R -> d) x timing(onset(d) - onset(R), learned lag)

    where path_strength is the product of normalized F-statistics along the
    strongest path, and timing is 0 if d went anomalous *before* R (R cannot
    have caused it), partial if simultaneous, 1 if d followed within the
    learned propagation lag, decaying if it followed much later. Then

        score(R) = (1 + sum of support) / n_anomalous x precedence(R)

    where precedence is the fraction of the other anomalous services that
    did not fail before R. The score is in (0, 1] and is reported as the
    confidence: 1.0 would mean R failed first and strongly explains every
    other anomalous service.

    Granger lags are noisy (the best-p-value lag, not the propagation
    delay), so timing mostly checks *order*, with the learned lag only as
    a loose upper bound.
    """

    def __init__(self, anomaly_detector: IsolationForestDetector):
        self.detector = anomaly_detector

    def analyze(
        self,
        causal_graph: nx.DiGraph,
        current_metrics: dict[str, ServiceTimeSeries],
        incident_time: datetime,
    ) -> RootCauseReport:
        onsets = self.detector.anomaly_onsets(current_metrics, incident_time)
        anomalous = sorted(onsets, key=lambda s: (onsets[s], s))

        if not anomalous:
            return RootCauseReport(status="NO_ANOMALY")

        scored = [self._score_candidate(causal_graph, r, onsets) for r in anomalous]
        scored.sort(key=lambda c: (-c[0].score, onsets[c[0].service], c[0].service))
        best, explained = scored[0]

        if len(anomalous) > 1 and not explained:
            return RootCauseReport(
                status="INDEPENDENT_FAILURES",
                anomalous_services=anomalous,
                all_candidates=[c for c, _ in scored[:5]],
                message="Multiple services failed independently — check shared infrastructure",
            )

        return RootCauseReport(
            status="ROOT_CAUSE_IDENTIFIED",
            root_cause=best.service,
            confidence=round(min(0.99, best.score), 4),
            causal_chain=self._build_chain(causal_graph, best.path),
            anomalous_services=anomalous,
            explained_services=sorted(explained, key=lambda s: (onsets[s], s)),
            total_propagation_minutes=best.total_lag,
            all_candidates=[c for c, _ in scored[:5]],
        )

    def _score_candidate(
        self, graph: nx.DiGraph, root: str, onsets: dict[str, datetime]
    ) -> tuple[RootCauseCandidate, list[str]]:
        others = [s for s in onsets if s != root]
        support_total = 0.0
        explained: list[str] = []
        # The chain shown to the user follows the furthest-reaching explained
        # service (latest onset), which is the full visible cascade.
        chain_path: list[str] = [root]
        chain_key: tuple[datetime, float] | None = None

        if root in graph:
            reachable = nx.descendants(graph, root)
            for target in others:
                if target not in reachable:
                    continue
                path, strength = self._strongest_path(graph, root, target)
                if not path:
                    continue
                delay = (onsets[target] - onsets[root]).total_seconds() / 60
                support = strength * self._timing(delay, self._total_lag(graph, path))
                if support <= 0:
                    continue
                support_total += support
                explained.append(target)
                key = (onsets[target], strength)
                if chain_key is None or key > chain_key:
                    chain_key, chain_path = key, path

        n_failed_before = sum(1 for s in others if onsets[s] < onsets[root])
        precedence = 1 - n_failed_before / len(others) if others else 1.0
        score = (1 + support_total) / len(onsets) * precedence

        candidate = RootCauseCandidate(
            service=root,
            score=score,
            path=chain_path,
            total_lag=self._total_lag(graph, chain_path),
        )
        return candidate, explained

    def _strongest_path(self, graph: nx.DiGraph, source: str, target: str) -> tuple[list[str], float]:
        best: list[str] = []
        best_strength = 0.0
        for path in nx.all_simple_paths(graph, source, target, cutoff=MAX_PATH_LENGTH):
            strength = self._path_strength(graph, path)
            if strength > best_strength:
                best, best_strength = path, strength
        return best, best_strength

    @staticmethod
    def _path_strength(graph: nx.DiGraph, path: list[str]) -> float:
        strength = 1.0
        for u, v in zip(path, path[1:]):
            f = max(graph[u][v]["f_statistic"], 0.0)
            strength *= f / (f + F_HALF)
        return strength

    @staticmethod
    def _timing(delay_minutes: float, learned_lag: int) -> float:
        if delay_minutes < 0:
            return 0.0
        if delay_minutes == 0:
            return SIMULTANEOUS_WEIGHT
        if delay_minutes <= learned_lag:
            return 1.0
        return math.exp(-(delay_minutes - learned_lag) / max(learned_lag, 1))

    @staticmethod
    def _total_lag(graph: nx.DiGraph, path: list[str]) -> int:
        return sum(graph[u][v]["lag_minutes"] for u, v in zip(path, path[1:]))

    @staticmethod
    def _build_chain(graph: nx.DiGraph, path: list[str]) -> list[dict]:
        return [
            {
                "source": u,
                "target": v,
                "lag_minutes": graph[u][v]["lag_minutes"],
                "f_statistic": graph[u][v]["f_statistic"],
                "metrics": graph[u][v]["metrics"],
            }
            for u, v in zip(path, path[1:])
        ]
