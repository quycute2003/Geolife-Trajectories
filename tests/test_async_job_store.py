"""Firestore REST and queue behavior with a deterministic in-process HTTP double."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

import pytest

from geolife_inference import async_job_store
from geolife_inference.async_jobs import AsyncJobManager, JOBS_INFER_PATH, create_async_app
from test_observability_async import wsgi_call


class FakeResponse:
    def __init__(self, status, payload, *, metadata=False):
        self.status = status
        self.payload = payload
        self.metadata = metadata

    def read(self):
        return json.dumps(self.payload).encode()

    def getheader(self, name):
        return "Google" if self.metadata and name == "Metadata-Flavor" else None


class FakeFirestore:
    def __init__(self, monkeypatch):
        self.documents = {}
        self.calls = []
        self.connections = []
        self.metadata_calls = 0
        self.fault = lambda method, fields: None
        self.drop_create_response = False
        self.reject_token = None

        def connect(host, *, timeout):
            connection = FakeConnection(self, host, timeout)
            self.connections.append(connection)
            return connection

        monkeypatch.setattr(async_job_store.http.client, "HTTPConnection", connect)
        monkeypatch.setattr(async_job_store.http.client, "HTTPSConnection", connect)
        monkeypatch.setattr(async_job_store, "sleep", lambda _: None)

    def respond(self, method, path, fields, headers):
        if path.startswith("/computeMetadata/"):
            assert headers == {"Metadata-Flavor": "Google"}
            self.metadata_calls += 1
            return FakeResponse(200, {"access_token": f"test-{self.metadata_calls}", "expires_in": 3600}, metadata=True)
        if self.reject_token and headers.get("Authorization") == self.reject_token:
            return FakeResponse(401, {})
        status = self.fault(method, fields)
        if status:
            return FakeResponse(status, {"error": "latitude 39.95555 user_id 101"})
        url = urlsplit(path)
        params = parse_qs(url.query)
        if method == "POST":
            job_id = params["documentId"][0]
            if job_id in self.documents:
                return FakeResponse(409, {})
            self.documents[job_id] = fields
            if self.drop_create_response:
                self.drop_create_response = False
                raise ConnectionResetError
        else:
            job_id = url.path.rsplit("/", 1)[-1]
            if job_id not in self.documents:
                return FakeResponse(404, {})
            if method == "PATCH":
                assert params["currentDocument.exists"] == ["true"]
                assert set(params["updateMask.fieldPaths"]) == fields.keys()
                self.documents[job_id].update(fields)
        return FakeResponse(200, {"fields": self.documents[job_id]})


class FakeConnection:
    def __init__(self, service, host, timeout):
        assert timeout > 0
        self.service = service
        self.host = host
        self.sock = object()

    def request(self, method, path, body=None, headers=None):
        fields = json.loads(body)["fields"] if body else {}
        headers = headers or {}
        self.service.calls.append((method, path, fields, headers.copy()))
        self.response = self.service.respond(method, path, fields, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.sock = None


@pytest.fixture
def firestore(monkeypatch):
    fake = FakeFirestore(monkeypatch)
    store = async_job_store.FirestoreJobStore("example", "geolife_async_jobs", ttl_s=86400, emulator_host="localhost:8080")
    return fake, store


def test_firestore_lifecycle_and_emulator_keepalive_across_threads(firestore):
    service, store = firestore
    job_id = "a" * 32
    now = datetime.now(timezone.utc).isoformat()
    record = {"job_id": job_id, "status": "queued", "queued_at": now, "started_at": None}
    store.create(record)
    assert service.documents[job_id]["queued_at"] == {"timestampValue": now}
    assert service.documents[job_id]["started_at"] == {"nullValue": None}
    assert store.get(job_id) == record
    changes = {
        "status": "succeeded", "processing_ms": 4.25,
        "upstream_status": 200, "result": {"locations": [{"latitude": 39.95555, "longitude": 116.31111}]},
    }
    thread = Thread(target=store.update, args=(job_id, changes))
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert store.get(job_id) == {**record, **changes}
    assert service.documents[job_id]["processing_ms"] == {"doubleValue": 4.25}
    assert service.documents[job_id]["upstream_status"] == {"integerValue": "200"}
    assert isinstance(service.documents[job_id]["result_json"]["stringValue"], str)
    assert len(service.connections) == 1
    assert service.connections[0].host == "localhost:8080"
    assert all("Authorization" not in headers for _, _, _, headers in service.calls)
    assert store.get("b" * 32) is None
    service.documents[job_id]["expire_at"]["timestampValue"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    assert store.get(job_id) is None


def test_retry_create_keeps_job_id_after_lost_response(firestore):
    service, store = firestore
    service.drop_create_response = True
    record = {"job_id": "a" * 32, "status": "queued"}
    store.create(record)
    posts = [path for method, path, _, _ in service.calls if method == "POST"]
    assert len(posts) == 2
    assert posts[0] == posts[1]
    assert len(service.documents) == 1
    assert store.get(record["job_id"]) == record


def test_workload_identity_token_cached_and_refreshed_on_401(monkeypatch):
    service = FakeFirestore(monkeypatch)
    store = async_job_store.FirestoreJobStore("example", "geolife_async_jobs", ttl_s=86400)
    record = {"job_id": "a" * 32, "status": "queued"}
    store.create(record)
    assert store.get(record["job_id"]) == record
    assert service.metadata_calls == 1
    service.reject_token = "Bearer test-1"
    assert store.get(record["job_id"]) == record
    assert service.metadata_calls == 2
    assert service.calls[-1][3]["Authorization"] == "Bearer test-2"
    assert {connection.host for connection in service.connections} == {"firestore.googleapis.com", "metadata.google.internal"}


def test_reserved_slot_prevents_concurrent_create_and_is_released_on_error(firestore):
    service, store = firestore
    writing = Event()
    release = Event()

    def fault(method, fields):
        if method == "POST":
            writing.set()
            assert release.wait(5)
            return 503
        return None

    service.fault = fault
    manager = AsyncJobManager(lambda _: None, max_queue_size=1, store=store, emit_logs=False)
    app = create_async_app(manager)

    def submit():
        return wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(submit)
        try:
            assert writing.wait(5)
            rejected = submit()
            assert rejected["status"] == 503
            assert rejected["body"]["error"]["code"] == "queue_full"
            assert len(service.calls) == 1
        finally:
            release.set()
        unavailable = pending.result(timeout=5)
    assert unavailable["status"] == 503
    assert unavailable["body"]["error"]["code"] == "job_store_unavailable"
    assert manager.queue_depth() == 0
    assert not service.documents

    service.fault = lambda method, fields: 503 if method == "GET" else None
    accepted = submit()
    assert accepted["status"] == 202
    unavailable = wsgi_call(app, accepted["body"]["status_url"])
    assert unavailable["status"] == 503
    assert unavailable["body"]["error"]["code"] == "job_store_unavailable"
    assert "39.95555" not in unavailable["raw"]
    assert wsgi_call(app, "/health")["body"]["job_store"] == "firestore"


def test_worker_continues_after_store_errors_and_logs_stay_private(firestore):
    service, store = firestore
    running_failures = 3
    terminal_failures = 3
    completed = Event()
    upstream_calls = []

    def fault(method, fields):
        nonlocal running_failures, terminal_failures
        if method != "PATCH":
            return None
        status = fields["status"]["stringValue"]
        if status == "running" and running_failures:
            running_failures -= 1
            return 503
        if status == "succeeded" and terminal_failures:
            terminal_failures -= 1
            return 503
        if status == "succeeded":
            completed.set()
        return None

    def infer(user_id):
        upstream_calls.append(user_id)
        return 200, {"user_id": user_id, "locations": [{"latitude": 39.95555, "longitude": 116.31111}]}, {}

    service.fault = fault
    log_stream = StringIO()
    manager = AsyncJobManager(infer, store=store, workers=1, log_stream=log_stream)
    ids = [manager.submit("101")["job_id"] for _ in range(3)]
    manager.start()
    try:
        assert completed.wait(5)
        deadline = monotonic() + 5
        while "succeeded" not in log_stream.getvalue() and monotonic() < deadline:
            sleep(0.01)
        failed_to_start = manager.get(ids[0])
        assert failed_to_start["status"] == "failed"
        assert failed_to_start["error"]["code"] == "job_store_unavailable"
        assert manager.get(ids[1])["status"] == "running"
        assert manager.get(ids[2])["status"] == "succeeded"
        assert upstream_calls == ["101", "101"]
        logs = [json.loads(line) for line in log_stream.getvalue().splitlines()]
        assert [row["phase"] for row in logs if row["event"] == "async_job_store_error"] == ["running", "terminal"]
        assert len([row for row in logs if row["event"] == "async_job_completed"]) == 2
        for value in ("user_id", "latitude", "longitude", "39.95555", "116.31111"):
            assert value not in log_stream.getvalue()
            assert value not in manager.metrics.render_prometheus()
    finally:
        manager.stop()
