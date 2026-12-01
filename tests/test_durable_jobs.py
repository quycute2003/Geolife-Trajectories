"""Tests for the Pub/Sub + PostgreSQL async job backend, using in-memory fakes for both services."""
from collections import deque
from io import StringIO
import json
from threading import Lock
from time import monotonic, sleep

import pytest

from geolife_inference.async_jobs import JOBS_INFER_PATH, create_async_app
from geolife_inference.durable_jobs import DurableJobManager, PubSubRestClient, QueueUnavailable
from geolife_inference.observability import METRICS_PATH

from test_observability_async import wsgi_call


class FakeStore:
    """Mimics PostgresJobStore with the same method contract."""

    def __init__(self):
        self.jobs = {}
        self.lock = Lock()
        self.down = False

    def _check(self):
        if self.down:
            raise QueueUnavailable("store down")

    def create_if_room(self, job_id, user_id, max_queued):
        self._check()
        with self.lock:
            depth = sum(1 for job in self.jobs.values() if job["status"] == "queued")
            if depth >= max_queued:
                return None
            self.jobs[job_id] = {
                "job_id": job_id, "user_id": user_id, "status": "queued", "queued_mono": monotonic(),
                "queued_at": "2026-12-01T00:00:00+00:00", "started_at": None, "finished_at": None,
                "queue_wait_ms": None, "processing_ms": None, "job_e2e_ms": None, "upstream_status": None,
                "upstream_server_ms": None, "upstream_db_ms": None, "upstream_pipeline_ms": None,
                "result": None, "error": None, "attempts": 0,
            }
            return {"queued_at": "2026-12-01T00:00:00+00:00", "queue_depth": depth + 1}

    def delete(self, job_id):
        self.jobs.pop(job_id, None)

    def queued_count(self):
        self._check()
        return sum(1 for job in self.jobs.values() if job["status"] == "queued")

    def get(self, job_id):
        self._check()
        job = self.jobs.get(job_id)
        if job is None:
            return None
        return {k: v for k, v in job.items() if k not in ("user_id", "queued_mono")}

    def claim(self, job_id):
        self._check()
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job["status"] not in ("queued", "running"):
                return None
            job["status"] = "running"
            job["attempts"] += 1
            job["queue_wait_ms"] = round((monotonic() - job["queued_mono"]) * 1000.0, 2)
            return {"user_id": job["user_id"], "attempts": job["attempts"], "queue_wait_ms": job["queue_wait_ms"]}

    def finish(self, job_id, *, status, processing_ms, upstream_status, timing, result, error):
        self._check()
        job = self.jobs[job_id]
        job.update(status=status, processing_ms=round(processing_ms, 2), upstream_status=upstream_status,
                   upstream_server_ms=timing.get("upstream_server_ms"), upstream_db_ms=timing.get("upstream_db_ms"),
                   upstream_pipeline_ms=timing.get("upstream_pipeline_ms"), result=result, error=error,
                   job_e2e_ms=round((monotonic() - job["queued_mono"]) * 1000.0, 2))
        return job["job_e2e_ms"]

    def purge_finished(self, older_than_s):
        return 0


class FakePubSub:
    """At-least-once queue: unacked (nacked) messages go back to the end of the queue."""

    def __init__(self):
        self.pending = deque()
        self.inflight = {}
        self.counter = 0
        self.lock = Lock()
        self.down = False
        self.acked = 0

    def publish(self, payload):
        if self.down:
            raise QueueUnavailable("pubsub down")
        with self.lock:
            self.pending.append(payload)
        return "msg"

    def pull(self, max_messages=1):
        with self.lock:
            out = []
            while self.pending and len(out) < max_messages:
                self.counter += 1
                ack_id = f"ack-{self.counter}"
                payload = self.pending.popleft()
                self.inflight[ack_id] = payload
                out.append((ack_id, payload))
            return out

    def ack(self, ack_id):
        self.ack_many([ack_id])

    def ack_many(self, ack_ids):
        with self.lock:
            self.ack_calls = getattr(self, "ack_calls", 0) + 1
            for ack_id in ack_ids:
                self.inflight.pop(ack_id, None)
                self.acked += 1

    def nack(self, ack_id):
        with self.lock:
            payload = self.inflight.pop(ack_id, None)
            if payload is not None:
                self.pending.append(payload)

    def crash_redeliver_all(self):
        """Simulate a worker pod dying: every unacked delivery becomes visible again."""
        with self.lock:
            for payload in self.inflight.values():
                self.pending.append(payload)
            self.inflight.clear()


RESULT = {
    "user_id": "101", "model_version": "dbscan-v1", "pipeline_version": "0.2.0",
    "config_version": "baseline-v1", "data_snapshot_id": "geolife-1.3-full-v1",
    "diagnostics": {"input_points": 13738, "stay_events": 29},
    "locations": [{"latitude": 39.95555, "longitude": 116.31111}], "pois": [],
    "home": {"status": "predicted", "candidate": {"latitude": 39.95555, "longitude": 116.31111}},
    "office": {"status": "unknown", "reason": "insufficient_evidence"},
}
TIMING = {"upstream_server_ms": 42.5, "upstream_db_ms": 15.0, "upstream_pipeline_ms": 27.5}


def ok_executor(user_id):
    return 200, dict(RESULT, user_id=user_id), TIMING


def make_manager(executor=ok_executor, *, run_workers=False, max_queue_size=64, log_stream=None, **kwargs):
    store, queue = FakeStore(), FakePubSub()
    manager = DurableJobManager(executor, store, queue, workers=2, max_queue_size=max_queue_size,
                                run_workers=run_workers, log_stream=log_stream or StringIO(),
                                idle_sleep_s=0.01, **kwargs)
    return manager, store, queue


def drain(manager, queue):
    while True:
        messages = queue.pull(max_messages=1)
        if not messages:
            return
        for ack_id, payload in messages:
            manager.process_message(ack_id, payload)


def test_gateway_and_worker_threads_complete_jobs_with_timings_and_clean_logs():
    log_buf = StringIO()
    manager, store, queue = make_manager(run_workers=True, log_stream=log_buf)
    manager.start()
    try:
        app = create_async_app(manager)
        health = wsgi_call(app, "/health")
        assert health["body"]["backend"] == "pubsub"

        accepted = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
        assert accepted["status"] == 202
        job_id = accepted["body"]["job_id"]
        assert queue.down is False

        deadline = monotonic() + 5.0
        while monotonic() < deadline:
            res = wsgi_call(app, f"/v2/jobs/{job_id}")
            if res["body"]["status"] in ("succeeded", "failed"):
                break
            sleep(0.02)
        body = res["body"]
        assert body["status"] == "succeeded"
        assert body["result"]["model_version"] == "dbscan-v1"
        assert body["upstream_db_ms"] == 15.0
        assert body["job_e2e_ms"] >= body["queue_wait_ms"] >= 0.0
        assert "attempts" not in body
        # More jobs: all finish, and the background acker sends their acks (possibly batched).
        ids = [wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "117"})["body"]["job_id"] for _ in range(6)]
        deadline = monotonic() + 5.0
        while monotonic() < deadline and any(store.jobs[i]["status"] != "succeeded" for i in ids):
            sleep(0.02)
        assert all(store.jobs[i]["status"] == "succeeded" for i in ids)
    finally:
        manager.stop()

    assert queue.acked == 7
    assert queue.inflight == {}

    raw_logs = log_buf.getvalue()
    record = json.loads(raw_logs.strip().splitlines()[-1])
    assert record["event"] == "async_job_completed"
    assert record["queue_backend"] == "pubsub"
    assert record["queue_wait_ms"] >= 0.0
    for sensitive in ("39.95555", "116.31111", "latitude", "longitude", '"user_id"'):
        assert sensitive not in raw_logs
    prom = wsgi_call(create_async_app(manager), METRICS_PATH)["raw"]
    assert 'geolife_async_jobs_total{status="succeeded"} 7' in prom


def test_backpressure_counts_only_waiting_jobs():
    manager, store, queue = make_manager(max_queue_size=2)
    app = create_async_app(manager)
    assert wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["status"] == 202
    assert wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["status"] == 202
    full = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
    assert full["status"] == 503
    assert full["body"]["error"]["code"] == "queue_full"

    # A worker taking one job frees a slot even before it finishes.
    ack_id, payload = queue.pull(1)[0]
    store.claim(payload["job_id"])
    assert wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["status"] == 202


def test_publish_failure_returns_503_and_leaves_no_orphan_job():
    manager, store, queue = make_manager()
    queue.down = True
    res = wsgi_call(create_async_app(manager), JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
    assert res["status"] == 503
    assert res["body"]["error"]["code"] == "queue_unavailable"
    assert store.jobs == {}


def test_job_survives_worker_crash_and_duplicate_delivery_is_ignored():
    manager, store, queue = make_manager()
    app = create_async_app(manager)
    job_id = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["body"]["job_id"]

    # Worker pulls the message, then the pod dies before acking.
    queue.pull(1)
    queue.crash_redeliver_all()

    # A fresh worker (new pod, new manager, same store and subscription) finishes the job.
    fresh = DurableJobManager(ok_executor, store, queue, run_workers=False, log_stream=StringIO())
    drain(fresh, queue)
    job = wsgi_call(app, f"/v2/jobs/{job_id}")["body"]
    assert job["status"] == "succeeded"
    assert store.jobs[job_id]["attempts"] == 1

    # Pub/Sub may deliver the same message again: it is acked without re-running inference.
    calls = []
    counting = DurableJobManager(lambda u: calls.append(u) or ok_executor(u), store, queue,
                                 run_workers=False, log_stream=StringIO())
    assert counting.process_message("dup", {"job_id": job_id}) == "acked"
    assert calls == []


def test_transient_upstream_errors_retry_then_fail_after_max_attempts():
    attempts = []

    def flaky(user_id):
        attempts.append(user_id)
        if len(attempts) == 1:
            return 503, {"error": {"code": "history_unavailable", "message": "busy"}}, {}
        return 200, dict(RESULT), TIMING

    manager, store, queue = make_manager(flaky)
    app = create_async_app(manager)
    job_id = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["body"]["job_id"]
    drain(manager, queue)
    assert len(attempts) == 2
    assert store.jobs[job_id]["status"] == "succeeded"

    always_down = lambda user_id: (504, {"error": {"code": "upstream_timeout", "message": "slow"}}, {})  # noqa: E731
    manager2, store2, queue2 = make_manager(always_down, max_attempts=3)
    job2 = wsgi_call(create_async_app(manager2), JOBS_INFER_PATH, method="POST", body={"user_id": "101"})["body"]["job_id"]
    drain(manager2, queue2)
    job = store2.jobs[job2]
    assert job["status"] == "failed"
    assert job["attempts"] == 3
    assert job["error"]["code"] == "upstream_timeout"


def test_permanent_upstream_error_fails_without_retry():
    manager, store, queue = make_manager(lambda u: (404, {"error": {"code": "user_not_found", "message": "x"}}, {}))
    job_id = wsgi_call(create_async_app(manager), JOBS_INFER_PATH, method="POST", body={"user_id": "999"})["body"]["job_id"]
    drain(manager, queue)
    assert store.jobs[job_id]["status"] == "failed"
    assert store.jobs[job_id]["attempts"] == 1
    assert store.jobs[job_id]["upstream_status"] == 404


def test_store_outage_returns_503_on_poll():
    manager, store, queue = make_manager()
    store.down = True
    res = wsgi_call(create_async_app(manager), "/v2/jobs/abc")
    assert res["status"] == 503
    assert res["body"]["error"]["code"] == "queue_unavailable"


def test_rest_client_reuses_one_connection_and_retries_a_dropped_socket(monkeypatch):
    sent, opened = [], []

    class FakeResp:
        def __init__(self, body, status=200):
            self.body, self.status = json.dumps(body).encode("utf-8"), status

        def read(self):
            return self.body

    class FakeConn:
        def __init__(self, host, timeout):
            opened.append(host)
            self.sock, self.timeout = None, timeout

        def request(self, method, path, body, headers):
            if FakeConn.drop_once:
                FakeConn.drop_once = False
                raise ConnectionResetError("server closed idle keep-alive socket")
            sent.append((self, path, json.loads(body.decode("utf-8")), headers.get("Authorization")))
            self.path = path

        def getresponse(self):
            if self.path.endswith(":publish"):
                return FakeResp({"messageIds": ["1"]})
            if self.path.endswith(":pull"):
                return FakeResp({"receivedMessages": [{"ackId": "a1", "message": {"data": "eyJqb2JfaWQiOiAiajEifQ=="}}]})
            return FakeResp({})

        def close(self):
            pass

    FakeConn.drop_once = False
    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", "localhost:8085")
    import geolife_inference.durable_jobs as durable

    monkeypatch.setattr(durable.http.client, "HTTPConnection", FakeConn)
    client = PubSubRestClient("demo", "jobs", "jobs-worker")
    assert client.publish({"job_id": "j1"}) == "1"
    assert client.pull(1) == [("a1", {"job_id": "j1"})]
    client.ack_many(["a1", "a2"])
    assert opened == ["localhost:8085"]  # three calls, one connection
    _, path, body, auth = sent[0]
    assert path == "/v1/projects/demo/topics/jobs:publish"
    assert auth is None
    assert json.loads(__import__("base64").b64decode(body["messages"][0]["data"])) == {"job_id": "j1"}
    assert sent[1][1].endswith("projects/demo/subscriptions/jobs-worker:pull")
    assert sent[2][2] == {"ackIds": ["a1", "a2"]}

    FakeConn.drop_once = True
    client.ack("a3")  # first attempt hits a dropped socket, second succeeds on a new connection
    assert opened == ["localhost:8085", "localhost:8085"]
    assert sent[-1][2] == {"ackIds": ["a3"]}


@pytest.mark.parametrize("bad", [{}, {"job_id": 5}, "x"])
def test_malformed_messages_are_dropped(bad):
    manager, store, queue = make_manager()
    assert manager.process_message("a", bad) == "acked"


def test_rest_client_shares_kept_alive_connections_across_threads(monkeypatch):
    """The gateway serves each request on a new thread; publishes must still reuse connections."""
    from threading import Thread as T

    opened = []

    class Resp:
        status = 200

        def read(self):
            return b'{"messageIds": ["1"]}'

    class Conn:
        def __init__(self, host, timeout):
            opened.append(host)
            self.sock, self.timeout = None, timeout

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Resp()

        def close(self):
            pass

    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", "localhost:8085")
    import geolife_inference.durable_jobs as durable

    monkeypatch.setattr(durable.http.client, "HTTPConnection", Conn)
    client = PubSubRestClient("demo", "jobs", "jobs-worker")
    for _ in range(5):
        t = T(target=client.publish, args=({"job_id": "x"},))
        t.start()
        t.join()
    assert len(opened) == 1
