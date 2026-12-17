"""OpenTelemetry set-up (section 7 / Phase 11).

* APPLICATIONINSIGHTS_CONNECTION_STRING set  -> Azure Monitor distro (traces, metrics, logs)
* OTEL_EXPORTER_OTLP_ENDPOINT set            -> OTLP exporter (local collector)
* neither                                    -> in-process SDK only (ids for log correlation)

The service name becomes the cloud role name on the application map."""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any

from opentelemetry import metrics, propagate, trace
from opentelemetry.trace import Status, StatusCode

_configured = False
log = logging.getLogger("sh")


_URL_KEYS = ("http.url", "url.full", "http.target")


try:
    from opentelemetry.sdk.trace import SpanProcessor as _SpanProcessor
except ImportError:  # pragma: no cover
    _SpanProcessor = object


class RedactUrlQueryProcessor(_SpanProcessor):
    """Span processor: drop query strings from URL attributes when a span starts.

    Query strings can carry personal data (e.g. GET /patients?q=<name>); the path alone is enough for
    dashboards. Runs before any exporter (Azure Monitor or OTLP), so nothing downstream sees the query.
    """

    @staticmethod
    def _redact(span) -> None:
        attrs = getattr(span, "attributes", None) or {}
        for key in _URL_KEYS:
            val = attrs.get(key)
            if isinstance(val, str) and "?" in val:
                span.set_attribute(key, val.split("?", 1)[0])
        if attrs.get("url.query"):
            span.set_attribute("url.query", "[redacted]")

    def on_start(self, span, parent_context=None) -> None:
        self._redact(span)

    def _on_ending(self, span) -> None:
        # attributes such as http.url are added after start; the span is still writable here
        self._redact(span)


def setup_telemetry(service_name: str) -> None:
    global _configured
    if _configured:
        return
    _configured = True
    os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
    cs = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    try:
        if cs:
            from azure.monitor.opentelemetry import configure_azure_monitor

            configure_azure_monitor(
                connection_string=cs,
                logger_name="sh",  # structured app logs + audit logger
                enable_live_metrics=True,
                span_processors=[RedactUrlQueryProcessor()],
            )
        else:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider

            resource = Resource.create({"service.name": service_name})
            provider = TracerProvider(resource=resource)
            provider.add_span_processor(RedactUrlQueryProcessor())
            # OTLP/HTTP (the OpenTelemetry Collector in docker-compose.observability.yml). The exporters
            # read OTEL_EXPORTER_OTLP_ENDPOINT themselves (http://host:4318).
            if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
                try:
                    from opentelemetry import metrics
                    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                    from opentelemetry.sdk.metrics import MeterProvider
                    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
                    from opentelemetry.sdk.trace.export import BatchSpanProcessor

                    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
                    metrics.set_meter_provider(MeterProvider(
                        resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())]))
                except ImportError:
                    log.warning("otlp.exporter.missing")
            trace.set_tracer_provider(provider)
        try:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor().instrument()
        except Exception:
            pass
    except Exception:  # telemetry must never stop the service
        log.exception("telemetry.setup_failed", extra={"error_code": "CONFIG_ERROR"})


def instrument_app(app) -> None:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="health,ready")
    except Exception:
        pass


def instrument_engine(engine) -> None:
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument(engine=engine)
    except Exception:
        pass


tracer = trace.get_tracer("smarthospital")
meter = metrics.get_meter("smarthospital")


class _Metrics:
    """Catalogue of custom metrics (section 7.3). Created lazily so the meter
    provider configured at start-up is used."""

    COUNTERS = [
        "sh.appointments.booked", "sh.appointments.noshow", "sh.lab.critical_alerts",
        "sh.prescriptions.issued", "sh.pharmacy.stock_low", "sh.invoices.generated",
        "sh.events.published", "sh.events.consumed", "sh.events.dead_lettered", "sh.agent.runs",
        "sh.agent.guardrail_blocks", "sh.agent.approvals", "sh.llm.tokens", "sh.llm.errors",
        "sh.auth.failures", "sh.circuit_breaker.events", "sh.notifications.sent",
    ]
    HISTOGRAMS = [
        "sh.opd.wait_ms", "sh.lab.turnaround_ms", "sh.events.latency_ms", "sh.agent.duration_ms",
        "sh.agent.approval_wait_ms",
    ]

    def __init__(self) -> None:
        self._inst: dict[str, Any] = {}

    def _get(self, name: str):
        if name not in self._inst:
            m = metrics.get_meter("smarthospital")
            if name in self.HISTOGRAMS:
                self._inst[name] = m.create_histogram(name, unit="ms")
            else:
                self._inst[name] = m.create_counter(name)
        return self._inst[name]

    def add(self, name: str, value: float = 1, **dims: str) -> None:
        try:
            self._get(name).add(value, {k: str(v) for k, v in dims.items()})
        except Exception:
            pass

    def record(self, name: str, value: float, **dims: str) -> None:
        try:
            self._get(name).record(value, {k: str(v) for k, v in dims.items()})
        except Exception:
            pass

    def gauge(self, name: str, callback) -> None:
        """callback() -> list[(value, dims)]"""
        from opentelemetry.metrics import Observation

        def _cb(_options):
            try:
                return [Observation(v, d) for v, d in callback()]
            except Exception:
                return []

        metrics.get_meter("smarthospital").create_observable_gauge(name, callbacks=[_cb])


M = _Metrics()


@contextmanager
def span(name: str, context=None, **attrs: Any):
    """Start a custom span; attributes must not contain personal data."""
    t = trace.get_tracer("smarthospital")
    with t.start_as_current_span(name, context=context) as s:
        for k, v in attrs.items():
            if v is not None:
                s.set_attribute(k, v if isinstance(v, (str, int, float, bool)) else str(v))
        try:
            yield s
        except Exception as exc:
            s.set_status(Status(StatusCode.ERROR))
            code = getattr(exc, "code", None)
            if code:
                s.set_attribute("error_code", code)
            raise


def current_traceparent() -> str | None:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def context_from_traceparent(traceparent: str | None):
    if not traceparent:
        return None
    return propagate.extract({"traceparent": traceparent})


def inject_headers(headers: dict[str, str]) -> dict[str, str]:
    propagate.inject(headers)
    return headers
