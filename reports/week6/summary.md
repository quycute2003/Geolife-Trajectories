# Báo cáo Tổng kết Cuối kỳ (Tuần 6 · End-to-End CP1 → CP2 → CP3)

Cập nhật **2026-12-01**. Tổng hợp toàn bộ hệ thống **GeoLife Home / Office / POI Inference** từ
nghiên cứu thuật toán offline (CP1), đóng gói & phát hành canary trên GKE + MLflow + UI đặt xe (CP2),
tới kiến trúc phục vụ Sync vs Async, Google Cloud Observability, Data Drift và Runbook vận hành (CP3).

---

## 1. Bức tranh kiến trúc End-to-End

```mermaid
flowchart LR
    subgraph Data["Dữ liệu & Offline (CP1)"]
        PLT["GeoLife 1.3 · 182 user · 24,88M điểm"] --> Core["Pipeline 0.2.0 · vote20 -> Stays -> Clustering -> Temporal Evidence"]
        Core --> SQLite["SQLite full (3,27 GiB) · geolife-1.3-full-v1"]
    end
    subgraph Cloud["GKE Standard · asia-southeast1-b (CP2 + CP3)"]
        UI["UI Đặt xe (Cloud Shell Preview / Local)"] --> Kourier["Kourier (Envoy · ClusterIP)"]
        SyncClient["Sync Client · POST /v2/locations/infer"] --> Kourier
        AsyncClient["Async Client · POST /v2/jobs/infer"] --> AsyncGW["geolife-async (Queue + W=2 workers)"]
        AsyncGW --> Kourier
        Kourier --> Knative["Knative Route · Blue (heuristic-v1) / Green (dbscan-v1) / CP3"]
        Knative --> CloudSQL["Cloud SQL PostgreSQL 18 (Private IP · 20 GB SSD)"]
        Knative -.-> Obs["Google Cloud Observability (Cloud Logging + Dashboards + 3 Alerts)"]
        AsyncGW -.-> Obs
    end
    SQLite -->|import_postgres.py| CloudSQL
    Core -.->|v3 / v4 READY| MLflow["MLflow Model Registry (geolife-home-office)"]
    Obs -.-> Runbook["Runbook CP3 · Rollback (1,91s) vs Điều tra dữ liệu"]
```

---

## 2. Kết quả đã kiểm chứng qua 3 Checkpoint

| Giai đoạn | Hạng mục chính | Kết quả thực nghiệm đã kiểm chứng | Bằng chứng |
| --- | --- | --- | --- |
| **CP1 · Offline & Benchmark** | Làm sạch, stay detector, clustering, suy luận vai trò trên **182 user / 18.670 trajectories** | 24.876.978 raw → 24.177.772 cleaned points; 10.339 stays; `heuristic-v1`: 28 Home / 8 Office; `dbscan-v1`: **37 Home / 18 Office** (31,88% noise). Parity CLI vs NB02–05: `difference_count = 0`. B1–B5 chạy đủ phạm vi (28.755 ca tổng hợp, 17.472 dòng quyết định B5). | [reports/cp1/benchmark.md](../cp1/benchmark.md) · [summary.md](../cp1/summary.md) |
| **CP2 · Cloud Deploy, Canary, MLflow & UI** | GKE `geolife-cp2` + Knative/Kourier + Cloud SQL PostgreSQL 18 (`geolife-1.3-full-v1`) | **API parity:** khớp toàn bộ JSON CLI (SHA-256 tuyệt đối) cho `101` (13.738 điểm) và `153` (2,16M điểm precomputed) trên cả Blue & Green, qua 404/422. **Canary 90/10:** 100/100 thành công (**92 Blue / 8 Green**). **p95 sau warm-up (`101`, 100 req/model, deadline 10 s):** Blue `2.242,8 ms`, Green `2.126,2 ms` (94,8%, 0 lỗi, 0 timeout). **Promote 0/100:** `1,813 s`; **Rollback 100/0:** `1,910 s` đổi Route (`16,265 s` kèm kiểm tra live). **MLflow v3/v4:** `READY`, `cli_parity=passed`, đồng bộ `geolife-1.3-full-v1`. **UI đặt xe:** chạy thật qua Cloud Shell Web Preview nối GKE Kourier (`Người dùng 009` → thẻ `Nhà`, `MLflow v3 · Khớp metadata suy luận`). | [reports/cp2/release.md](../cp2/release.md) · [gke-cp2-verify-2026-11-25.json](../../artifacts/cp2/gke-cp2-verify-2026-11-25.json) |
| **CP3 · Tuần 5 · Sync, Async và giám sát** | 24 nhóm đo trên GKE. Async giữ hàng chờ trong RAM và lưu kết quả vào Firestore. | **Đo lại ngày 01/12.** Async hoàn tất **216/216**, Sync **215/216**. Ở mẫu dài `125` với 8 yêu cầu đồng thời, p95 tại máy gửi là **28,87 giây Sync** trên 11 lượt thành công và **38,85 giây Async** trên 12 lượt. Sync có 1 lượt quá hạn 30 giây. Mẫu log và bản chụp `/metrics` của lượt đo không chứa trường tọa độ GPS hay `user_id`. **Cảnh báo độ trễ** kích hoạt lúc 14:44–14:45 ngày 26/11 với p95 **6.458,9 ms** và **9.688,4 ms**. | [Báo cáo đo hiệu năng](../cp3/serving_benchmark.md) · [Báo cáo giám sát](../cp3/monitoring.md) |
| **CP3 · Tuần 6 · Drift, False Alarms & Runbook** | Thí nghiệm D0–D3 đủ 182 user + Early/Late split + Live GKE Drift Alert + Runbook | **D1 (sparse 180 s):** `PSI(dt)=8,22`, gap tăng 14× (`1,03% → 14,56%`), stays `-28,2%`. **D2 (mất 70% đêm):** tổng điểm giảm nhẹ 10,9% nhưng `night_days -67,1%` làm **Home tụt `37 → 16` (`unknown` +11,5 pp)** trong khi Office giữ `18`. **D3 (nhiễu 35 m RMS):** mọi chỉ số thời gian `PSI=0`, nhưng **stays sập `-52,3%`**, Home `37 → 26`, Office `18 → 14`. **D0 (500 bootstrap):** chứng minh cần **`N ≥ 100`** để false alarm `Home unknown` giảm từ `10,2% → 2,4%`. **Early vs Late (`N=106`):** Office giảm `13 → 7`, DBSCAN noise tăng `30,5% → 35,6%`. **Live GKE Drift Demo (29/11, `/v1`, 0 byte Cloud SQL):** `baseline` 10/10 `predicted` → `d2_night_drop` 7/7 Home `unknown` (Office 7/7) → `d1_sparse` 8/8 `zero_stays` & `unknown` (đẩy 15 ca > ngưỡng 10/5 phút của Alert Policy 3 trên Cloud Monitoring). | [reports/cp3/drift_analysis.md](../cp3/drift_analysis.md) · [docs/cp3-runbook.md](../../docs/cp3-runbook.md) |

---

## 3. Các tình huống lỗi đã gặp & Giới hạn trung thực

### 3.1 Failure cases & kinh nghiệm thực tế
- **Cold start vượt 10 giây khi `min-scale: 0` trên GKE:** Request đầu sau thời gian rảnh (warmup Green `10,85 s`, `/health` Blue `10,68 s` và `8,81 s` sau rollback) có thể vượt mốc 10 s; cần warm-up hoặc `min-scale: 1` nếu SLA production yêu cầu nghiêm ngặt cả request lạnh.
- **Tải lịch sử dài (`125`).** Ở mốc 26/11, tăng từ 4 lên 8 yêu cầu đồng thời làm p95 tại máy gửi tăng từ 18,18 lên 28,84 giây với Sync và từ 14,38 lên 39,21 giây với Async.
- **Ổ đĩa Cloud SQL 20 GB cố định:** 1 snapshot PostgreSQL 18 đầy đủ chiếm `6,46 – 8,17 GiB` (gồm index + WAL), nên không nhân bản nhiều snapshot mô phỏng vào cùng DB live; thử nghiệm drift live dùng nhánh `POST /v1/locations/infer` không ghi DB.
- **Chênh lệch metadata MLflow local vs GKE:** Ban đầu MLflow v1/v2 gắn `geolife-1.3-demo-v1` khiến UI đặt xe báo lệch với GKE `geolife-1.3-full-v1`; đã giải quyết bằng đăng ký v3/v4 tách rõ `data_snapshot_id` phục vụ và `verification_snapshot_id` kiểm chứng (không nhồi 3,51 GB vào artifact store).
- **Lưới dự phòng bản đồ UI:** Khi `tile.openstreetmap.org` vượt timeout 8 giây ở kết nối đầu trên Cloud Shell Web Preview, UI giữ nguyên hoạt động trên lưới tọa độ dự phòng kèm ghim GPS rồi tải lại bản đồ khi đổi kích thước khung hình.

### 3.2 Những điều dự án KHÔNG tuyên bố / Giới hạn còn lại
1. **Không có nhãn Home/Office độc lập trên GeoLife:** Mọi số đếm `predicted` / `unknown` và khoảng cách đồng thuận ≤ 200 m phản ánh độ phủ & ổn định, **không đo accuracy thực tế**. Muốn kết luận thuật toán nào gợi ý đúng/hữu ích hơn cần thử nghiệm hành vi A/B 50/50 theo [docs/ride-booking-ui-plan.md](../../docs/ride-booking-ui-plan.md) hoặc nhãn độc lập.
2. **Giả định múi giờ `Asia/Shanghai`:** Baseline dùng cố định UTC+8; phân tích B5 cho thấy 17 user có GPS ngoài vùng này.
3. **Dữ liệu lịch sử tĩnh (2007–2012) vs luồng production:** GeoLife thiếu yếu tố quyền riêng tư OS hiện đại (iOS/Android chặn GPS nền), làm việc hybrid/remote, và chuyển nhà dài hạn. Kịch bản D1–D3 là mô phỏng có kiểm soát để kiểm chứng hệ thống phát hiện drift.
4. **Hạ tầng demo nội bộ:** API trên GKE giữ `ClusterIP` nội bộ (truy cập qua `kubectl port-forward` / Cloud Shell Web Preview), chưa mở HTTPS công cộng, xác thực Bearer/OAuth hay rate limiting ở tầng biên.

---

## 4. Chi phí vận hành & Checklist bàn giao / dọn tài nguyên

- **Ước tính chi phí chạy cụm hiện tại (`asia-southeast1`):** ~**$0,27 – $0,30 / giờ** (~$6,5 – $7 / ngày) gồm 2 node GKE `e2-standard-2`, Cloud SQL PostgreSQL 18 (1 vCPU, 20 GB SSD) và Cloud NAT. Cloud Logging, Cloud Monitoring và Artifact Registry (~100 MB) nằm trong hạn mức miễn phí cho phạm vi demo.
- **Dọn tài nguyên sau buổi trình bày cuối kỳ:** chạy đúng danh sách lệnh xóa `geolife-cp2`, `geolife-cp2-pg`, `geolife-cp2-nat` và VPC trong [docs/cp3-runbook.md](../../docs/cp3-runbook.md#5-ước-tính-chi-phí-gcp--lệnh-dọn-tài-nguyên-sau-khi-demo-xong) để ngừng phát sinh phí ngay lập tức.
