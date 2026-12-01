# Kế hoạch CP3 · Serving (Sync vs Async), Monitoring, Drift và Tổng kết End-to-End

Cập nhật **2026-11-26**. Kế hoạch triển khai **Tuần 5 và Tuần 6 (CP3 — Checkpoint cuối)** trên
cụm GKE hiện có (`geolife-cp2`, `asia-southeast1-b`, namespace `geolife-knative`, Cloud SQL
`geolife-cp2-pg` với snapshot `geolife-1.3-full-v1`).

> **Nguyên tắc chi phí và phạm vi:** chạy toàn bộ thí nghiệm CP3 trên hạ tầng GKE + Cloud SQL +
> Cloud NAT đã có từ CP2, **không tạo thêm dịch vụ GCP tính phí mới** (không Cloud Load Balancer,
> không Memorystore/Pub/Sub ngoài cụm). Giữ nguyên CP2 image digest làm mốc đối chứng khi cần.

```mermaid
flowchart TD
    Client["Client / Load Generator (Cloud Shell -> Kourier)"] -->|"Sync: POST /v2/locations/infer"| Kourier["Kourier · Envoy"]
    Client -->|"Async: POST /v2/jobs/infer & GET /v2/jobs/{id}"| AsyncAPI["Async Gateway + Queue (trong GKE)"]
    Kourier --> Knative["Knative Service · geolife-inference (concurrency=1)"]
    AsyncAPI -->|"Worker pool (W cố định)"| Knative
    Knative --> CloudSQL["Cloud SQL PostgreSQL 18 · geolife-1.3-full-v1"]
    Knative -.->|"Structured JSON logs -> Cloud Logging"| CloudObs["Google Cloud Observability (Cloud Logging + Cloud Monitoring + Alerting)"]
    AsyncAPI -.->|"Structured JSON logs (queue_wait_ms, status)"| CloudObs
    Knative -.->|"/metrics (Prometheus text)"| Monitor["Snapshot /metrics & biểu đồ CP3"]
    AsyncAPI -.->|"/metrics (queue_depth, jobs_total)"| Monitor
    Offline["GeoLife 182 user + Kịch bản drift mô phỏng"] --> Drift["Phân tích Drift, Alert & Runbook"]
```

---

## 1. Tuần 5A · Thiết kế thí nghiệm Serving: Sync vs Async trên GKE

**Câu hỏi cốt lõi:**
- Sync trả kết quả lúc nào, còn Async trả gì trước và client lấy kết quả thế nào?
- `queue_wait_ms` (thời gian chờ hàng đợi / xếp hàng pod) khác `processing_ms` (thời gian đọc DB + suy luận) ra sao?
- `p50`, `p95` và `throughput` (req/s) trả lời những câu hỏi khác nhau nào khi mức concurrency tăng?

### 1.1 Thiết kế workload và biên đo (khóa trước khi chạy)

Tất cả lượt đo dùng cùng cụm GKE `geolife-cp2`, cùng snapshot `geolife-1.3-full-v1`, cấu hình
`baseline-v1` và model `dbscan-v1` (có đối chiếu mẫu với `heuristic-v1` khi cần).

| Nhóm workload | `user_id` đại diện | Số điểm GPS | Nhánh xử lý trên API | Ý nghĩa thực tế |
| --- | --- | ---: | --- | --- |
| Ngắn (`short`) | `117` | 341 | Suy luận trực tiếp | Khách mới, ít lịch sử |
| Điển hình (`typical`) | `101` | 13.738 | Suy luận trực tiếp | Khách hoạt động vừa (khớp mốc CP2) |
| Dài (`long`) | `125` | 96.522 | Suy luận trực tiếp | Khách lịch sử sát ngưỡng 100.000 điểm |
| Rất dài (`precomputed`) | `153` | 2.156.994 | Đọc kết quả tính trước | Khách lịch sử > 100.000 điểm trong DB |

- **Mức concurrency thử nghiệm:** `C = 1` (tuần tự, baseline), `C = 4` (tải vừa), `C = 8` (tải burst vượt số vCPU của Cloud SQL 1 vCPU và buộc Knative/queue xếp hàng).
- **Warm-up và số lượt lặp:**
  - Chạy **1 lượt warm-up cho mỗi pod/nhóm** trước khi tính thống kê (ghi riêng thời gian warm-up/cold-start, không xóa bỏ khỏi báo cáo).
  - Mỗi ô `(mode, workload, concurrency)`: tối thiểu **20–40 lượt đo hợp lệ** (với `long` `125` và `C=8`, đặt deadline hợp lý, ví dụ **30 s** cho sync để phân biệt rõ hoàn thành chậm vs timeout; báo riêng tỷ lệ vượt mốc **10 s** của CP2).
- **Biên thời gian (timing boundaries) bắt buộc tách rõ:**
  - **Sync:** `client_e2e_ms` (từ lúc gửi HTTP đến khi nhận xong JSON), `server_total_ms`, `db_read_ms`, `pipeline_ms`, và `overhead_or_queue_ms = client_e2e_ms - server_total_ms` (gồm mạng, Kourier, Knative Activator/queue và pod cold-start).
  - **Async:**
    - `submit_ms`: thời gian từ lúc gửi `POST /v2/jobs/infer` đến khi nhận `202 Accepted` + `job_id`.
    - `queue_wait_ms`: `started_at - queued_at` (thời gian nằm trong hàng đợi chờ worker rảnh).
    - `processing_ms`: `finished_at - started_at` (thời gian worker gọi suy luận).
    - `job_e2e_ms`: `finished_at - queued_at` (`= queue_wait_ms + processing_ms`).
    - `client_poll_e2e_ms`: từ lúc submit đến lúc client poll nhận trạng thái `succeeded`/`failed` (ghi rõ chu kỳ poll, ví dụ 250 ms).

### 1.2 Kiến trúc Async Job + Worker trên GKE

- Triển khai thêm dịch vụ nhẹ `geolife-async` trong cùng namespace `geolife-knative` (ClusterIP nội bộ, không mở public IP, không thêm dịch vụ GCP mới):
  - `POST /v2/jobs/infer` nhận `{"user_id": "..."}` → kiểm tra schema giống API v2 (sai kiểu trả ngay `422`) → tạo `job_id`, xếp hàng đợi có giới hạn kích thước (trả `503 queue_full` khi quá tải để minh họa backpressure) → trả ngay **`202 Accepted`** kèm `job_id`, `status: "queued"`, `queued_at`.
  - `GET /v2/jobs/{job_id}` → trả trạng thái (`queued`, `running`, `succeeded`, `failed`), toàn bộ mốc thời gian (`queued_at`, `started_at`, `finished_at`, `queue_wait_ms`, `processing_ms`, `job_e2e_ms`), và `result` hoặc `error` (ví dụ `404 user_not_found`, `422 history_too_large`).
  - **Worker pool cố định** (`ASYNC_WORKERS`, ví dụ `W = 2` hoặc `W = 4`) gọi vào chính URL nội bộ của Knative `geolife-inference` (`http://geolife-inference.geolife-knative.svc.cluster.local`), nên dùng chung Route Blue/Green, chung Secret Cloud SQL và đảm bảo 100% cùng kết quả suy luận.
- Kiểm chứng unit test cho toàn bộ vòng đời job (`queued → running → succeeded/failed`, giới hạn queue, không rơi job, không ghi GPS vào log).

### 1.3 Đầu ra và tiêu chí xong Tuần 5A

- [x] Chốt contract Async API (`POST /v2/jobs/infer`, `GET /v2/jobs/{job_id}`) và unit tests (`tests/test_observability_async.py`, 38/38 passed kèm contract/UI tests).
- [x] Bổ sung đo thời gian phía server (`X-GeoLife-Server-Ms`, `X-GeoLife-DB-Ms`, `X-GeoLife-Pipeline-Ms`) + triển khai `geolife-inference-cp3` và `geolife-async` lên cụm GKE `geolife-cp2` từ Artifact Registry digest `@sha256:9fae6d05...`.
- [x] Chạy benchmark Sync vs Async trên cụm GKE theo đủ ma trận workload (`117`, `101`, `125`, `153`) × concurrency (`1`, `4`, `8`), lưu JSON 24 ô + 8 warm-up tại `artifacts/cp3/cp3_gke_benchmark.json` (432 lượt đo, 0 lỗi, 0 timeout).
- [x] Vẽ 3 biểu đồ và phân tích trade-offs trong `reports/cp3/serving_benchmark.md` (phân bố p95, throughput, phân rã `DB`/`Pipeline`/`Overhead` vs `Queue Wait`/`Processing`).
- [x] Giải thích rõ trade-offs: Sync thắng tuyệt đối cho tác vụ nhanh/precomputed (`153`: 17,10 req/s, p95 463,5 ms); Async trả `202` trong ~200–300 ms trên mọi burst và giảm tranh chấp CPU/DB ở C=4, nhưng `job_e2e` chậm hơn Sync ở C=8 với `W=2` worker do `queue_wait` tăng.

---

## 2. Tuần 5B · Monitoring và Logging trên Google Cloud Observability (không lộ GPS)

**Câu hỏi cốt lõi:** cần ghi log và đo metric gì để phát hiện sớm chậm/lỗi/suy giảm chất lượng đầu ra mà vẫn không làm rò rỉ tọa độ GPS cá nhân?

Trên cụm GKE `geolife-cp2`, **Google Cloud Observability** (tương đương AWS CloudWatch) đã được bật
sẵn: GKE tự thu `stdout`/`stderr` của pod về **Cloud Logging**, sau đó dùng **Cloud Monitoring**
để tạo **Log-based Metrics**, **Dashboard** và **Alerting Policies** ngay trên Google Cloud Console
(50 GiB log/tháng miễn phí; giữ số lượng label thấp để tránh phát sinh phí cardinality).

### 2.1 Thiết kế Observability trong API và Async Gateway

- **Structured JSON logs ra `stdout` (tương thích trực tiếp Cloud Logging):**
  - Mỗi request/job ghi đúng 1 dòng JSON gồm `severity` (`INFO`/`WARNING`/`ERROR`) và các trường
    `jsonPayload`: `timestamp`, `event`, `endpoint`, `serving_mode` (`sync`/`async`), `http_status`,
    `model_version`, `pipeline_version`, `config_version`, `data_snapshot_id`, `duration_ms`, `db_ms`,
    `pipeline_ms`, `queue_wait_ms` (nếu async), `input_points_bucket`, `stay_events`,
    `locations_count`, `home_status`, `office_status`, `home_unknown_reason`, `office_unknown_reason`,
    `error_code`.
  - **Quy tắc bảo mật bắt buộc (có unit test chặn vi phạm):** tuyệt đối **không ghi** `latitude`,
    `longitude`, tọa độ Home/Office/POI, mảng `points` hay `user_id` vào log hoặc metrics.
- **Cloud Monitoring (Log-based Metrics + Dashboard + Alerting trên GCP Console):**
  - Tạo Log-based Metrics trực tiếp từ `jsonPayload` của namespace `geolife-knative`:
    - Distribution metric cho `jsonPayload.duration_ms` và `jsonPayload.queue_wait_ms` (vẽ `p50`/`p95` theo `model_version` và `serving_mode`).
    - Counter metrics cho số request theo `http_status` (tính error rate) và `home_status`/`office_status` (theo dõi `unknown` rate).
  - Dựng 1 **Cloud Monitoring Dashboard** (`GeoLife CP3 Observability`) gồm: Request rate, p50/p95 latency, Queue wait, Error rate, `unknown` rate và CPU/RAM/Pod count của GKE.
  - Cấu hình **Cloud Monitoring Alerting Policies** khớp trực tiếp với Runbook ở mục 3.3.
- **Endpoint `GET /metrics` (định dạng Prometheus text, Python stdlib thuần):**
  - Giữ song song trong cả `geolife-inference` và `geolife-async` để kiểm thử cục bộ, chụp snapshot
    trong script benchmark và tương thích Managed Prometheus khi cần:
  - `geolife_http_requests_total{endpoint,status_class,model_version,serving_mode}`
  - `geolife_request_duration_ms_bucket` (histogram cho p50/p95/p99)
  - `geolife_stage_duration_ms_sum` / `_count` (`stage="db_read"|"pipeline"|"queue_wait"|"processing"`)
  - `geolife_inference_outcome_total{role,status,reason,model_version}`
  - `geolife_input_points_bucket_total{bucket,model_version}` (`empty`, `1_to_1k`, `1k_to_20k`, `20k_to_100k`, `precomputed_gt_100k`)
  - `geolife_async_queue_depth` và `geolife_async_jobs_total{status}`

### 2.2 Đầu ra và tiêu chí xong Tuần 5B

- [x] Tích hợp structured JSON logs (tương thích Cloud Logging) + `GET /metrics` vào `api.py` và `async_jobs.py`, kèm unit test xác nhận **0 tọa độ GPS** và **0 `user_id`** xuất hiện trong log và `/metrics`.
- [x] Cấu hình **4 Log-based Metrics + Cloud Monitoring Dashboard (`GeoLife CP3 · GKE Serving & Observability`) + 2 Alerting Policies** trên GCP Console bằng `scripts/setup_gcp_observability.sh`.
- [x] Xác minh trên GKE: log thực tế trên cả Sync (28 dòng) và Async (12 dòng) đều đạt `privacy_clean=true`, `/metrics` trả 53/60 dòng hợp lệ; lưu tổng hợp tại `reports/cp3/monitoring.md`.

---

## 3. Tuần 6 · Data Drift, Alerts, Runbook và Tổng kết End-to-End

**Câu hỏi cốt lõi:** dữ liệu GPS thay đổi theo kiểu nào thì thực sự ảnh hưởng pipeline? Drift có chứng minh model sai không? Khi alert nổ thì người trực làm gì trước (điều tra dữ liệu hay rollback)? Dữ liệu lịch sử tĩnh (GeoLife 2007–2012) khác gì luồng production thực tế?

### 3.1 Cửa sổ Reference vs Current và 3 tầng chỉ số

Sử dụng kết quả đã tính đủ **182 user / 24.876.978 điểm gốc / 24.177.772 điểm sạch** của GeoLife
làm **Reference baseline** (không lấy mẫu 1–3 user). Ngoài ra khảo sát thêm phép tách theo thời gian
nội bộ GeoLife (nửa đầu vs nửa sau trên nhóm user có chuỗi ngày đủ dài) để thấy biến động tự nhiên.

Phân biệt rạch ròi **3 tầng chỉ số** (không đánh đồng drift đầu vào với accuracy):

| Tầng theo dõi | Chỉ số cụ thể | Phép đo drift / so sánh | Ý nghĩa vận hành |
| --- | --- | --- | --- |
| **1. Input / Data quality** | Sampling interval `dt` (p50/p95), tỷ lệ gap > 5 phút, số điểm/user, phút quan sát đêm (`22–06h`) & giờ làm (`09–18h` T2–T6), tỷ lệ invalid/conflict | PSI, KS statistic, chênh lệch median/p95 | Phát hiện lỗi SDK thu GPS, bật tiết kiệm pin, đứt luồng dữ liệu |
| **2. Intermediate features** | Số stay/user, thời lượng stay trung vị, tỷ lệ nhiễu DBSCAN (`noise_stays / total_stays`), độ phân tán cụm | Chênh lệch tỷ lệ + phân phối theo user | Phát hiện tín hiệu GPS nhiễu khiến stay bị vỡ hoặc cụm bị phân mảnh |
| **3. Output behavior** | Tỷ lệ `unknown` của Home & Office, cơ cấu lý do `unknown` (`insufficient_evidence`, `low_evidence_score`, `ambiguous_candidates`), phân bố evidence score | Chênh lệch điểm phần trăm (pp) + cỡ mẫu | Phát hiện suy giảm độ phủ gợi ý (cần nhấn mạnh: **không đo độ đúng thực tế vì thiếu nhãn**) |

### 3.2 Các kịch bản drift mô phỏng (ghi rõ là simulation)

Chạy pipeline 0.2.0 thật (`dbscan-v1` và `heuristic-v1`, `baseline-v1`) trên toàn bộ nhóm user đủ điều kiện của GeoLife theo 4 kịch bản có kiểm soát:

| Kịch bản | Mô tả biến đổi có kiểm soát | Giả thuyết kiểm chứng |
| --- | --- | --- |
| **D0 · Control (No-drift)** | Lấy mẫu lại theo user / giữ nguyên dữ liệu gốc | Kiểm tra **false alarm rate** của các ngưỡng alert |
| **D1 · Sampling thưa (Battery Saver)** | Giảm tần suất ghi GPS (ví dụ giữ điểm cách nhau ≥ 60 s / ≥ 180 s) | Gap > 5 phút tăng, số stay giảm, `insufficient_evidence` tăng |
| **D2 · Mất coverage theo khung giờ** | Cắt 50%–80% điểm khung đêm (`22–06h`) hoặc khung giờ làm (`09–18h`) | Home/Office `unknown` tăng mạnh trong khi tổng điểm ban ngày vẫn cao |
| **D3 · Nhiễu tọa độ tăng (Urban Canyon)** | Cộng nhiễu Gaussian/drift 25–35 m RMS vào tọa độ | Stay bị tách nhỏ, DBSCAN noise tăng, `ambiguous_candidates` tăng |

### 3.3 Alert rules và Runbook vận hành (`docs/cp3-runbook.md`)

Mỗi alert phải định nghĩa đủ **5 thành phần**: điều kiện kích hoạt (ngưỡng Warning / Critical + cửa sổ thời gian + cỡ mẫu tối thiểu), mức độ ưu tiên, bước chẩn đoán đầu tiên, hành động khắc phục (**điều tra dữ liệu** vs **scale/tối ưu** vs **rollback**), và tiêu chí đóng sự cố.

- **Alert Serving:** `p95 > 5 s` (sau warm-up, mẫu ≥ 50 req), timeout > 0 trên deadline 10 s, lỗi 5xx/503 > 1%, hoặc hàng đợi Async tồn đọng (`queue_wait p95 > 5 s` / `queue_full > 0`).
- **Alert Data/Output Drift:** tỷ lệ gap > 5 phút hoặc thiếu coverage đêm/giờ làm vượt ngưỡng, tỷ lệ nhiễu DBSCAN tăng bất thường, hoặc `unknown` rate tăng > 10 điểm phần trăm so với cửa sổ tham chiếu (với cỡ mẫu đủ lớn).
- **Quy tắc quyết định Rollback vs Điều tra dữ liệu:**
  - Chỉ **rollback** (`knative_rollout.py rollback`, đã kiểm chứng mất **1,91 s** đổi Route trên GKE) khi lỗi/độ trễ/suy giảm xảy ra **chỉ trên phiên bản mới (Green)** trong khi input không drift.
  - **Không rollback mù quáng** nếu cả Blue và Green đều tăng `unknown` do input drift (D1/D2/D3) → chuyển nhánh điều tra nguồn dữ liệu / SDK / pipeline nạp Cloud SQL.

### 3.4 Đầu ra và tiêu chí xong Tuần 6 & Tổng kết CP3

- [x] Tạo script phân tích drift tái lập được (`scripts/run_cp3_drift_experiment.py`, chạy đủ **182/182 user · 24.177.772 điểm sạch**, lưu `artifacts/cp3/drift/drift_results.json`), vẽ 3 biểu đồ trước–sau (`04`, `05`, `06`) và kiểm tra false alarm D0 (500 bootstrap trials); viết báo cáo `reports/cp3/drift_analysis.md`.
- [x] Chuẩn bị nhánh Live Drift Alert trên GKE (`scripts/setup_gcp_drift_alert.sh` + `scripts/trigger_gke_drift_demo.py`, 0 byte ghi Cloud SQL) và 4 unit tests trong `tests/test_cp3_drift.py`.
- [x] Viết `docs/cp3-runbook.md` với bảng ngưỡng alert dựa trên D0 (`N ≥ 100`), sơ đồ quyết định Rollback (1,91 s) vs Điều tra dữ liệu, ước tính chi phí và lệnh dọn tài nguyên GCP.
- [x] Tổng kết end-to-end trong `reports/week6/summary.md` (CP1 → CP2 → CP3, failure cases, giới hạn, chi phí và checklist dọn tài nguyên).
- [x] Cập nhật `CHECKPOINT.md` và `PLAN.md`.

---

## 4. Thứ tự thực hiện đề xuất (từng bước, dừng đọc kết quả)

1. **Bước 1 (Tuần 5A — Code & Test):** Viết timing headers + structured logs (không lộ GPS) + `GET /metrics` + Async Job service (`POST /v2/jobs/infer`, `GET /v2/jobs/{id}`), kèm unit tests local.
2. **Bước 2 (Tuần 5A+5B — Deploy & Benchmark trên GKE):** Build & deploy bản CP3 lên cụm GKE `geolife-cp2` (giữ nguyên digest CP2 để đối chiếu), chạy ma trận benchmark Sync vs Async (`117`, `101`, `125`, `153` × concurrency `1/4/8`), chụp `/metrics` và logs. **Dừng cùng đọc biểu đồ & giải thích trade-offs.**
3. **Bước 3 (Tuần 6 — Drift & False Alarms):** Chạy thí nghiệm drift D0–D3, vẽ chart trước–sau và chốt ngưỡng cảnh báo. **Dừng cùng đọc kết quả drift.**
4. **Bước 4 (Tuần 6 — Runbook & Tổng kết `reports/week6/`):** Hoàn thiện `docs/cp3-runbook.md`, báo cáo tổng kết cuối kỳ (kèm failure cases, limitations, chi phí GCP) và chuẩn bị lệnh dọn cụm GKE sau khi demo xong.
