"""Structured logs, Prometheus metrics and optional OpenTelemetry traces."""
import json
import logging
import sys

from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram

from .config import settings

REQUESTS = Histogram("rehearsal_http_seconds", "API latency", ["method", "route", "status"])
JOBS = Counter("rehearsal_jobs_total", "Finished jobs", ["kind", "result"])
JOB_SECONDS = Histogram("rehearsal_job_seconds", "Job duration", ["kind"], buckets=(5, 10, 20, 40, 80, 160, 320))
QUEUE = Gauge("rehearsal_queue_depth", "Jobs waiting or running")
VERDICTS = Counter("rehearsal_verdicts_total", "Rehearsal verdicts", ["verdict"])
PROPOSALS = Counter("rehearsal_proposals_total", "Proposal outcomes", ["origin", "state"])
MODEL_CALLS = Counter("rehearsal_model_calls_total", "Model calls", ["provider", "ok"])
tracer = trace.get_tracer("rehearsal")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        out = {"time": self.formatTime(record), "level": record.levelname, "logger": record.name,
               "message": record.getMessage(), **getattr(record, "fields", {})}
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            out["trace_id"] = format(span.trace_id, "032x")
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup(service: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    if settings().otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(f"{settings().otlp_endpoint.rstrip('/')}/v1/traces")))
        trace.set_tracer_provider(provider)
