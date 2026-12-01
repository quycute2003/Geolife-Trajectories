"""Asynchronous inference job gateway with bounded queue, fixed workers, and observability."""
import argparse
from datetime import datetime, timezone
from http import HTTPStatus
import json
from math import isfinite
import os
from queue import Empty, Queue
import re
import socket
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore, Event, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .async_job_store import FirestoreJobStore, JobStoreUnavailable, MemoryJobStore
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
JOB_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_OPENER = build_opener(ProxyHandler({}))
_STORE_ERROR = {"code": "job_store_unavailable", "message": "Job store is temporarily unavailable."}


class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class PrivateRequestHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        # The default access log can include arbitrary path and query values provided by callers.
        pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_float_header(headers, name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if isfinite(value) else None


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
    """Bounded in-memory queue and workers backed by a configurable job store."""

    backend = "memory"

    def __init__(
        self,
        executor,
        *,
        workers: int = 2,
        max_queue_size: int = 64,
        max_stored_jobs: int = 1000,
        store: MemoryJobStore | FirestoreJobStore | None = None,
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
        self.store = store if store is not None else MemoryJobStore(max_stored_jobs)
        self.metrics = metrics if metrics is not None else MetricsRegistry()
        self.log_stream = log_stream
        self.emit_logs = emit_logs
        self._queue: Queue[tuple[str, str, float]] = Queue(maxsize=max_queue_size)
        self._slots = BoundedSemaphore(max_queue_size)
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
        if not self._slots.acquire(blocking=False):
            self.metrics.inc_async_job("rejected_queue_full")
            return None
        job_id = uuid4().hex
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
        }
        try:
            self.store.create(record)
        except JobStoreUnavailable:
            self._slots.release()
            self.metrics.inc_async_job("rejected_job_store_unavailable")
            raise
        self._queue.put_nowait((job_id, user_id, monotonic()))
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
        return self.store.get(job_id) if JOB_ID_PATTERN.fullmatch(job_id) else None

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id, user_id, queued_mono = self._queue.get(timeout=0.1)
            except Empty:
                continue
            self._slots.release()
            self.metrics.set_async_queue_depth(self._queue.qsize())
            try:
                self._process_job(job_id, user_id, queued_mono)
            finally:
                self._queue.task_done()

    def _record_store_error(self, phase: str) -> None:
        self.metrics.inc_async_job("job_store_unavailable")
        if self.emit_logs:
            emit_structured_log({
                "event": "async_job_store_error",
                "endpoint": JOBS_INFER_PATH,
                "serving_mode": "async",
                "http_status": 503,
                "error_code": _STORE_ERROR["code"],
                "phase": phase,
            }, stream=self.log_stream)

    def _process_job(self, job_id: str, user_id: str, queued_mono: float) -> None:
        started_mono = monotonic()
        queue_wait_ms = (started_mono - queued_mono) * 1000.0
        running = {"status": "running", "started_at": _utc_now(), "queue_wait_ms": round(queue_wait_ms, 2)}
        try:
            self.store.update(job_id, running)
        except JobStoreUnavailable:
            self._record_store_error("running")
            upstream_status, body, timing = None, {"error": _STORE_ERROR}, {}
        else:
            try:
                upstream_status, body, timing = self.executor(user_id)
            except Exception as error:
                upstream_status = 500
                body = {"error": {"code": "worker_error", "message": f"Worker error ({type(error).__name__})."}}
                timing = {}

        finished_mono = monotonic()
        processing_ms = (finished_mono - started_mono) * 1000.0
        job_e2e_ms = (finished_mono - queued_mono) * 1000.0
        succeeded = upstream_status == 200 and isinstance(body, dict) and "error" not in body
        final_status = "succeeded" if succeeded else "failed"
        error_body = body.get("error") if isinstance(body, dict) else None
        if not succeeded and not isinstance(error_body, dict):
            error_body = {"code": "upstream_error", "message": f"Upstream returned HTTP {upstream_status}."}
        changes = {
            **running,
            "status": final_status,
            "finished_at": _utc_now(),
            "processing_ms": round(processing_ms, 2),
            "job_e2e_ms": round(job_e2e_ms, 2),
            "upstream_status": upstream_status,
            "upstream_server_ms": timing.get("upstream_server_ms"),
            "upstream_db_ms": timing.get("upstream_db_ms"),
            "upstream_pipeline_ms": timing.get("upstream_pipeline_ms"),
            "result": body if succeeded else None,
            "error": None if succeeded else error_body,
        }
        try:
            self.store.update(job_id, changes)
        except JobStoreUnavailable:
            self._record_store_error("terminal")
            return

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
                "http_status": upstream_status if upstream_status is not None else 503,
                "job_status": final_status,
                "job_id": job_id,
                "model_version": model,
                "queue_wait_ms": round(queue_wait_ms, 2),
                "processing_ms": round(processing_ms, 2),
                "duration_ms": round(job_e2e_ms, 2),
                "db_ms": timing.get("upstream_db_ms"),
                "pipeline_ms": timing.get("upstream_pipeline_ms"),
                "queue_depth": self._queue.qsize(),
                "error_code": None if succeeded else error_body.get("code"),
            }
            if summary:
                log_record.update(summary)
            emit_structured_log(log_record, stream=self.log_stream)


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
                "job_store": manager.store.name,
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
                                except JobStoreUnavailable:
                                    status, body = 503, {"error": _STORE_ERROR}
                                else:
                                    if accepted is None:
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
            except JobStoreUnavailable:
                status, body = 503, {"error": _STORE_ERROR}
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
    parser.add_argument("--job-store", choices=("memory", "firestore"), default=os.environ.get("ASYNC_JOB_STORE", "memory"))
    args = parser.parse_args()

    executor = make_http_executor(args.upstream_url, host_header=args.upstream_host, timeout_s=args.upstream_timeout)
    emit_logs = os.environ.get("GEOLIFE_STRUCTURED_LOGS", "1") != "0"
    if args.job_store not in ("memory", "firestore"):
        parser.error("ASYNC_JOB_STORE must be memory or firestore.")
    store = None
    if args.job_store == "firestore":
        try:
            store = FirestoreJobStore(
                os.environ.get("FIRESTORE_PROJECT", ""),
                os.environ.get("FIRESTORE_COLLECTION", "geolife_async_jobs"),
                ttl_s=int(os.environ.get("ASYNC_JOB_TTL_S", "86400")),
                emulator_host=os.environ.get("FIRESTORE_EMULATOR_HOST", ""),
            )
        except (ValueError, OverflowError):
            parser.error("Check FIRESTORE_PROJECT, FIRESTORE_COLLECTION, ASYNC_JOB_TTL_S and FIRESTORE_EMULATOR_HOST.")
    manager = AsyncJobManager(
        executor, workers=args.workers, max_queue_size=args.max_queue_size, store=store, emit_logs=emit_logs,
    )
    manager.start()
    try:
        with make_server(args.host, args.port, create_async_app(manager), server_class=ThreadedWSGIServer,
                         handler_class=PrivateRequestHandler) as server:
            print(
                f"Async gateway listening at http://{args.host}:{server.server_port} "
                f"(workers={args.workers}, max_queue={args.max_queue_size}, job_store={manager.store.name})",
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
