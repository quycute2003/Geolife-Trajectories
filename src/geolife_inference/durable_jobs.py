"""Durable async jobs: job records in PostgreSQL, delivery through Google Cloud Pub/Sub.

The gateway writes each job to PostgreSQL and publishes only its job_id to a Pub/Sub topic.
Worker threads pull from a Pub/Sub subscription, call the Knative inference service, store the
result, then acknowledge the message. A pod restart therefore loses no queued work: unacknowledged
messages are redelivered and the job state survives in PostgreSQL.

Pub/Sub is called through its REST API with an OAuth token from the GKE metadata server
(Workload Identity), so the container needs no extra client library.
"""
import base64
from contextlib import contextmanager
from datetime import datetime
import http.client
import json
import os
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from .observability import MetricsRegistry, emit_structured_log, extract_inference_summary


JOBS_PREFIX = "/v2/jobs/"
JOBS_INFER_PATH = "/v2/jobs/infer"
METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
PUBSUB_API = "https://pubsub.googleapis.com/v1"
_OPENER = build_opener(ProxyHandler({}))
_SCHEMA_LOCK_KEY = 0x6765_6F6C  # advisory lock id for the startup DDL ("geol")

JOB_COLUMNS = (
    "job_id", "status", "queued_at", "started_at", "finished_at", "queue_wait_ms", "processing_ms",
    "job_e2e_ms", "upstream_status", "upstream_server_ms", "upstream_db_ms", "upstream_pipeline_ms",
    "result", "error", "attempts",
)

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS geolife_async;
CREATE TABLE IF NOT EXISTS geolife_async.jobs (
    job_id text PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at timestamptz,
    finished_at timestamptz,
    queue_wait_ms double precision,
    processing_ms double precision,
    job_e2e_ms double precision,
    upstream_status integer,
    upstream_server_ms double precision,
    upstream_db_ms double precision,
    upstream_pipeline_ms double precision,
    result_json jsonb,
    error_json jsonb,
    attempts integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status_queued_at ON geolife_async.jobs (status, queued_at);
"""

_ISO = lambda value: value.isoformat() if isinstance(value, datetime) else value  # noqa: E731


class QueueUnavailable(Exception):
    """Pub/Sub or the job store could not accept the job."""


# ---------------------------------------------------------------------------------------------
# Pub/Sub (REST)
# ---------------------------------------------------------------------------------------------


class MetadataTokenProvider:
    """OAuth access tokens from the GKE metadata server, cached until shortly before expiry."""

    def __init__(self, url: str = METADATA_TOKEN_URL) -> None:
        self.url = url
        self._token = None
        self._expires = 0.0
        self._lock = Lock()

    def __call__(self) -> str:
        with self._lock:
            if self._token is None or monotonic() >= self._expires:
                req = Request(self.url, headers={"Metadata-Flavor": "Google"})
                with _OPENER.open(req, timeout=5.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self._token = payload["access_token"]
                self._expires = monotonic() + max(30.0, float(payload.get("expires_in", 300)) - 60.0)
            return self._token


class PubSubRestClient:
    """Minimal Pub/Sub client: publish, synchronous pull, acknowledge, nack.

    HTTP/1.1 keep-alive connections are kept in a small shared pool, so only the first calls pay the TLS
    handshake. (A per-thread connection would not help the gateway: its WSGI server starts a new thread
    for every request.)
    """

    def __init__(self, project: str, topic: str, subscription: str, *, token_provider=None,
                 api_root: str = PUBSUB_API, timeout_s: float = 30.0, pool_size: int = 8) -> None:
        emulator = os.environ.get("PUBSUB_EMULATOR_HOST")
        if emulator:
            api_root = f"http://{emulator}/v1"
            token_provider = token_provider or (lambda: None)
        self.topic_path = f"projects/{project}/topics/{topic}"
        self.subscription_path = f"projects/{project}/subscriptions/{subscription}"
        self.api_root = api_root.rstrip("/")
        parsed = urlsplit(self.api_root)
        self._secure = parsed.scheme == "https"
        self._host = parsed.netloc
        self._base_path = parsed.path
        self.token_provider = token_provider or MetadataTokenProvider()
        self.timeout_s = timeout_s
        self.pool_size = pool_size
        self._idle: Queue = Queue()

    def _borrow(self, timeout_s: float, *, fresh: bool = False):
        conn = None
        if not fresh:
            try:
                conn = self._idle.get_nowait()
            except Empty:
                conn = None
        if conn is None:
            cls = http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
            conn = cls(self._host, timeout=timeout_s)
        conn.timeout = timeout_s
        if conn.sock is not None:
            conn.sock.settimeout(timeout_s)
        return conn

    def _give_back(self, conn) -> None:
        if self._idle.qsize() < self.pool_size:
            self._idle.put(conn)
        else:
            conn.close()

    def _post(self, path: str, body: dict, *, timeout_s: float | None = None) -> dict:
        payload = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        token = self.token_provider()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        last_error = None
        for attempt in range(2):  # a kept-alive socket may have been closed by the server: retry once fresh
            conn = self._borrow(timeout_s or self.timeout_s, fresh=attempt > 0)
            try:
                conn.request("POST", f"{self._base_path}/{path}", body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
            except (http.client.HTTPException, OSError) as err:
                conn.close()
                last_error = err
                continue
            self._give_back(conn)
            if resp.status >= 400:
                raise QueueUnavailable(f"Pub/Sub HTTP {resp.status}: {raw.decode('utf-8', errors='replace')[:300]}")
            return json.loads(raw.decode("utf-8")) if raw else {}
        raise QueueUnavailable(f"Pub/Sub unreachable ({type(last_error).__name__})") from last_error

    def publish(self, payload: dict) -> str:
        data = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        result = self._post(f"{self.topic_path}:publish", {"messages": [{"data": data}]})
        return result["messageIds"][0]

    def pull(self, max_messages: int = 1) -> list[tuple[str, dict]]:
        result = self._post(f"{self.subscription_path}:pull", {"maxMessages": max_messages}, timeout_s=60.0)
        messages = []
        for item in result.get("receivedMessages", []):
            raw = base64.b64decode(item["message"].get("data", ""))
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = {}
            messages.append((item["ackId"], payload))
        return messages

    def ack(self, ack_id: str) -> None:
        self.ack_many([ack_id])

    def ack_many(self, ack_ids: list[str]) -> None:
        self._post(f"{self.subscription_path}:acknowledge", {"ackIds": list(ack_ids)})

    def nack(self, ack_id: str) -> None:
        self._post(f"{self.subscription_path}:modifyAckDeadline", {"ackIds": [ack_id], "ackDeadlineSeconds": 0})


# ---------------------------------------------------------------------------------------------
# Job store (PostgreSQL)
# ---------------------------------------------------------------------------------------------


class PostgresJobStore:
    """Job records in geolife_async.jobs. Timestamps come from the database clock."""

    def __init__(self, dsn: str, *, pool_size: int = 8) -> None:
        self.dsn = dsn
        self.pool_size = pool_size
        self._idle: Queue = Queue()

    @contextmanager
    def _conn(self):
        """Borrow a kept-open autocommit connection (opened on demand, at most pool_size kept idle)."""
        import psycopg

        conn = None
        try:
            try:
                conn = self._idle.get_nowait()
            except Empty:
                conn = psycopg.connect(self.dsn, connect_timeout=5, autocommit=True)
            yield conn
        except psycopg.Error as err:
            if conn is not None:
                conn.close()
                conn = None
            raise QueueUnavailable(f"Job store unavailable ({type(err).__name__})") from err
        finally:
            if conn is not None:
                if conn.closed or conn.broken or self._idle.qsize() >= self.pool_size:
                    conn.close()
                else:
                    self._idle.put(conn)

    def ensure_schema(self) -> None:
        # Gateway and worker pods start together: serialize the idempotent DDL with an advisory lock.
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            conn.execute(SCHEMA_SQL)

    def create_if_room(self, job_id: str, user_id: str, max_queued: int) -> dict | None:
        """Insert a queued job unless max_queued jobs are already waiting. Returns None when full.

        One statement, no lock: concurrent submits can overshoot the limit by at most the number of
        gateway threads racing at that instant, which is acceptable for back-pressure.
        """
        with self._conn() as conn:
            row = conn.execute(
                "WITH depth AS (SELECT count(*) AS n FROM geolife_async.jobs WHERE status = 'queued') "
                "INSERT INTO geolife_async.jobs (job_id, user_id, status) "
                "SELECT %s, %s, 'queued' FROM depth WHERE depth.n < %s "
                "RETURNING queued_at, (SELECT n FROM depth) + 1",
                (job_id, user_id, max_queued),
            ).fetchone()
        if row is None:
            return None
        return {"queued_at": _ISO(row[0]), "queue_depth": int(row[1])}

    def delete(self, job_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM geolife_async.jobs WHERE job_id = %s", (job_id,))

    def queued_count(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT count(*) FROM geolife_async.jobs WHERE status = 'queued'").fetchone()[0]

    def get(self, job_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT job_id, status, queued_at, started_at, finished_at, queue_wait_ms, processing_ms, "
                "job_e2e_ms, upstream_status, upstream_server_ms, upstream_db_ms, upstream_pipeline_ms, "
                "result_json, error_json, attempts FROM geolife_async.jobs WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return {key: _ISO(value) for key, value in zip(JOB_COLUMNS, row)}

    def claim(self, job_id: str) -> dict | None:
        """Mark a job running. Returns None when it is unknown or already finished (duplicate delivery)."""
        with self._conn() as conn:
            row = conn.execute(
                "UPDATE geolife_async.jobs SET status = 'running', started_at = clock_timestamp(), "
                "attempts = attempts + 1, "
                "queue_wait_ms = round((extract(epoch FROM clock_timestamp() - queued_at) * 1000)::numeric, 2) "
                "WHERE job_id = %s AND status IN ('queued', 'running') "
                "RETURNING user_id, attempts, queue_wait_ms",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return {"user_id": row[0], "attempts": row[1], "queue_wait_ms": float(row[2])}

    def finish(self, job_id: str, *, status: str, processing_ms: float, upstream_status: int | None,
               timing: dict, result: dict | None, error: dict | None) -> float:
        from psycopg.types.json import Jsonb

        with self._conn() as conn:
            row = conn.execute(
                "UPDATE geolife_async.jobs SET status = %s, finished_at = clock_timestamp(), processing_ms = %s, "
                "job_e2e_ms = round((extract(epoch FROM clock_timestamp() - queued_at) * 1000)::numeric, 2), "
                "upstream_status = %s, upstream_server_ms = %s, upstream_db_ms = %s, upstream_pipeline_ms = %s, "
                "result_json = %s, error_json = %s WHERE job_id = %s RETURNING job_e2e_ms",
                (
                    status, round(processing_ms, 2), upstream_status,
                    timing.get("upstream_server_ms"), timing.get("upstream_db_ms"), timing.get("upstream_pipeline_ms"),
                    Jsonb(result) if result is not None else None, Jsonb(error) if error is not None else None, job_id,
                ),
            ).fetchone()
        return float(row[0]) if row else 0.0

    def purge_finished(self, older_than_s: int) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM geolife_async.jobs WHERE status IN ('succeeded', 'failed') "
                "AND finished_at < clock_timestamp() - make_interval(secs => %s)",
                (older_than_s,),
            )
            return cur.rowcount


# ---------------------------------------------------------------------------------------------
# Manager used by the WSGI app (same interface as the in-memory AsyncJobManager)
# ---------------------------------------------------------------------------------------------


class DurableJobManager:
    """Gateway + worker logic on top of a job store and a Pub/Sub-like queue."""

    backend = "pubsub"

    def __init__(self, executor, store, queue, *, workers: int = 2, max_queue_size: int = 64,
                 run_workers: bool = True, max_attempts: int = 3, retention_s: int = 3600,
                 metrics: MetricsRegistry | None = None, log_stream=None, emit_logs: bool = True,
                 idle_sleep_s: float = 0.02, ack_batch_window_s: float = 0.05) -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        self.executor = executor
        self.store = store
        self.queue = queue
        self.workers_count = workers
        self.max_queue_size = max_queue_size
        self.run_workers = run_workers
        self.max_attempts = max_attempts
        self.retention_s = retention_s
        self.metrics = metrics if metrics is not None else MetricsRegistry()
        self.log_stream = log_stream
        self.emit_logs = emit_logs
        self.idle_sleep_s = idle_sleep_s
        self._stop = Event()
        self._threads: list[Thread] = []
        self._last_purge = 0.0
        self.ack_batch_window_s = ack_batch_window_s
        self._ack_queue: Queue = Queue()
        self._ack_thread: Thread | None = None
        self.metrics.set_async_queue_depth(0)

    # -- lifecycle -------------------------------------------------------------------------------
    def start(self) -> None:
        if not self.run_workers or self._threads:
            return
        # Acks are sent by one background thread in small batches, so a worker can pull its next job
        # right after the result is stored instead of waiting for an extra Pub/Sub round trip.
        self._ack_thread = Thread(target=self._ack_loop, name="geolife-pubsub-acker", daemon=True)
        self._ack_thread.start()
        for index in range(self.workers_count):
            thread = Thread(target=self._worker_loop, name=f"geolife-pubsub-worker-{index + 1}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads.clear()
        if self._ack_thread is not None:
            self._ack_thread.join(timeout=timeout)
            self._ack_thread = None
        self._flush_acks()

    def _ack(self, ack_id: str) -> None:
        if self._ack_thread is not None and self._ack_thread.is_alive():
            self._ack_queue.put(ack_id)
        else:
            self.queue.ack(ack_id)

    def _flush_acks(self, first: str | None = None) -> None:
        batch = [first] if first is not None else []
        deadline = monotonic() + (self.ack_batch_window_s if first is not None else 0.0)
        while len(batch) < 500:
            try:
                batch.append(self._ack_queue.get(timeout=max(0.0, deadline - monotonic())) if first is not None
                             else self._ack_queue.get_nowait())
            except Empty:
                break
        if not batch:
            return
        try:
            self.queue.ack_many(batch)
        except QueueUnavailable:
            pass  # unacked messages are redelivered; claim() then sees the finished job and acks it

    def _ack_loop(self) -> None:
        while not self._stop.is_set():
            try:
                first = self._ack_queue.get(timeout=0.2)
            except Empty:
                continue
            self._flush_acks(first)

    # -- gateway ---------------------------------------------------------------------------------
    def queue_depth(self) -> int:
        try:
            return self.store.queued_count()
        except QueueUnavailable:
            return -1

    def submit(self, user_id: str) -> dict | None:
        """Returns the 202 body, None when the queue is full. Raises QueueUnavailable on infra errors."""
        job_id = uuid4().hex
        created = self.store.create_if_room(job_id, user_id, self.max_queue_size)
        if created is None:
            self.metrics.inc_async_job("rejected_queue_full")
            self.metrics.set_async_queue_depth(self.max_queue_size)
            return None
        try:
            self.queue.publish({"job_id": job_id})
        except QueueUnavailable:
            self.store.delete(job_id)
            self.metrics.inc_async_job("rejected_queue_unavailable")
            raise
        self.metrics.set_async_queue_depth(created["queue_depth"])
        self.metrics.inc_async_job("queued")
        self._maybe_purge()
        return {
            "job_id": job_id,
            "status": "queued",
            "queued_at": created["queued_at"],
            "queue_depth": created["queue_depth"],
            "status_url": f"{JOBS_PREFIX}{job_id}",
        }

    def get(self, job_id: str) -> dict | None:
        record = self.store.get(job_id)
        if record is None:
            return None
        record = dict(record)
        record.pop("attempts", None)
        return record

    def _maybe_purge(self) -> None:
        now = monotonic()
        if now - self._last_purge < 60.0:
            return
        self._last_purge = now
        try:
            self.store.purge_finished(self.retention_s)
        except QueueUnavailable:
            pass

    # -- worker ----------------------------------------------------------------------------------
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                messages = self.queue.pull(max_messages=1)
            except QueueUnavailable:
                self._stop.wait(1.0)
                continue
            if not messages:
                self._stop.wait(self.idle_sleep_s)
                continue
            for ack_id, payload in messages:
                self.process_message(ack_id, payload)

    def process_message(self, ack_id: str, payload: dict) -> str:
        """Handle one delivery. Returns 'acked' or 'nacked' (exposed for tests)."""
        job_id = payload.get("job_id") if isinstance(payload, dict) else None
        if not isinstance(job_id, str):
            self._ack(ack_id)  # malformed message: drop it
            return "acked"
        try:
            claim = self.store.claim(job_id)
        except QueueUnavailable:
            self.queue.nack(ack_id)
            return "nacked"
        if claim is None:  # finished already (redelivery) or deleted
            self._ack(ack_id)
            return "acked"

        if claim["attempts"] > self.max_attempts:
            self._finish(job_id, ack_id, queue_wait_ms=claim["queue_wait_ms"], processing_ms=0.0,
                         upstream_status=None, body={"error": {
                             "code": "max_attempts_exceeded",
                             "message": f"Job failed after {self.max_attempts} attempts.",
                         }}, timing={})
            return "acked"

        started = monotonic()
        try:
            upstream_status, body, timing = self.executor(claim["user_id"])
        except Exception as error:  # executor bug: retry through redelivery
            self.queue.nack(ack_id)
            if self.emit_logs:
                emit_structured_log({
                    "event": "async_job_retry", "serving_mode": "async", "job_id": job_id,
                    "error_code": f"worker_error_{type(error).__name__}",
                }, stream=self.log_stream)
            return "nacked"
        processing_ms = (monotonic() - started) * 1000.0

        if upstream_status in (502, 503, 504) and claim["attempts"] < self.max_attempts:
            self.queue.nack(ack_id)  # transient upstream failure: let Pub/Sub redeliver
            return "nacked"

        self._finish(job_id, ack_id, queue_wait_ms=claim["queue_wait_ms"], processing_ms=processing_ms,
                     upstream_status=upstream_status, body=body, timing=timing)
        return "acked"

    def _finish(self, job_id, ack_id, *, queue_wait_ms, processing_ms, upstream_status, body, timing) -> None:
        succeeded = upstream_status == 200 and isinstance(body, dict) and "error" not in body
        final_status = "succeeded" if succeeded else "failed"
        error = None
        if not succeeded:
            error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {
                "code": "upstream_error", "message": f"Upstream returned HTTP {upstream_status}.",
            }
        try:
            job_e2e_ms = self.store.finish(
                job_id, status=final_status, processing_ms=processing_ms, upstream_status=upstream_status,
                timing=timing, result=body if succeeded else None, error=error,
            )
        except QueueUnavailable:
            self.queue.nack(ack_id)
            return
        self._ack(ack_id)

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
                "queue_backend": "pubsub",
                "http_status": upstream_status,
                "job_status": final_status,
                "job_id": job_id,
                "model_version": model,
                "queue_wait_ms": round(queue_wait_ms, 2),
                "processing_ms": round(processing_ms, 2),
                "duration_ms": round(job_e2e_ms, 2),
                "db_ms": timing.get("upstream_db_ms"),
                "pipeline_ms": timing.get("upstream_pipeline_ms"),
                "error_code": None if succeeded else error.get("code"),
            }
            if summary:
                log_record.update(summary)
            emit_structured_log(log_record, stream=self.log_stream)
