# CP3 · Tuần 5B · Monitoring và Logging trên Google Cloud Observability

Cập nhật **2026-11-26**. Triển khai và kiểm chứng hệ thống quan sát (Observability) trên cụm GKE
`geolife-cp2` sử dụng **Google Cloud Observability** (tương đương AWS CloudWatch: Cloud Logging,
Cloud Monitoring Log-based Metrics, Dashboard & Alerting Policies) song song với endpoint `GET /metrics`
chuẩn Prometheus trong ứng dụng.

---

## 1. Structured JSON Logging (Cloud Logging · Không lộ GPS / `user_id`)

Cả `geolife-inference-cp3` (Sync) và `geolife-async` (Async) đều ghi 1 dòng JSON chuẩn Cloud Logging
ra `stdout` (GKE tự thu về **Cloud Logging → Logs Explorer** với `severity` và `jsonPayload.*`).
Module [src/geolife_inference/observability.py](../../src/geolife_inference/observability.py) chặn
tuyệt đối mọi trường nhạy cảm (`latitude`, `longitude`, `points`, `locations`, `candidate`, `pois`,
`user_id`, `dsn`, `password`) — được kiểm chứng cả ở unit test lẫn trên log thật từ pod GKE sau
432 lượt benchmark (`privacy_clean: true` cho cả 28 dòng Sync và 12 dòng Async lấy mẫu cuối phiên).

### Mẫu log thật thu từ cụm GKE (`geolife-knative`)

**Sync (`geolife-inference-cp3`):**
```json
{
  "timestamp": "2026-11-26T07:44:15.638687+00:00",
  "severity": "INFO",
  "event": "inference_request",
  "endpoint": "/v2/locations/infer",
  "serving_mode": "sync",
  "http_status": 200,
  "model_version": "dbscan-v1",
  "duration_ms": 37.04,
  "db_ms": 35.37,
  "pipeline_ms": 0.0,
  "precomputed": true,
  "pipeline_version": "0.2.0",
  "config_version": "baseline-v1",
  "data_snapshot_id": "geolife-1.3-full-v1",
  "input_points_bucket": "precomputed_gt_100k",
  "stay_events": 497,
  "locations_count": 17,
  "pois_count": 6,
  "home_status": "unknown",
  "home_unknown_reason": "ambiguous_candidates",
  "office_status": "predicted"
}
```

**Async (`geolife-async`):**
```json
{
  "timestamp": "2026-11-26T07:44:15.644062+00:00",
  "severity": "INFO",
  "event": "async_job_completed",
  "endpoint": "/v2/jobs/infer",
  "serving_mode": "async",
  "http_status": 200,
  "job_status": "succeeded",
  "job_id": "5a809e71d60b4b83a77c8e24d4a4858f",
  "model_version": "dbscan-v1",
  "queue_wait_ms": 65.09,
  "processing_ms": 73.55,
  "duration_ms": 138.65,
  "db_ms": 35.37,
  "pipeline_ms": 0.0,
  "queue_depth": 0,
  "pipeline_version": "0.2.0",
  "config_version": "baseline-v1",
  "data_snapshot_id": "geolife-1.3-full-v1",
  "input_points_bucket": "precomputed_gt_100k",
  "stay_events": 497,
  "locations_count": 17,
  "pois_count": 6,
  "home_status": "unknown",
  "home_unknown_reason": "ambiguous_candidates",
  "office_status": "predicted"
}
```

---

## 2. Google Cloud Monitoring (Log-based Metrics, Dashboard & Alerting)

Cấu hình tái lập bằng [scripts/setup_gcp_observability.sh](../../scripts/setup_gcp_observability.sh)
trên project `project-03fd42dd-48b7-4be5-842`:

| Thành phần GCP | Tên tài nguyên | Mục đích & Bộ lọc / Ngưỡng |
| --- | --- | --- |
| Log-based Counter | `geolife_cp3_request_count` | Đếm lưu lượng theo `serving_mode`, `model_version`, `http_status`, `home_status`, `office_status` (không gắn `user_id` để giữ cardinality thấp) |
| Log-based Distribution | `geolife_cp3_duration_ms` | Phân bố `jsonPayload.duration_ms` theo `serving_mode` và `model_version` để tính p50/p95 trực tiếp trên Cloud Monitoring |
| Log-based Distribution | `geolife_cp3_queue_wait_ms` | Phân bố `jsonPayload.queue_wait_ms` của `async_job_completed` |
| Log-based Counter | `geolife_cp3_error_count` | Đếm sự cố `jsonPayload.http_status >= 500` |
| Monitoring Dashboard | `GeoLife CP3 · GKE Serving & Observability` | 6 biểu đồ: Request rate (Sync vs Async), Latency p95, Async Queue Wait p95, 5xx Errors, GKE Container CPU, GKE Container Memory |
| Alerting Policy 1 | `GeoLife CP3 · High Inference Latency (p95 > 5000 ms)` | Cảnh báo khi `geolife_cp3_duration_ms` p95 vượt 5.000 ms trong cửa sổ 5 phút |
| Alerting Policy 2 | `GeoLife CP3 · Server 5xx Errors Detected` | Cảnh báo khi xuất hiện ≥ 1 lỗi 5xx trong cửa sổ 5 phút |

### Xác minh thực tế trên Google Cloud Console (2026-11-26 / 2026-11-28)

- Dashboard **`GeoLife CP3 · GKE Serving & Observability`** hiển thị đầy đủ time series cho
  `geolife_cp3_duration_ms`, `geolife_cp3_queue_wait_ms`, GKE Container CPU và Memory
  (`api`, `async-gateway`); biểu đồ `Server 5xx Error Count` ghi nhận `0 time series` (khớp 0 lỗi 5xx
  trên 432 lượt benchmark).
- **Alerting Policy 1 đã kích hoạt thực tế** trong đợt tải burst ngày 2026-11-26 từ metric
  `logging/user/geolife_cp3_duration_ms`: vượt ngưỡng `5000.000 ms` với giá trị quan sát
  **`6458.935 ms`** (14:44 ICT) và **`9688.402 ms`** (14:45 ICT). Policy 2 không kích hoạt (0 lỗi 5xx).

---

## 3. Prometheus `GET /metrics` nội bộ

Song song với Cloud Logging/Monitoring, cả hai dịch vụ đều mở `GET /metrics` (đã xác minh sau lượt
benchmark: **53 dòng** từ `geolife-inference-cp3` và **60 dòng** từ `geolife-async`):

- `geolife_http_requests_total{endpoint,status_class,model_version,serving_mode}`
- `geolife_request_duration_ms_bucket` / `_sum` / `_count`
- `geolife_stage_duration_ms_sum` / `_count` (`db_read`, `pipeline`, `queue_wait`, `processing`)
- `geolife_inference_outcome_total{role,status,reason,model_version}` (giám sát tỷ lệ `unknown` và lý do theo thời gian thực)
- `geolife_input_points_bucket_total{bucket,model_version}`
- `geolife_async_queue_depth` và `geolife_async_jobs_total{status}`
