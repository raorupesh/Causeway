from __future__ import annotations

import gzip
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

from causeway.api import main as main_module
from causeway.db.repository import SpanRepository
from causeway.ingest import otlp

T0_NS = int(datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp() * 1e9)
TRACE_ID = bytes.fromhex("5b8efff798038103d269b633813fc60c")


def _kv(key: str, value) -> KeyValue:
    if isinstance(value, int):
        return KeyValue(key=key, value=AnyValue(int_value=value))
    return KeyValue(key=key, value=AnyValue(string_value=value))


def _pb_span(span_id: str, parent: str = "", kind=Span.SPAN_KIND_SERVER, status=0, attrs=None):
    return Span(
        trace_id=TRACE_ID,
        span_id=bytes.fromhex(span_id),
        parent_span_id=bytes.fromhex(parent) if parent else b"",
        name="GET /charge",
        kind=kind,
        start_time_unix_nano=T0_NS,
        end_time_unix_nano=T0_NS + 42_500_000,
        status=Status(code=status),
        attributes=[_kv(k, v) for k, v in (attrs or {}).items()],
    )


def _pb_request(service: str, spans: list[Span]) -> bytes:
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource={"attributes": [_kv("service.name", service)]},
                scope_spans=[ScopeSpans(spans=spans)],
            )
        ]
    )
    return request.SerializeToString()


def _json_request(spans: list[dict], service: str = "payment-service") -> bytes:
    return json.dumps(
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [{"key": "service.name", "value": {"stringValue": service}}]
                    },
                    "scopeSpans": [{"spans": spans}],
                }
            ]
        }
    ).encode()


def _json_span(**overrides) -> dict:
    span = {
        "traceId": TRACE_ID.hex(),
        "spanId": "eee19b7ec3c1b174",
        "name": "POST /pay",
        "kind": 2,
        "startTimeUnixNano": str(T0_NS),
        "endTimeUnixNano": str(T0_NS + 10_000_000),
    }
    span.update(overrides)
    return span


# -- decoding ----------------------------------------------------------------


def test_decodes_protobuf_server_span():
    body = _pb_request("payment-service", [_pb_span("eee19b7ec3c1b174", attrs={"http.response.status_code": 201})])

    result = otlp.decode(body, "application/x-protobuf")

    assert result.skipped == 0
    [span] = result.spans
    assert span.service_name == "payment-service"
    assert span.trace_id == TRACE_ID.hex()
    assert span.span_id == "eee19b7ec3c1b174"
    assert span.parent_span_id is None
    assert span.start_time == datetime(2026, 1, 1, 12, 0)
    assert span.duration_ms == pytest.approx(42.5)
    assert span.status_code == 201
    assert span.error is False


def test_client_and_internal_child_spans_are_skipped():
    body = _pb_request(
        "payment-service",
        [
            _pb_span("0000000000000001"),
            _pb_span("0000000000000002", parent="0000000000000001", kind=Span.SPAN_KIND_CLIENT),
            _pb_span("0000000000000003", parent="0000000000000001", kind=Span.SPAN_KIND_INTERNAL),
            # A parentless span of any kind is the entry point of the service's work.
            _pb_span("0000000000000004", kind=Span.SPAN_KIND_INTERNAL),
        ],
    )

    result = otlp.decode(body, "application/x-protobuf")

    assert [s.span_id for s in result.spans] == ["0000000000000001", "0000000000000004"]
    assert result.skipped == 2


@pytest.mark.parametrize(
    ("status", "attrs", "error"),
    [
        (Status.STATUS_CODE_ERROR, {}, True),
        (Status.STATUS_CODE_OK, {"http.response.status_code": 503}, False),
        (Status.STATUS_CODE_UNSET, {"http.response.status_code": 503}, True),
        (Status.STATUS_CODE_UNSET, {"http.status_code": 404}, False),
        (Status.STATUS_CODE_UNSET, {}, False),
    ],
)
def test_error_follows_span_status_then_http_status(status, attrs, error):
    body = _pb_request("svc", [_pb_span("0000000000000001", status=status, attrs=attrs)])
    assert otlp.decode(body, "application/x-protobuf").spans[0].error is error


def test_decodes_otlp_json_with_hex_ids_and_named_enums():
    body = _json_request(
        [
            _json_span(),
            _json_span(spanId="eee19b7ec3c1b175", kind="SPAN_KIND_SERVER", status={"code": "STATUS_CODE_ERROR"}),
            _json_span(spanId="eee19b7ec3c1b176", parentSpanId="eee19b7ec3c1b174", kind=3),
        ]
    )

    result = otlp.decode(body, "application/json; charset=utf-8")

    assert [s.span_id for s in result.spans] == ["eee19b7ec3c1b174", "eee19b7ec3c1b175"]
    assert result.spans[0].duration_ms == pytest.approx(10.0)
    assert result.spans[1].error is True
    assert result.skipped == 1


def test_missing_service_name_falls_back_to_unknown_service():
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [_json_span()]}]}]}).encode()
    assert otlp.decode(body, "application/json").spans[0].service_name == "unknown_service"


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"\xff\xff\xff", "application/x-protobuf"),
        (b"not json", "application/json"),
        (_json_request([_json_span(traceId="xyz")]), "application/json"),
        (_json_request([_json_span(endTimeUnixNano="1")]), "application/json"),
    ],
)
def test_malformed_requests_raise(body, content_type):
    with pytest.raises(otlp.OtlpDecodeError):
        otlp.decode(body, content_type)


def test_gzip_round_trip_and_unknown_encoding():
    raw = _json_request([_json_span()])
    assert otlp.decompress(gzip.compress(raw), "gzip") == raw
    with pytest.raises(otlp.OtlpDecodeError):
        otlp.decompress(raw, "br")


# -- endpoint ----------------------------------------------------------------


@pytest.fixture()
def client(tmp_path):
    main_module.repo = SpanRepository(db_path=str(tmp_path / "otlp.db"))
    return TestClient(main_module.app)


def test_endpoint_stores_protobuf_spans_and_answers_in_protobuf(client):
    version = client.get("/api/overview").json()["data_version"]
    body = gzip.compress(_pb_request("payment-service", [_pb_span("0000000000000001")]))

    response = client.post(
        "/v1/traces",
        content=body,
        headers={"content-type": "application/x-protobuf", "content-encoding": "gzip"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-protobuf"
    ExportTraceServiceResponse().ParseFromString(response.content)
    assert main_module.repo.count_spans() == 1
    overview = client.get("/api/overview").json()
    assert overview["seeded"] is True
    assert overview["services"] == ["payment-service"]
    assert overview["data_version"] == version + 1


def test_endpoint_accepts_json(client):
    response = client.post(
        "/v1/traces", content=_json_request([_json_span()]), headers={"content-type": "application/json"}
    )
    assert response.status_code == 200
    assert response.json() == {}
    assert main_module.repo.get_services() == ["payment-service"]


def test_endpoint_rejects_bad_requests(client):
    bad = client.post("/v1/traces", content=b"nope", headers={"content-type": "application/json"})
    assert bad.status_code == 400
    unsupported = client.post("/v1/traces", content=b"x", headers={"content-type": "text/plain"})
    assert unsupported.status_code == 415
    assert main_module.repo.count_spans() == 0


# -- round trip through the real OpenTelemetry SDK ---------------------------


def test_sdk_spans_encoded_by_the_official_exporter_decode_correctly():
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import SpanKind
    from opentelemetry.trace import Status as SdkStatus
    from opentelemetry.trace import StatusCode

    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "cart-service"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("POST /cart", kind=SpanKind.SERVER, start_time=T0_NS) as server:
        server.set_attribute("http.response.status_code", 503)
        server.set_status(SdkStatus(StatusCode.ERROR))
        with tracer.start_as_current_span("SELECT carts", kind=SpanKind.CLIENT):
            pass
        server.end(end_time=T0_NS + 250_000_000)

    body = encode_spans(exporter.get_finished_spans()).SerializeToString()
    result = otlp.decode(body, "application/x-protobuf")

    [span] = result.spans
    assert result.skipped == 1  # the CLIENT child span
    assert span.service_name == "cart-service"
    assert span.operation_name == "POST /cart"
    assert span.start_time == datetime(2026, 1, 1, 12, 0)
    assert span.duration_ms == pytest.approx(250.0)
    assert span.error is True
    assert span.status_code == 503


def test_emitter_live_traffic_has_the_backfill_shape():
    from causeway.synthetic.emitter import SERVICES, LiveTraffic

    traffic = LiveTraffic(SERVICES)
    spans = [s for m in range(5) for s in traffic.minute(datetime(2026, 1, 1, 12, m))]

    assert {s.service_name for s in spans} == set(SERVICES)
    # ~45 requests per service per minute during business hours
    assert 150 < len(spans) / 5 < 300
    assert all(datetime(2026, 1, 1, 12, 0) <= s.start_time < datetime(2026, 1, 1, 12, 5) for s in spans)


def test_endpoint_requires_the_ingest_token_when_configured(client, monkeypatch):
    monkeypatch.setattr(main_module, "INGEST_TOKEN", "s3cret")
    body = _json_request([_json_span()])
    headers = {"content-type": "application/json"}

    assert client.post("/v1/traces", content=body, headers=headers).status_code == 401
    wrong = {**headers, "authorization": "Bearer nope"}
    assert client.post("/v1/traces", content=body, headers=wrong).status_code == 401
    right = {**headers, "authorization": "Bearer s3cret"}
    assert client.post("/v1/traces", content=body, headers=right).status_code == 200
    assert main_module.repo.count_spans() == 1


def test_endpoint_rejects_oversized_bodies_before_decoding(client, monkeypatch):
    monkeypatch.setattr(otlp, "MAX_REQUEST_BYTES", 100)
    response = client.post(
        "/v1/traces", content=b"x" * 101, headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
