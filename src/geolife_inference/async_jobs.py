"""Asynchronous inference job gateway with bounded queue, fixed workers, and observability."""
import argparse
from collections import OrderedDict
from datetime import datetime, timezone
from http import HTTPStatus
import json
import os
from queue import Empty, Full, Queue
import re
import socket
from socketserver import ThreadingMixIn
from threading import Event, Lock, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from wsgiref.simple_server import WSGIServer, make_server

from .durable_jobs import DurableJobManager, PostgresJobStore, PubSubRestClient, QueueUnavailable
from .observability import (
    METRICS_PATH,
    PROMETHEUS_CONTENT_TYPE,
    MetricsRegistry,
    emit_structured_log,
    extract_inference_summary,
)


JOBS_INFER_PATH = "/v2/jobs/infer"
JOBS_PREFIX = "/v2/jobs/"
HEALTH_PATH = "/health"
MAX_JOB_BODY_BYTES = 16 * 1024
USER_ID_PATTERN = re.compile(r"^[0-9]{3}$")
_OPENER = build_opener(ProxyHandler({}))


class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_float_header(headers, name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def make_http_executor(upstream_url: str, *, host_header: str | None = None, timeout_s: float = 60.0):
    """Build an executor that calls the internal Knative inference endpoint."""

    def execute(user_id: str) -> tuple[int, dict, dict]:
        req = Request(upstream_url, data=json.dumps({"user_id": user_id}).encode("utf-8"))
        req.add_header("Content-Type", "application/json")
        if host_header:
            req.add_header("Host", host_header)
        try:
            resp = _OPENER.open(req, timeout=timeout_s)
        except HTTPError as err:
            resp = err
        except (TimeoutError, socket.timeout):
            return 504, {"error": {"code": "upstream_timeout", "message": f"Upstream timed out after {timeout_s:g}s."}}, {}
        except URLError as err:
            if isinstance(err.reason, (TimeoutError, socket.timeout)):
                return 504, {"error": {"code": "upstream_timeout", "message": f"Upstream timed out after {timeout_s:g}s."}}, {}
            return 502, {"error": {"code": "upstream_unavailable", "message": "Could not reach inference service."}}, {}

        with resp:
            raw = resp.read()
            headers = resp.headers
            timing = {
                "upstream_server_ms": _parse_float_header(headers, "X-GeoLife-Server-Ms"),
                "upstream_db_ms": _parse_float_header(headers, "X-GeoLife-DB-Ms"),
                "upstream_pipeline_ms": _parse_float_header(headers, "X-GeoLife-Pipeline-Ms"),
            }
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {"error": {"code": "upstream_invalid_json", "message": "Upstream returned non-JSON response."}}
            return resp.status, body, timing

    return execute


class AsyncJobManager:
    """In-memory bounded job queue and fixed-size worker pool for sync vs async serving experiments."""

    backend = "memory"

    def __init__(
        self,
        executor,
        *,
        workers: int = 2,
        max_queue_size: int = 64,
        max_stored_jobs: int = 1000,
        metrics: MetricsRegistry | None = None,
        log_stream=None,
        emit_logs: bool = True,
    ) -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        self.executor = executor
        self.workers_count = workers
        self.max_queue_size = max_queue_size
        self.max_stored_jobs = max_stored_jobs
        self.metrics = metrics if metrics is not None else MetricsRegistry()
        self.log_stream = log_stream
        self.emit_logs = emit_logs
        self._queue: Queue[tuple[str, str]] = Queue(maxsize=max_queue_size)
        self._jobs: OrderedDict[str, dict] = OrderedDict()
        self._lock = Lock()
        self._stop = Event()
        self._threads: list[Thread] = []
        self.metrics.set_async_queue_depth(0)

    def start(self) -> None:
        if self._threads:
            return
        for index in range(self.workers_count):
            thread = Thread(target=self._worker_loop, name=f"geolife-async-worker-{index + 1}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads.clear()

    def queue_depth(self) -> int:
        return self._queue.qsize()

    def submit(self, user_id: str) -> dict | None:
        job_id = uuid4().hex
        queued_mono = monotonic()
        record = {
            "job_id": job_id,
            "status": "queued",
            "queued_at": _utc_now(),
            "started_at": None,
            "finished_at": None,
            "queue_wait_ms": None,
            "processing_ms": None,
            "job_e2e_ms": None,
            "upstream_status": None,
            "upstream_server_ms": None,
            "upstream_db_ms": None,
            "upstream_pipeline_ms": None,
            "result": None,
            "error": None,
            "_queued_mono": queued_mono,
        }
        try:
            self._queue.put_nowait((job_id, user_id))
        except Full:
            self.metrics.inc_async_job("rejected_queue_full")
            self.metrics.set_async_queue_depth(self._queue.qsize())
            return None
        with self._lock:
            self._jobs[job_id] = record
            while len(self._jobs) > self.max_stored_jobs:
                oldest_id, oldest = next(iter(self._jobs.items()))
                if oldest["status"] in ("queued", "running"):
                    break
                del self._jobs[oldest_id]
        depth = self._queue.qsize()
        self.metrics.set_async_queue_depth(depth)
        self.metrics.inc_async_job("queued")
        return {
            "job_id": job_id,
            "status": "queued",
            "queued_at": record["queued_at"],
            "queue_depth": depth,
            "status_url": f"{JOBS_PREFIX}{job_id}",
        }

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            return {key: value for key, value in record.items() if not key.startswith("_")}

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id, user_id = self._queue.get(timeout=0.1)
            except Empty:
                continue
            self.metrics.set_async_queue_depth(self._queue.qsize())
            started_mono = monotonic()
            with self._lock:
                record = self._jobs.get(job_id)
                if record is None:
                    self._queue.task_done()
                    continue
                queue_wait_ms = (started_mono - record["_queued_mono"]) * 1000.0
                record["status"] = "running"
                record["started_at"] = _utc_now()
                record["queue_wait_ms"] = round(queue_wait_ms, 2)

            try:
                upstream_status, body, timing = self.executor(user_id)
            except Exception as error:
                upstream_status = 500
                body = {"error": {"code": "worker_error", "message": f"Worker error ({type(error).__name__})."}}
                timing = {}

            finished_mono = monotonic()
            processing_ms = (finished_mono - started_mono) * 1000.0
            succeeded = upstream_status == 200 and isinstance(body, dict) and "error" not in body
            final_status = "succeeded" if succeeded else "failed"
            with self._lock:
                job_e2e_ms = (finished_mono - record["_queued_mono"]) * 1000.0
                record["status"] = final_status
                record["finished_at"] = _utc_now()
                record["processing_ms"] = round(processing_ms, 2)
                record["job_e2e_ms"] = round(job_e2e_ms, 2)
                record["upstream_status"] = upstream_status
                record["upstream_server_ms"] = timing.get("upstream_server_ms")
                record["upstream_db_ms"] = timing.get("upstream_db_ms")
                record["upstream_pipeline_ms"] = timing.get("upstream_pipeline_ms")
                if succeeded:
                    record["result"] = body
                else:
                    record["error"] = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {
                        "code": "upstream_error",
                        "message": f"Upstream returned HTTP {upstream_status}.",
                    }

            model = body.get("model_version", "unknown") if isinstance(body, dict) else "unknown"
            self.metrics.inc_async_job(final_status)
            self.metrics.observe_stage(stage="queue_wait", model_version=model, serving_mode="async", duration_ms=queue_wait_ms)
            self.metrics.observe_stage(stage="processing", model_version=model, serving_mode="async", duration_ms=processing_ms)
            summary = extract_inference_summary(body) if succeeded else None
            if summary:
                self.metrics.observe_inference_summary(summary)
            if self.emit_logs:
                log_record = {
                    "event": "async_job_completed",
                    "endpoint": JOBS_INFER_PATH,
                    "serving_mode": "async",
                    "http_status": upstream_status,
                    "job_status": final_status,
                    "job_id": job_id,
                    "model_version": model,
                    "queue_wait_ms": round(queue_wait_ms, 2),
                    "processing_ms": round(processing_ms, 2),
                    "duration_ms": round(job_e2e_ms, 2),
                    "db_ms": timing.get("upstream_db_ms"),
                    "pipeline_ms": timing.get("upstream_pipeline_ms"),
                    "queue_depth": self._queue.qsize(),
                    "error_code": None if succeeded else record["error"].get("code"),
                }
                if summary:
                    log_record.update(summary)
                emit_structured_log(log_record, stream=self.log_stream)
            self._queue.task_done()


def create_async_app(manager: AsyncJobManager):
    """Create the WSGI app exposing POST /v2/jobs/infer, GET /v2/jobs/{id}, /health, and /metrics."""

    def respond_json(start_response, status: int, body: dict, *, headers=()):
        encoded = json.dumps(body, allow_nan=False).encode("utf-8")
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Error"
        start_response(f"{status} {reason}", [
            ("Content-Type", "application/json"),
            ("Cache-Control", "no-store"),
            ("Content-Length", str(len(encoded))),
            *headers,
        ])
        return [encoded]

    def app(environ, start_response):
        started = monotonic()
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "")

        if path == METRICS_PATH and method == "GET":
            encoded = manager.metrics.render_prometheus().encode("utf-8")
            start_response("200 OK", [
                ("Content-Type", PROMETHEUS_CONTENT_TYPE),
                ("Cache-Control", "no-store"),
                ("Content-Length", str(len(encoded))),
            ])
            return [encoded]

        if path == HEALTH_PATH:
            if method != "GET":
                return respond_json(start_response, 405, {"detail": "Use GET for this endpoint."}, headers=[("Allow", "GET")])
            return respond_json(start_response, 200, {
                "status": "ok",
                "backend": manager.backend,
                "workers": manager.workers_count,
                "queue_depth": manager.queue_depth(),
                "max_queue_size": manager.max_queue_size,
            })

        if path == JOBS_INFER_PATH:
            if method != "POST":
                return respond_json(start_response, 405, {"detail": "Use POST for this endpoint."}, headers=[("Allow", "POST")])
            content_type = environ.get("CONTENT_TYPE", "").partition(";")[0].strip().lower()
            if content_type != "application/json" or environ.get("HTTP_CONTENT_ENCODING", "identity").lower() != "identity":
                status, body = 415, {"error": {"code": "unsupported_media_type", "message": "Send uncompressed application/json."}}
            else:
                try:
                    length = int(environ.get("CONTENT_LENGTH", ""))
                    if length < 0:
                        raise ValueError
                except ValueError:
                    status, body = 400, {"error": {"code": "malformed_payload", "message": "A valid Content-Length is required."}}
                else:
                    if length > MAX_JOB_BODY_BYTES:
                        status, body = 413, {"error": {"code": "payload_too_large", "message": "Job request body too large."}}
                    else:
                        try:
                            raw = environ["wsgi.input"].read(length)
                            if len(raw) != length:
                                raise ValueError
                            payload = json.loads(raw.decode("utf-8"))
                        except ValueError:
                            status, body = 400, {"error": {"code": "malformed_payload", "message": "Expected valid UTF-8 JSON."}}
                        else:
                            user_id = payload.get("user_id") if isinstance(payload, dict) else None
                            extra = set(payload) - {"user_id"} if isinstance(payload, dict) else {"invalid"}
                            if extra or not isinstance(user_id, str) or not USER_ID_PATTERN.fullmatch(user_id):
                                status, body = 422, {
                                    "error": {
                                        "code": "validation_error",
                                        "message": "Send only user_id as a 3-digit string (e.g. '101').",
                                    }
                                }
                            else:
                                try:
                                    accepted = manager.submit(user_id)
                                except QueueUnavailable:
                                    accepted = False
                                if accepted is False:
                                    status, body = 503, {
                                        "error": {
                                            "code": "queue_unavailable",
                                            "message": "Job queue is temporarily unavailable. Retry later.",
                                        }
                                    }
                                elif accepted is None:
                                    status, body = 503, {
                                        "error": {
                                            "code": "queue_full",
                                            "message": f"Async queue is full ({manager.max_queue_size} jobs).",
                                        }
                                    }
                                else:
                                    status, body = 202, accepted
            duration_ms = (monotonic() - started) * 1000.0
            manager.metrics.observe_request(
                endpoint=JOBS_INFER_PATH, status=status, model_version="async-gateway",
                serving_mode="async", duration_ms=duration_ms,
            )
            return respond_json(start_response, status, body, headers=[("X-GeoLife-Server-Ms", f"{duration_ms:.2f}")])

        if path.startswith(JOBS_PREFIX) and len(path) > len(JOBS_PREFIX):
            if method != "GET":
                return respond_json(start_response, 405, {"detail": "Use GET for this endpoint."}, headers=[("Allow", "GET")])
            job_id = path[len(JOBS_PREFIX):]
            try:
                job = manager.get(job_id)
            except QueueUnavailable:
                status, body = 503, {"error": {"code": "queue_unavailable", "message": "Job store is temporarily unavailable."}}
            else:
                status = 200 if job is not None else 404
                body = job if job is not None else {"error": {"code": "job_not_found", "message": "Job ID not found."}}
            duration_ms = (monotonic() - started) * 1000.0
            manager.metrics.observe_request(
                endpoint="/v2/jobs/{job_id}", status=status, model_version="async-gateway",
                serving_mode="async", duration_ms=duration_ms,
            )
            return respond_json(start_response, status, body, headers=[("X-GeoLife-Server-Ms", f"{duration_ms:.2f}")])

        return respond_json(start_response, 404, {"detail": "Endpoint not found."})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--upstream-url", default=os.environ.get(
        "UPSTREAM_INFER_URL",
        "http://geolife-inference.geolife-knative.svc.cluster.local/v2/locations/infer",
    ))
    parser.add_argument("--upstream-host", default=os.environ.get("UPSTREAM_HOST_HEADER") or None)
    parser.add_argument("--upstream-timeout", type=float, default=float(os.environ.get("UPSTREAM_TIMEOUT_S", "60")))
    parser.add_argument("--workers", type=int, default=int(os.environ.get("ASYNC_WORKERS", "2")))
    parser.add_argument("--max-queue-size", type=int, default=int(os.environ.get("ASYNC_MAX_QUEUE_SIZE", "64")))
    parser.add_argument("--backend", choices=("memory", "pubsub"), default=os.environ.get("ASYNC_BACKEND", "memory"),
                        help="memory: in-process queue (CP3 baseline); pubsub: Pub/Sub delivery + PostgreSQL job store")
    parser.add_argument("--role", choices=("all", "gateway", "worker"), default=os.environ.get("ASYNC_ROLE", "all"),
                        help="pubsub backend only: run the HTTP gateway, the Pub/Sub workers, or both")
    args = parser.parse_args()

    executor = make_http_executor(args.upstream_url, host_header=args.upstream_host, timeout_s=args.upstream_timeout)
    emit_logs = os.environ.get("GEOLIFE_STRUCTURED_LOGS", "1") != "0"
    if args.backend == "memory":
        manager = AsyncJobManager(executor, workers=args.workers, max_queue_size=args.max_queue_size, emit_logs=emit_logs)
    else:
        missing = [name for name in ("PUBSUB_PROJECT", "PUBSUB_TOPIC", "PUBSUB_SUBSCRIPTION", "ASYNC_POSTGRES_DSN")
                   if not os.environ.get(name)]
        if missing:
            parser.error(f"pubsub backend needs environment variables: {', '.join(missing)}")
        store = PostgresJobStore(os.environ["ASYNC_POSTGRES_DSN"])
        store.ensure_schema()
        queue = PubSubRestClient(os.environ["PUBSUB_PROJECT"], os.environ["PUBSUB_TOPIC"], os.environ["PUBSUB_SUBSCRIPTION"])
        manager = DurableJobManager(
            executor, store, queue, workers=args.workers, max_queue_size=args.max_queue_size,
            run_workers=args.role in ("all", "worker"), emit_logs=emit_logs,
        )
    manager.start()
    try:
        with make_server(args.host, args.port, create_async_app(manager), server_class=ThreadedWSGIServer) as server:
            print(
                f"Async job {args.role} ({args.backend}) listening at http://{args.host}:{server.server_port} "
                f"(workers={args.workers}, max_queue={args.max_queue_size}, upstream={args.upstream_url})",
                flush=True,
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        manager.stop()


if __name__ == "__main__":
    main()
