"""Tests for CP3 privacy-safe observability (Cloud Logging JSON + /metrics) and async job serving."""
from io import BytesIO, StringIO
import json
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from geolife_inference.api import HISTORY_INFER_PATH, INFER_PATH, create_app
from geolife_inference.async_jobs import AsyncJobManager, JOBS_INFER_PATH, create_async_app
from geolife_inference.observability import METRICS_PATH, MetricsRegistry


ROOT = Path(__file__).resolve().parents[1]


def wsgi_call(app, path, *, method="GET", body=None, content_type="application/json"):
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "CONTENT_TYPE": content_type if body is not None else "",
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": BytesIO(raw),
    }
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split()[0])
        captured["headers"] = dict(headers)

    payload = b"".join(app(environ, start_response))
    captured["raw"] = payload.decode("utf-8")
    if captured["headers"].get("Content-Type", "").startswith("application/json"):
        captured["body"] = json.loads(captured["raw"])
    return captured


def test_sync_api_emits_timing_headers_metrics_and_coordinate_free_cloud_logs(make_points):
    class FakeHistory:
        snapshot_id = "geolife-1.3-full-v1"

        def load_user(self, user_id):
            if user_id == "101":
                return make_points([0, 5, 10], user=user_id, latitude=39.91234, longitude=116.39876)
            return None

    log_buf = StringIO()
    metrics = MetricsRegistry()
    app = create_app(
        ROOT / "openapi.yaml",
        history=FakeHistory(),
        model_version="dbscan-v1",
        metrics=metrics,
        log_stream=log_buf,
        emit_logs=True,
    )

    ok = wsgi_call(app, HISTORY_INFER_PATH, method="POST", body={"user_id": "101"})
    assert ok["status"] == 200
    assert float(ok["headers"]["X-GeoLife-Server-Ms"]) >= 0.0
    assert float(ok["headers"]["X-GeoLife-DB-Ms"]) >= 0.0
    assert float(ok["headers"]["X-GeoLife-Pipeline-Ms"]) >= 0.0

    missing = wsgi_call(app, HISTORY_INFER_PATH, method="POST", body={"user_id": "999"})
    assert missing["status"] == 404

    v1 = wsgi_call(app, INFER_PATH, method="POST", body={
        "user_id": "secret-user-101",
        "points": [{"trajectory_id": "t", "latitude": 39.91234, "longitude": 116.39876, "timestamp": "2024-01-01T00:00:00Z"}],
    })
    assert v1["status"] == 200

    # Structured Cloud Logging output must never expose coordinates or user_id.
    lines = [line for line in log_buf.getvalue().splitlines() if line.strip()]
    assert len(lines) == 3
    ok_log = json.loads(lines[0])
    err_log = json.loads(lines[1])
    v1_log = json.loads(lines[2])
    assert ok_log["severity"] == "INFO"
    assert ok_log["event"] == "inference_request"
    assert ok_log["serving_mode"] == "sync"
    assert ok_log["model_version"] == "dbscan-v1"
    assert ok_log["data_snapshot_id"] == "geolife-1.3-full-v1"
    assert ok_log["input_points_bucket"] == "1_to_1k"
    assert ok_log["home_status"] == "unknown"
    assert ok_log["office_status"] == "unknown"
    assert "user_id" not in ok_log
    assert "user_id" not in v1_log
    assert err_log["severity"] == "WARNING"
    assert err_log["error_code"] == "user_not_found"

    raw_logs = log_buf.getvalue()
    for sensitive in ("39.91234", "116.39876", "secret-user-101", "latitude", "longitude"):
        assert sensitive not in raw_logs

    # /metrics must expose Prometheus counters/histograms without sensitive data.
    prom = wsgi_call(app, METRICS_PATH, method="GET")
    assert prom["status"] == 200
    assert "text/plain" in prom["headers"]["Content-Type"]
    text = prom["raw"]
    assert 'geolife_http_requests_total{endpoint="/v2/locations/infer",status_class="2xx",model_version="dbscan-v1",serving_mode="sync"} 1' in text
    assert 'geolife_http_requests_total{endpoint="/v2/locations/infer",status_class="4xx",model_version="dbscan-v1",serving_mode="sync"} 1' in text
    assert 'geolife_stage_duration_ms_count{stage="db_read",model_version="dbscan-v1",serving_mode="sync"} 2' in text
    assert 'geolife_input_points_bucket_total{bucket="1_to_1k",model_version="dbscan-v1"} 2' in text
    assert 'geolife_inference_outcome_total{role="home",status="unknown"' in text
    for sensitive in ("39.91234", "116.39876", "secret-user-101"):
        assert sensitive not in text


def test_async_job_lifecycle_separates_queue_wait_and_processing_and_enforces_backpressure():
    release = Event()
    started = Event()

    def fake_executor(user_id):
        if user_id == "404":
            return 404, {"error": {"code": "user_not_found", "message": "Missing user."}}, {}
        started.set()
        release.wait(timeout=5.0)
        return 200, {
            "user_id": user_id,
            "model_version": "dbscan-v1",
            "pipeline_version": "0.2.0",
            "config_version": "baseline-v1",
            "data_snapshot_id": "geolife-1.3-full-v1",
            "diagnostics": {"input_points": 13738, "stay_events": 29},
            "locations": [{"latitude": 39.95555, "longitude": 116.31111}],
            "pois": [],
            "home": {"status": "predicted", "candidate": {"latitude": 39.95555, "longitude": 116.31111}},
            "office": {"status": "unknown", "reason": "insufficient_evidence"},
        }, {"upstream_server_ms": 42.5, "upstream_db_ms": 15.0, "upstream_pipeline_ms": 27.5}

    log_buf = StringIO()
    manager = AsyncJobManager(fake_executor, workers=1, max_queue_size=1, log_stream=log_buf, emit_logs=True)
    manager.start()
    try:
        app = create_async_app(manager)

        # Validation rejects invalid input synchronously with 422.
        bad = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": 101})
        assert bad["status"] == 422
        assert bad["body"]["error"]["code"] == "validation_error"

        # Job 1 starts running immediately; Job 2 fills the single queue slot; Job 3 hits 503 backpressure.
        job1 = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
        assert job1["status"] == 202
        assert started.wait(timeout=3.0)

        job2 = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
        assert job2["status"] == 202

        job3 = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "101"})
        assert job3["status"] == 503
        assert job3["body"]["error"]["code"] == "queue_full"

        # Let Job 1 and Job 2 wait slightly so queue_wait_ms for Job 2 is visibly > 0.
        sleep(0.05)
        release.set()

        def wait_done(job_id):
            deadline = monotonic() + 5.0
            while monotonic() < deadline:
                res = wsgi_call(app, f"/v2/jobs/{job_id}", method="GET")
                assert res["status"] == 200
                if res["body"]["status"] in ("succeeded", "failed"):
                    return res["body"]
                sleep(0.02)
            raise AssertionError(f"Job {job_id} did not finish in time")

        done1 = wait_done(job1["body"]["job_id"])
        done2 = wait_done(job2["body"]["job_id"])
        assert done1["status"] == "succeeded"
        assert done2["status"] == "succeeded"
        assert done2["queue_wait_ms"] >= 30.0
        assert done2["job_e2e_ms"] >= done2["queue_wait_ms"]
        assert done2["upstream_db_ms"] == 15.0
        assert done2["result"]["model_version"] == "dbscan-v1"

        # Failed upstream job records structured error.
        job_fail = wsgi_call(app, JOBS_INFER_PATH, method="POST", body={"user_id": "404"})
        assert job_fail["status"] == 202
        done_fail = wait_done(job_fail["body"]["job_id"])
        assert done_fail["status"] == "failed"
        assert done_fail["upstream_status"] == 404
        assert done_fail["error"]["code"] == "user_not_found"

        # Unknown job_id returns 404.
        missing = wsgi_call(app, "/v2/jobs/does-not-exist", method="GET")
        assert missing["status"] == 404

        # Privacy check on async structured logs & metrics.
        raw_logs = log_buf.getvalue()
        for sensitive in ("39.95555", "116.31111", "latitude", "longitude"):
            assert sensitive not in raw_logs
        prom = wsgi_call(app, METRICS_PATH, method="GET")["raw"]
        assert 'geolife_async_jobs_total{status="succeeded"} 2' in prom
        assert 'geolife_async_jobs_total{status="failed"} 1' in prom
        assert 'geolife_async_jobs_total{status="rejected_queue_full"} 1' in prom
        assert 'geolife_stage_duration_ms_count{stage="queue_wait",model_version="dbscan-v1",serving_mode="async"} 2' in prom
    finally:
        release.set()
        manager.stop()
