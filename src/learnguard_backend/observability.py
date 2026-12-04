"""M10 logging, metrics, and audit-report contracts."""

from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from time import perf_counter
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send


@dataclass
class EventRecord:
    event_name: str
    occurred_at: datetime
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunSummary:
    run_id: str
    status: str
    duration_seconds: float | None = None
    data_quality: dict[str, Any] = field(default_factory=dict)
    model_metrics: dict[str, Any] = field(default_factory=dict)
    slice_metrics: dict[str, Any] = field(default_factory=dict)
    failure_reason: str | None = None


class StructuredLogger:
    def log_event(self, event: EventRecord) -> None:
        """TODO: emit structured logs while excluding sensitive data."""
        raise NotImplementedError


_HTTP_LABELS = ("method", "route", "status")
_COUNTERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "learnguard_http_requests_total": ("HTTP requests.", _HTTP_LABELS),
    "learnguard_http_request_errors_total": ("HTTP requests answered 5xx.", _HTTP_LABELS),
    "learnguard_llm_calls_total": ("llm_calls rows by status.", ("operation", "status")),
    "learnguard_briefs_total": ("Briefs saved by generation status.", ("generation_status",)),
    "learnguard_decisions_total": ("Advisor decisions by action.", ("action",)),
    "learnguard_prompt_injection_refusals_total": (
        "Free-text inputs refused as prompt injection.", ("field",)
    ),
}
_DURATION = "learnguard_http_request_duration_seconds"
_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 180.0)


def _labels(names: tuple[str, ...], values: tuple[str, ...]) -> str:
    pairs = []
    for name, value in zip(names, values):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        pairs.append(f'{name}="{escaped}"')
    return "{" + ",".join(pairs) + "}"


class MetricsCollector:
    """In-process metrics rendered in the Prometheus text format.

    Labels hold route templates and fixed enums only, never identifiers.
    Counters reset on restart and are per process (single uvicorn worker).
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: dict[str, dict[tuple[str, ...], int]] = {
            name: {} for name in _COUNTERS
        }
        # (method, route) -> [per-bucket counts..., count, sum]
        self._durations: dict[tuple[str, str], list[float]] = {}

    def increment(self, name: str, *values: str, amount: int = 1) -> None:
        with self._lock:
            series = self._counters[name]
            series[values] = series.get(values, 0) + amount

    def record_request(
        self, method: str, route: str, latency_seconds: float, status_code: int
    ) -> None:
        values = (method, route, str(status_code))
        self.increment("learnguard_http_requests_total", *values)
        if status_code >= 500:
            self.increment("learnguard_http_request_errors_total", *values)
        with self._lock:
            row = self._durations.setdefault((method, route), [0.0] * (len(_BUCKETS) + 2))
            for index, bound in enumerate(_BUCKETS):
                if latency_seconds <= bound:
                    row[index] += 1
            row[-2] += 1
            row[-1] += latency_seconds

    def render(self, predictions: dict[str, int] | None = None) -> str:
        """``predictions`` is a status -> row count snapshot (``None`` when
        the database could not be read)."""
        lines: list[str] = []
        with self._lock:
            for name, (help_text, label_names) in _COUNTERS.items():
                lines += [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
                for values, count in sorted(self._counters[name].items()):
                    lines.append(f"{name}{_labels(label_names, values)} {count}")
            lines += [
                f"# HELP {_DURATION} HTTP request latency.",
                f"# TYPE {_DURATION} histogram",
            ]
            for key, row in sorted(self._durations.items()):
                names = ("method", "route")
                bounds = (*map(str, _BUCKETS), "+Inf")
                for bound, bucket in zip(bounds, (*row[:-2], row[-2])):
                    labels = _labels((*names, "le"), (*key, bound))
                    lines.append(f"{_DURATION}_bucket{labels} {int(bucket)}")
                lines.append(f"{_DURATION}_count{_labels(names, key)} {int(row[-2])}")
                lines.append(f"{_DURATION}_sum{_labels(names, key)} {row[-1]:.6f}")
        lines += [
            "# HELP learnguard_predictions Rows in ml_predictions by status.",
            "# TYPE learnguard_predictions gauge",
        ]
        for status, count in sorted((predictions or {}).items()):
            lines.append(f"learnguard_predictions{_labels(('status',), (status,))} {count}")
        lines += [
            "# HELP learnguard_predictions_scrape_success 1 when the prediction counts were read.",
            "# TYPE learnguard_predictions_scrape_success gauge",
            f"learnguard_predictions_scrape_success {int(predictions is not None)}",
        ]
        return "\n".join(lines) + "\n"


class MetricsMiddleware:
    """Count and time every HTTP request under its route template."""

    def __init__(self, app: ASGIApp, metrics: MetricsCollector) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status = 500
        started = perf_counter()

        async def observe(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, observe)
        finally:
            method = scope["method"]
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
                method = "OTHER"
            # Requests rejected before routing (401, 404) share one label.
            route = getattr(scope.get("route"), "path", "unmatched")
            self.metrics.record_request(method, route, perf_counter() - started, status)


def write_run_summary(summary: RunSummary, output_path: str) -> None:
    """TODO: persist a machine-readable summary for one pipeline run."""
    raise NotImplementedError
