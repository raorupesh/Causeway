"""Decode OTLP/HTTP trace export requests into Causeway spans.

Accepts both encodings the OTLP/HTTP spec defines for POST /v1/traces:
binary protobuf (``application/x-protobuf``, what OTel SDK exporters and the
Collector's ``otlphttp`` exporter send by default) and JSON
(``application/json``), optionally gzip-compressed.

Only spans that measure a service handling work are kept: SERVER and
CONSUMER spans, plus entry spans with no parent. CLIENT and INTERNAL spans
would double-count a service's latency (a client span's duration includes
the downstream call).
"""

from __future__ import annotations

import gzip
import json
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Span as OtlpSpan
from opentelemetry.proto.trace.v1.trace_pb2 import Status

from causeway.models import Span

PROTOBUF = "application/x-protobuf"
JSON = "application/json"
MAX_REQUEST_BYTES = 16 * 1024 * 1024  # as sent, possibly compressed
MAX_BODY_BYTES = 64 * 1024 * 1024  # decompressed

_KEPT_KINDS = {OtlpSpan.SPAN_KIND_SERVER, OtlpSpan.SPAN_KIND_CONSUMER}
_STATUS_ATTRIBUTES = ("http.response.status_code", "http.status_code", "rpc.grpc.status_code")


class OtlpDecodeError(ValueError):
    pass


@dataclass
class DecodeResult:
    spans: list[Span] = field(default_factory=list)
    skipped: int = 0  # well-formed spans that don't measure service work


def decompress(body: bytes, content_encoding: str | None) -> bytes:
    encoding = (content_encoding or "").strip().lower()
    if encoding in ("", "identity"):
        data = body
    elif encoding == "gzip":
        try:
            d = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
            data = d.decompress(body, MAX_BODY_BYTES + 1)
        except (zlib.error, gzip.BadGzipFile) as exc:
            raise OtlpDecodeError(f"invalid gzip body: {exc}") from exc
    else:
        raise OtlpDecodeError(f"unsupported Content-Encoding: {content_encoding}")
    if len(data) > MAX_BODY_BYTES:
        raise OtlpDecodeError("request body too large")
    return data


def media_type(content_type: str | None) -> str:
    return (content_type or PROTOBUF).split(";")[0].strip().lower()


def decode(body: bytes, content_type: str | None) -> DecodeResult:
    kind = media_type(content_type)
    if kind == PROTOBUF:
        return _decode_protobuf(body)
    if kind == JSON:
        return _decode_json(body)
    raise OtlpDecodeError(f"unsupported Content-Type: {content_type}")


def success_response(content_type: str | None) -> tuple[bytes, str]:
    """An empty ExportTraceServiceResponse in the request's encoding."""
    if media_type(content_type) == JSON:
        return b"{}", JSON
    return ExportTraceServiceResponse().SerializeToString(), PROTOBUF


# -- protobuf ---------------------------------------------------------------


def _decode_protobuf(body: bytes) -> DecodeResult:
    request = ExportTraceServiceRequest()
    try:
        request.ParseFromString(body)
    except DecodeError as exc:
        raise OtlpDecodeError(f"invalid protobuf body: {exc}") from exc

    result = DecodeResult()
    for resource_spans in request.resource_spans:
        resource_attrs = {kv.key: _pb_value(kv.value) for kv in resource_spans.resource.attributes}
        service = str(resource_attrs.get("service.name") or "unknown_service")
        for scope_spans in resource_spans.scope_spans:
            for s in scope_spans.spans:
                attrs = {kv.key: _pb_value(kv.value) for kv in s.attributes}
                span = _make_span(
                    service=service,
                    trace_id=s.trace_id.hex(),
                    span_id=s.span_id.hex(),
                    parent_span_id=s.parent_span_id.hex(),
                    name=s.name,
                    kind=s.kind,
                    start_ns=s.start_time_unix_nano,
                    end_ns=s.end_time_unix_nano,
                    status_code=s.status.code,
                    attributes=attrs,
                )
                _collect(result, span)
    return result


def _pb_value(value) -> object:
    which = value.WhichOneof("value")
    if which is None:
        return None
    if which == "array_value":
        return [_pb_value(v) for v in value.array_value.values]
    if which == "kvlist_value":
        return {kv.key: _pb_value(kv.value) for kv in value.kvlist_value.values}
    return getattr(value, which)


# -- JSON -------------------------------------------------------------------
# OTLP/JSON differs from canonical protobuf JSON: trace/span ids are hex
# strings (not base64) and enums may be integers or names.


def _decode_json(body: bytes) -> DecodeResult:
    try:
        payload = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError) as exc:
        raise OtlpDecodeError(f"invalid JSON body: {exc}") from exc
    if not isinstance(payload, dict):
        raise OtlpDecodeError("JSON body must be an object")

    result = DecodeResult()
    try:
        for resource_spans in payload.get("resourceSpans") or []:
            resource = resource_spans.get("resource") or {}
            resource_attrs = _json_attrs(resource.get("attributes"))
            service = str(resource_attrs.get("service.name") or "unknown_service")
            for scope_spans in resource_spans.get("scopeSpans") or []:
                for s in scope_spans.get("spans") or []:
                    status = s.get("status") or {}
                    span = _make_span(
                        service=service,
                        trace_id=_json_id(s.get("traceId")),
                        span_id=_json_id(s.get("spanId")),
                        parent_span_id=_json_id(s.get("parentSpanId")),
                        name=s.get("name") or "",
                        kind=_json_enum(s.get("kind"), OtlpSpan.SpanKind),
                        start_ns=int(s.get("startTimeUnixNano") or 0),
                        end_ns=int(s.get("endTimeUnixNano") or 0),
                        status_code=_json_enum(status.get("code"), Status.StatusCode),
                        attributes=_json_attrs(s.get("attributes")),
                    )
                    _collect(result, span)
    except (AttributeError, TypeError, ValueError) as exc:
        raise OtlpDecodeError(f"malformed OTLP JSON: {exc}") from exc
    return result


def _json_id(value: object) -> str:
    if not value:
        return ""
    text = str(value).lower()
    int(text, 16)  # validates hex; raises ValueError otherwise
    return text


def _json_enum(value: object, enum) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, str) and not value.lstrip("-").isdigit():
        return enum.Value(value)
    return int(value)


def _json_attrs(attributes: object) -> dict:
    return {kv["key"]: _json_value(kv.get("value") or {}) for kv in attributes or []}


def _json_value(value: dict) -> object:
    if "stringValue" in value:
        return value["stringValue"]
    if "intValue" in value:
        return int(value["intValue"])  # int64 is a JSON string in OTLP
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "arrayValue" in value:
        return [_json_value(v) for v in value["arrayValue"].get("values") or []]
    if "kvlistValue" in value:
        return _json_attrs(value["kvlistValue"].get("values"))
    return None


# -- shared -----------------------------------------------------------------


def _collect(result: DecodeResult, span: Span | None) -> None:
    if span is None:
        result.skipped += 1
    else:
        result.spans.append(span)


def _make_span(
    *,
    service: str,
    trace_id: str,
    span_id: str,
    parent_span_id: str,
    name: str,
    kind: int,
    start_ns: int,
    end_ns: int,
    status_code: int,
    attributes: dict,
) -> Span | None:
    if not trace_id or not span_id:
        raise OtlpDecodeError("span is missing traceId or spanId")
    if kind not in _KEPT_KINDS and parent_span_id:
        return None
    if start_ns <= 0 or end_ns < start_ns:
        raise OtlpDecodeError(f"span {span_id} has invalid timestamps")

    http_status = _status_attribute(attributes)
    if status_code == Status.STATUS_CODE_ERROR:
        error = True
    elif status_code == Status.STATUS_CODE_OK:
        error = False
    else:  # unset: fall back to the HTTP status, as the OTel HTTP conventions do
        error = http_status is not None and http_status >= 500

    start = _from_unix_nanos(start_ns)
    end = _from_unix_nanos(end_ns)
    return Span(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id or None,
        service_name=service,
        operation_name=name,
        start_time=start,
        end_time=end,
        duration_ms=(end_ns - start_ns) / 1e6,
        status_code=http_status if http_status is not None else (500 if error else 200),
        error=error,
        attributes=attributes,
    )


def _status_attribute(attributes: dict) -> int | None:
    for key in _STATUS_ATTRIBUTES:
        value = attributes.get(key)
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            return int(value)
    return None


def _from_unix_nanos(ns: int) -> datetime:
    """Naive UTC, the representation every other Causeway component uses."""
    seconds, nanos = divmod(ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(
        tzinfo=None, microsecond=nanos // 1000
    )
