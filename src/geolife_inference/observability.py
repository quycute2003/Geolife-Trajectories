"""Privacy-safe structured Cloud Logging and Prometheus metrics for GeoLife serving."""
from datetime import datetime, timezone
import json
import sys
from threading import Lock


METRICS_PATH = "/metrics"
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
LATENCY_BUCKETS_MS = (10.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0, 30000.0)
FORBIDDEN_LOG_KEYS = frozenset({
    "latitude", "longitude", "lat", "lon", "points", "locations",
    "candidate", "alternatives", "pois", "user_id", "dsn", "password",
})


def input_points_bucket(count: int | None) -> str:
    if count is None:
        return "unknown"
    if count == 0:
        return "empty"
    if count <= 1_000:
        return "1_to_1k"
    if count <= 20_000:
        return "1k_to_20k"
    if count <= 100_000:
        return "20k_to_100k"
    return "precomputed_gt_100k"


def extract_inference_summary(result: dict) -> dict:
    """Return aggregated, coordinate-free inference diagnostics safe for logs and metrics."""
    diagnostics = result.get("diagnostics") or {}
    home = result.get("home") or {}
    office = result.get("office") or {}
    input_points = diagnostics.get("input_points")
    return {
        "model_version": result.get("model_version"),
        "pipeline_version": result.get("pipeline_version"),
        "config_version": result.get("config_version"),
        "data_snapshot_id": result.get("data_snapshot_id"),
        "input_points_bucket": input_points_bucket(input_points if isinstance(input_points, int) else None),
        "stay_events": diagnostics.get("stay_events"),
        "locations_count": len(result.get("locations") or ()),
        "pois_count": len(result.get("pois") or ()),
        "home_status": home.get("status"),
        "home_unknown_reason": home.get("reason") if home.get("status") != "predicted" else None,
        "office_status": office.get("status"),
        "office_unknown_reason": office.get("reason") if office.get("status") != "predicted" else None,
    }


def severity_for_status(status: int) -> str:
    if status >= 500:
        return "ERROR"
    if status >= 400:
        return "WARNING"
    return "INFO"


def emit_structured_log(record: dict, *, stream=None) -> dict:
    """Emit a single-line Cloud Logging-compatible JSON record with PII/GPS fields stripped."""
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "severity": record.get("severity") or severity_for_status(int(record.get("http_status", 200))),
    }
    for key, value in record.items():
        if key in FORBIDDEN_LOG_KEYS or value is None:
            continue
        payload[key] = value
    target = sys.stdout if stream is None else stream
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), file=target, flush=True)
    return payload


def _escape_label(value: object) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(pairs: tuple[tuple[str, object], ...]) -> str:
    inner = ",".join(f'{key}="{_escape_label(value)}"' for key, value in pairs)
    return f"{{{inner}}}"


class MetricsRegistry:
    """Thread-safe Prometheus text metrics collector using only Python stdlib."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._http_requests: dict[tuple[str, str, str, str], int] = {}
        self._latency_buckets: dict[tuple[str, str, str, str], list[int]] = {}
        self._latency_sum: dict[tuple[str, str, str, str], float] = {}
        self._latency_count: dict[tuple[str, str, str, str], int] = {}
        self._stage_sum: dict[tuple[str, str, str], float] = {}
        self._stage_count: dict[tuple[str, str, str], int] = {}
        self._outcomes: dict[tuple[str, str, str, str], int] = {}
        self._point_buckets: dict[tuple[str, str], int] = {}
        self._async_jobs: dict[str, int] = {}
        self._async_queue_depth: int | None = None

    def observe_request(
        self,
        *,
        endpoint: str,
        status: int,
        model_version: str,
        serving_mode: str,
        duration_ms: float,
    ) -> None:
        status_class = f"{int(status) // 100}xx"
        key = (endpoint, status_class, model_version or "unknown", serving_mode)
        with self._lock:
            self._http_requests[key] = self._http_requests.get(key, 0) + 1
            buckets = self._latency_buckets.get(key)
            if buckets is None:
                buckets = [0] * (len(LATENCY_BUCKETS_MS) + 1)
                self._latency_buckets[key] = buckets
            for idx, bound in enumerate(LATENCY_BUCKETS_MS):
                if duration_ms <= bound:
                    buckets[idx] += 1
            buckets[-1] += 1
            self._latency_sum[key] = self._latency_sum.get(key, 0.0) + float(duration_ms)
            self._latency_count[key] = self._latency_count.get(key, 0) + 1

    def observe_stage(self, *, stage: str, model_version: str, serving_mode: str, duration_ms: float) -> None:
        key = (stage, model_version or "unknown", serving_mode)
        with self._lock:
            self._stage_sum[key] = self._stage_sum.get(key, 0.0) + float(duration_ms)
            self._stage_count[key] = self._stage_count.get(key, 0) + 1

    def observe_inference_summary(self, summary: dict) -> None:
        model = str(summary.get("model_version") or "unknown")
        bucket = str(summary.get("input_points_bucket") or "unknown")
        with self._lock:
            self._point_buckets[(bucket, model)] = self._point_buckets.get((bucket, model), 0) + 1
            for role in ("home", "office"):
                status = str(summary.get(f"{role}_status") or "unknown")
                reason = str(summary.get(f"{role}_unknown_reason") or "none")
                key = (role, status, reason, model)
                self._outcomes[key] = self._outcomes.get(key, 0) + 1

    def set_async_queue_depth(self, depth: int) -> None:
        with self._lock:
            self._async_queue_depth = int(depth)

    def inc_async_job(self, status: str) -> None:
        with self._lock:
            self._async_jobs[status] = self._async_jobs.get(status, 0) + 1

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP geolife_http_requests_total Total HTTP requests handled by endpoint and status class.")
            lines.append("# TYPE geolife_http_requests_total counter")
            for (endpoint, status_class, model, mode), count in sorted(self._http_requests.items()):
                labels = _format_labels((
                    ("endpoint", endpoint),
                    ("status_class", status_class),
                    ("model_version", model),
                    ("serving_mode", mode),
                ))
                lines.append(f"geolife_http_requests_total{labels} {count}")

            lines.append("# HELP geolife_request_duration_ms End-to-end request duration inside the service in ms.")
            lines.append("# TYPE geolife_request_duration_ms histogram")
            for key in sorted(self._latency_buckets):
                endpoint, status_class, model, mode = key
                base = (
                    ("endpoint", endpoint),
                    ("status_class", status_class),
                    ("model_version", model),
                    ("serving_mode", mode),
                )
                buckets = self._latency_buckets[key]
                for idx, bound in enumerate(LATENCY_BUCKETS_MS):
                    labels = _format_labels((*base, ("le", f"{bound:g}")))
                    lines.append(f"geolife_request_duration_ms_bucket{labels} {buckets[idx]}")
                lines.append(f"geolife_request_duration_ms_bucket{_format_labels((*base, ('le', '+Inf')))} {buckets[-1]}")
                lines.append(f"geolife_request_duration_ms_sum{_format_labels(base)} {self._latency_sum[key]:.3f}")
                lines.append(f"geolife_request_duration_ms_count{_format_labels(base)} {self._latency_count[key]}")

            if self._stage_count:
                lines.append("# HELP geolife_stage_duration_ms_sum Cumulative duration per processing stage in ms.")
                lines.append("# TYPE geolife_stage_duration_ms_sum counter")
                for (stage, model, mode), total in sorted(self._stage_sum.items()):
                    labels = _format_labels((("stage", stage), ("model_version", model), ("serving_mode", mode)))
                    lines.append(f"geolife_stage_duration_ms_sum{labels} {total:.3f}")
                lines.append("# HELP geolife_stage_duration_ms_count Number of timed stage executions.")
                lines.append("# TYPE geolife_stage_duration_ms_count counter")
                for (stage, model, mode), count in sorted(self._stage_count.items()):
                    labels = _format_labels((("stage", stage), ("model_version", model), ("serving_mode", mode)))
                    lines.append(f"geolife_stage_duration_ms_count{labels} {count}")

            if self._outcomes:
                lines.append("# HELP geolife_inference_outcome_total Inference role prediction and unknown reason counts.")
                lines.append("# TYPE geolife_inference_outcome_total counter")
                for (role, status, reason, model), count in sorted(self._outcomes.items()):
                    labels = _format_labels((
                        ("role", role),
                        ("status", status),
                        ("reason", reason),
                        ("model_version", model),
                    ))
                    lines.append(f"geolife_inference_outcome_total{labels} {count}")

            if self._point_buckets:
                lines.append("# HELP geolife_input_points_bucket_total Inference requests grouped by GPS point-count bucket.")
                lines.append("# TYPE geolife_input_points_bucket_total counter")
                for (bucket, model), count in sorted(self._point_buckets.items()):
                    labels = _format_labels((("bucket", bucket), ("model_version", model)))
                    lines.append(f"geolife_input_points_bucket_total{labels} {count}")

            if self._async_queue_depth is not None:
                lines.append("# HELP geolife_async_queue_depth Current number of jobs waiting in the async queue.")
                lines.append("# TYPE geolife_async_queue_depth gauge")
                lines.append(f"geolife_async_queue_depth {self._async_queue_depth}")

            if self._async_jobs:
                lines.append("# HELP geolife_async_jobs_total Async inference job transitions by status.")
                lines.append("# TYPE geolife_async_jobs_total counter")
                for status, count in sorted(self._async_jobs.items()):
                    lines.append(f'geolife_async_jobs_total{_format_labels((("status", status),))} {count}')

        return "\n".join(lines) + "\n"
