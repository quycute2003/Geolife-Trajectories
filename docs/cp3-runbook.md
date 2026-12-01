# CP3 · Runbook Vận hành, Cảnh báo & Xử lý Sự cố (GeoLife GKE)

Cập nhật **2026-11-28**. Tài liệu hướng dẫn trực vận hành (on-call) cho dịch vụ gợi ý Home/Office/POI
chạy trên cụm GKE `geolife-cp2` (`asia-southeast1-b`, namespace `geolife-knative`, Cloud SQL
`geolife-cp2-pg`, Google Cloud Observability).

---

## 1. Bảng ngưỡng cảnh báo (Alert Rules)

Nguyên tắc chung: mọi cảnh báo về tỷ lệ (`error_rate`, `unknown_rate`, `drift`) chỉ hành động khi
đạt **cỡ mẫu tối thiểu** (tránh báo động giả khi traffic thấp — xem kết quả kiểm chứng D0 Control trong
[reports/cp3/drift_analysis.md](../reports/cp3/drift_analysis.md)).

| Nhóm | Cảnh báo / Metric (Cloud Monitoring) | Warning | Critical | Cửa sổ & Cỡ mẫu tối thiểu | Người nhận |
| --- | --- | --- | --- | --- | --- |
| **Latency (Sync)** | `geolife_cp3_duration_ms` (p95) | `> 5.000 ms` | `> 10.000 ms` hoặc timeout > 0 | 5 phút, ≥ 50 req (sau warm-up) | MLE / On-call |
| **Errors (5xx)** | `geolife_cp3_error_count` | `≥ 1` lỗi 5xx | Tỷ lệ 5xx `> 1%` hoặc 503 kéo dài > 2 phút | 5 phút | MLE / Infra |
| **Async Queue** | `geolife_cp3_queue_wait_ms` (p95) & `queue_full` (503) | `queue_wait p95 > 5.000 ms` | `queue_wait p95 > 15.000 ms` hoặc `503 queue_full > 0` | 5 phút | MLE / Backend |
| **Input Drift** | `geolife_cp3_zero_stays_count` · PSI(`dt`) · Gap > 5 phút · Night days | `PSI(dt) > 0,25` hoặc `ΔGap > +5 pp` hoặc `Night days -25%` | `zero_stays` tăng đột biến hoặc `Night days -50%` | Cửa sổ batch ≥ 100 user | MLE / Data Eng |
| **Output Drift** | `geolife_cp3_home_unknown_count` · tỷ lệ `unknown` Home/Office | `ΔHome unknown > +8 pp` (hoặc `> 10` ca trong demo 5 phút) | `ΔHome unknown > +15 pp` kéo dài 2 cửa sổ | ≥ 100 user/request | MLE / Product |

---

## 2. Quy tắc quyết định: Rollback hay Điều tra Dữ liệu?

**Quy tắc vàng:** *Không bao giờ rollback mù quáng khi nguyên nhân là Input/Data Drift.*

```mermaid
flowchart TD
    Alert["Alert kích hoạt trên Cloud Monitoring"] --> CheckErr{"Lỗi 5xx / Latency p95 / Timeout?"}
    CheckErr -->|"Có"| ScopeVer{"Chỉ xảy ra ở Revision mới (Green/CP3)?"}
    ScopeVer -->|"Đúng"| Rollback["ROLLBACK ngay về Blue (1,91 s đổi Route)"]
    ScopeVer -->|"Cả Blue & Green đều bị"| Infra["Kiểm tra Cloud SQL CPU/kết nối, GKE pod OOM/scale, hoặc burst tải"]
    CheckErr -->|"Không (Output Drift / Unknown spike)"| CompareBG{"So sánh Blue vs Green trên cùng traffic"}
    CompareBG -->|"Chỉ bản mới tụt mạnh"| Rollback
    CompareBG -->|"Cả hai bản đều tăng unknown"| DataInv["ĐIỀU TRA DỮ LIỆU: kiểm tra dt/gaps, coverage đêm 22-06h, nhiễu GPS, pipeline nạp DB"]
```

---

## 3. Quy trình xử lý nhanh theo từng loại sự cố

### 3.1 Sự cố Latency p95 > 5 s hoặc Timeout (`GeoLife CP3 · High Inference Latency`)

1. **Chẩn đoán trên Cloud Logging (Logs Explorer):**
   ```text
   resource.type="k8s_container"
   resource.labels.namespace_name="geolife-knative"
   jsonPayload.duration_ms>5000
   ```
   Đọc 3 trường trong `jsonPayload` để khoanh vùng điểm nghẽn:
   - `db_ms` tăng mạnh (> 1.000 ms): nghẽn **Cloud SQL** (`1 vCPU`), kiểm tra Cloud SQL CPU & số kết nối đang mở.
   - `pipeline_ms` tăng mạnh (như kịch bản burst `long C=8` trên GKE tăng từ 2,77 s lên 13,59 s): tranh chấp **CPU node GKE** hoặc nhiều request lịch sử dài sát 100k điểm chạy Sync cùng lúc.
   - `queue_wait_ms` tăng mạnh (nhánh Async): hàng đợi vượt năng lực `ASYNC_WORKERS` (mặc định `W = 2`).
   - `duration_ms` server nhỏ nhưng client chậm: **Knative cold start** (`min-scale: 0`) hoặc Activator xếp hàng.
2. **Hành động khắc phục:**
   - Nếu mới promote/canary và chỉ Revision mới chậm: **Rollback ngay** (mục 4).
   - Nếu tải lịch sử dài tăng đột biến (`20k_to_100k`), kiểm tra CPU, Cloud SQL và thời gian chờ hàng trước khi điều chỉnh tài nguyên.
   - Nếu yêu cầu SLA chặt < 10 s cả cho request đầu sau thời gian rảnh: nâng `autoscaling.knative.dev/min-scale: "1"` (chấp nhận tăng chi phí giữ 1 pod thường trực).

### 3.2 Sự cố Lỗi 5xx / 503 (`GeoLife CP3 · Server 5xx Errors Detected`)

1. **Chẩn đoán:** lọc `severity="ERROR"` trên Cloud Logging và kiểm tra `jsonPayload.error_code`:
   - `history_unavailable` (503): Cloud SQL không truy cập được, sai Secret `geolife-postgres`, hoặc hết kết nối DB.
   - `queue_full` (503 ở `geolife-async`): hàng đợi đạt trần `ASYNC_MAX_QUEUE_SIZE=64` → backpressure đang bảo vệ cụm.
   - `job_store_unavailable` (503 ở `geolife-async`): cổng Async không đọc hoặc ghi được Firestore. Việc có thể
     ở `queued` hoặc `running` quá thời gian chờ nếu lỗi đã xảy ra sau khi trả `job_id`.
   - `internal_error` (500): lỗi code trong bản triển khai mới.
2. **Hành động:** kiểm tra pod & sự kiện K8s (`kubectl -n geolife-knative get pods,events`), trạng thái Cloud SQL (`gcloud sql instances describe geolife-cp2-pg`); nếu lỗi `500` xuất hiện sau phát hành mới → **Rollback ngay**.
3. **Với lỗi Firestore.** Trong Cloud Shell, kiểm tra `/health` báo `job_store=firestore`, xem
   `gcloud firestore databases describe --database='(default)'` để xác nhận chế độ Native và vùng,
   rồi đối chiếu quyền `roles/datastore.user` của tài khoản Kubernetes `geolife-async`.
   Tìm sự kiện `async_job_store_error` trong Cloud Logging. Trường `phase` cho biết lỗi xảy ra khi
   ghi `running` hay khi ghi trạng thái cuối. Nếu việc vẫn kẹt sau khi Firestore hoạt động lại,
   kiểm tra thời điểm pod khởi động lại. Hàng chờ trong RAM mất khi pod dừng.

### 3.3 Sự cố Drift đầu vào hoặc `unknown` tăng mạnh (`GeoLife CP3 · Output Drift`)

1. **Chẩn đoán 3 tầng (tuyệt đối không kết luận model sai ngay lập tức):**
   - Xem phân bố `jsonPayload.home_unknown_reason` và `stay_events`:
     - `stay_events = 0` tăng + `insufficient_evidence` tăng: nghi ngờ **D1 (sampling thưa / battery saver)** làm gap > 5 phút cắt đứt stays.
     - `office_status = predicted` vẫn ổn nhưng `home_status = unknown (insufficient_evidence)` tăng vọt: nghi ngờ **D2 (mất coverage khung đêm 22–06h)** do app bị OS tắt nền ban đêm.
     - `ambiguous_candidates` hoặc DBSCAN noise tăng mạnh dù số điểm vẫn đủ: nghi ngờ **D3 (nhiễu GPS tăng / urban canyon)** hoặc người dùng đổi hành vi thật (chuyển nhà/đi công tác).
2. **Hành động:**
   - Kiểm tra xem cả Blue và Green đều bị hay chỉ 1 bản bị.
   - Nếu cả hai đều bị: **không rollback**; báo đội Mobile/Data Engineering kiểm tra bản cập nhật SDK thu GPS, cấu hình background location và job nạp Cloud SQL.
   - Thông báo đội Product: giao diện đặt xe tự động ẩn thẻ `unknown` và giữ ô tìm kiếm / chọn trên bản đồ hoạt động bình thường (không vỡ UX).

---

## 4. Lệnh Rollback khẩn cấp trên GKE (đã diễn tập 1,91 s đổi Route)

Chạy trong Cloud Shell đang trỏ cụm `geolife-cp2` để đưa **100% traffic live** về Revision Blue ổn định (`geolife-inference-blue`, `heuristic-v1`):

```bash
kubectl -n geolife-knative patch ksvc geolife-inference --type merge \
  --patch '{"spec":{"traffic":[{"tag":"blue","revisionName":"geolife-inference-blue","percent":100}]}}'

kubectl -n geolife-knative wait --for=condition=Ready route/geolife-inference --timeout=120s
kubectl -n geolife-knative get route geolife-inference -o jsonpath='{.status.traffic}' && echo
```

---

## 5. Ước tính chi phí GCP & Lệnh dọn tài nguyên sau khi demo xong

| Tài nguyên GCP (`asia-southeast1`) | Cấu hình hiện tại | Ước tính chi phí chạy liên tục* |
| --- | --- | --- |
| GKE Standard Control Plane | 1 cụm zonal (`geolife-cp2`, `asia-southeast1-b`) | Miễn phí 1 cụm zonal đầu tiên trong Google Cloud Free Tier (nếu hết free tier ~$74/tháng) |
| GKE Worker Nodes | 2 × `e2-standard-2` (2 vCPU, 8 GiB, 30 GB pd-balanced) | ~$105 – $115 / tháng (~$0,15 / giờ) |
| Cloud SQL PostgreSQL 18 | `geolife-cp2-pg` Enterprise, 1 vCPU, 3,75 GiB, 20 GB SSD | ~$50 – $60 / tháng (~$0,07 – $0,08 / giờ) |
| Cloud NAT + External IP | `geolife-cp2-nat` trên `geolife-cp2-router` | ~$33 – $36 / tháng (~$0,045 / giờ + phí xử lý dữ liệu) |
| Artifact Registry + Cloud Logging/Monitoring | ~100 MB image + < 50 MB log/tháng | ~$0 / tháng (nằm trong hạn mức miễn phí) |

*\*Ước tính tham khảo theo bảng giá vùng Singapore (`asia-southeast1`); tổng chi phí ước khoảng **~$0,27 – $0,30 / giờ** (~$6,5 – $7 / ngày nếu để chạy 24/24). Nên dọn ngay sau buổi trình bày cuối kỳ.*

### Lệnh dọn toàn bộ tài nguyên GCP (chỉ chạy khi bạn đã demo xong!)

```bash
PROJECT_ID="$(gcloud config get-value project)"
REGION="asia-southeast1"
ZONE="asia-southeast1-b"

# 1. Xóa cụm GKE và Cloud SQL (2 thành phần tốn phí lớn nhất)
gcloud container clusters delete geolife-cp2 --zone="$ZONE" --project="$PROJECT_ID" --quiet
gcloud sql instances delete geolife-cp2-pg --project="$PROJECT_ID" --quiet

# 2. Xóa Cloud NAT và Cloud Router
gcloud compute routers nats delete geolife-cp2-nat --router=geolife-cp2-router --region="$REGION" --project="$PROJECT_ID" --quiet
gcloud compute routers delete geolife-cp2-router --region="$REGION" --project="$PROJECT_ID" --quiet

# 3. (Tùy chọn) Xóa Artifact Registry, subnet, VPC và service account
gcloud artifacts repositories delete geolife --location="$REGION" --project="$PROJECT_ID" --quiet
gcloud compute networks subnets delete geolife-cp2-gke --region="$REGION" --project="$PROJECT_ID" --quiet
gcloud compute addresses delete geolife-cp2-sql-range --global --project="$PROJECT_ID" --quiet
gcloud compute networks delete geolife-cp2 --project="$PROJECT_ID" --quiet
```
