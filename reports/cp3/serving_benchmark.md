# CP3 · Tuần 5A · Benchmark Serving Sync vs Async trên GKE

Cập nhật **2026-11-26**. Thí nghiệm chạy trực tiếp trên cụm GKE `geolife-cp2` (`asia-southeast1-b`,
2 node `e2-standard-2` = 4 vCPU / 16 GiB RAM) và Cloud SQL PostgreSQL 18 (`geolife-cp2-pg`,
1 vCPU / 3,75 GiB RAM, snapshot `geolife-1.3-full-v1`, 182 user, 24.876.978 điểm GPS).

- **Image bất biến:** `asia-southeast1-docker.pkg.dev/project-03fd42dd-48b7-4be5-842/geolife/geolife-inference@sha256:9fae6d05c2cdde611305e903f2075fd6817f4a59a5a724f34f8dba8f9972218e`
- **Sync path:** `POST /v2/locations/infer` qua Kourier → Knative Revision `geolife-inference-cp3` (`dbscan-v1`, `containerConcurrency: 1`, `min-scale: 0`), deadline client **30 s** (theo dõi thêm số request vượt ngưỡng CP2 **10 s**).
- **Async path:** `POST /v2/jobs/infer` (`202 Accepted`) → hàng đợi `max_queue=64` → **`ASYNC_WORKERS = 2`** worker gọi nội bộ vào chính Knative Route `geolife-inference` → client poll `GET /v2/jobs/{job_id}` mỗi **200 ms** (timeout 90 s).
- **Dữ liệu gốc:** `artifacts/cp3/cp3_gke_benchmark.json` (**432 request đo** qua 24 ô + 8 lượt warm-up, **0 lỗi HTTP, 0 timeout, 0 `queue_full`**).

---

## 1. Kết quả Warm-up (loại khỏi bảng p50/p95)

Mỗi workload chạy 1 lượt warm-up cho cả Sync và Async trước khi bước vào ma trận đo chính:

| Workload | `user_id` | Điểm GPS | Sync warm-up E2E | Sync DB / Pipeline | Async warm-up Submit (202) | Async warm-up Job E2E |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `short` | `117` | 341 | 400,5 ms | 60,2 / 189,2 ms | 168,6 ms | 210,9 ms |
| `typical` | `101` | 13.738 | 1.412,8 ms | 82,6 / 1.158,3 ms | 153,4 ms | 1.292,5 ms |
| `long` | `125` | 96.522 | 3.697,4 ms | 563,3 / 2.977,6 ms | 159,7 ms | 2.744,7 ms |
| `precomputed` | `153` | 2.156.994 | 636,3 ms | 28,8 / 0,0 ms | 157,8 ms | 44,9 ms |

---

## 2. Bảng tổng hợp 24 ô (4 Workload × 3 Concurrency × 2 Chế độ)

### 2.1 Chế độ Sync (`POST /v2/locations/infer` · Knative `containerConcurrency=1`)

| Workload | C | Mẫu thành công | Lỗi / Timeout | Vượt 10 s | Throughput (req/s) | Client E2E p50 / p95 (ms) | DB p50 (ms) | Pipeline p50 (ms) | Overhead/Queue p50 / p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `precomputed` (`153`) | 1 | 20/20 | 0 / 0 | 1 | 0,80 | 499,7 / 1.197,8 | 29,1 | 0,0 | 469,6 / 1.166,6 |
| `precomputed` (`153`) | 4 | 20/20 | 0 / 0 | 0 | 11,61 | 289,4 / 503,9 | 27,1 | 0,0 | 263,3 / 475,1 |
| `precomputed` (`153`) | 8 | 20/20 | 0 / 0 | 0 | **17,10** | 318,2 / **463,5** | 26,8 | 0,0 | 286,3 / 435,4 |
| `short` (`117`) | 1 | 20/20 | 0 / 0 | 0 | 2,57 | 349,7 / 549,0 | 34,5 | 144,1 | 162,8 / 360,9 |
| `short` (`117`) | 4 | 20/20 | 0 / 0 | 0 | **8,90** | 383,6 / 544,4 | 34,4 | 147,3 | 198,4 / 362,9 |
| `short` (`117`) | 8 | 20/20 | 0 / 0 | 0 | 7,45 | 858,2 / 1.106,3 | 33,2 | 140,4 | 671,7 / 887,0 |
| `typical` (`101`) | 1 | 20/20 | 0 / 0 | 0 | 0,47 | 1.651,9 / 4.691,9 | 92,7 | 1.330,8 | 164,7 / 375,8 |
| `typical` (`101`) | 4 | 20/20 | 0 / 0 | **5/20** | 0,60 | 5.808,2 / 12.090,0 | 217,1 | 2.242,5 | 2.070,1 / 8.446,0 |
| `typical` (`101`) | 8 | 20/20 | 0 / 0 | **10/20** | 0,57 | 9.368,1 / **18.792,6** | 283,3 | 7.400,5 | 822,7 / 7.605,3 |
| `long` (`125`) | 1 | 12/12 | 0 / 0 | 0 | 0,25 | 3.679,8 / 6.607,9 | 474,0 | 2.771,6 | 178,4 / 388,7 |
| `long` (`125`) | 4 | 12/12 | 0 / 0 | **6/12** | 0,39 | 8.259,9 / 18.183,1 | 665,1 | 4.950,8 | 3.025,3 / 9.401,1 |
| `long` (`125`) | 8 | 12/12 | 0 / 0 | **12/12** | 0,31 | 15.683,6 / **28.844,0** | 1.505,1 | 13.589,0 | 184,8 / 12.225,6 |

*(Lưu ý: ở `precomputed` C=1 có 1 lượt max `13.399 ms` với `server_total=68 ms` → `overhead=13.331 ms`, phản ánh chi phí Knative đánh thức/đổi pod sau khi cụm vừa xong lượt `long` C=8.)*

### 2.2 Chế độ Async (`POST /v2/jobs/infer` + `GET /v2/jobs/{id}` · `W = 2` workers)

| Workload | C | Mẫu thành công | Lỗi / Timeout | Throughput (req/s) | Submit (202) p50 / p95 (ms) | Queue Wait p50 / p95 (ms) | Processing p50 / p95 (ms) | Job E2E p50 / p95 (ms) | Client Poll E2E p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `precomputed` (`153`) | 1 | 20/20 | 0 / 0 | 0,92 | 150,9 / 358,8 | 0,3 / 1,0 | 40,6 / 147,2 | 41,0 / 148,2 | 1.505,0 |
| `precomputed` (`153`) | 4 | 20/20 | 0 / 0 | 4,56 | 166,6 / 490,6 | 1,2 / 14,4 | 54,7 / 72,3 | 55,2 / 79,8 | 991,3 |
| `precomputed` (`153`) | 8 | 20/20 | 0 / 0 | 9,92 | 163,8 / 397,7 | 69,5 / 212,4 | 71,0 / 92,6 | 147,2 / 287,7 | 802,8 |
| `short` (`117`) | 1 | 20/20 | 0 / 0 | 1,78 | 150,1 / 355,1 | 0,3 / 0,4 | 192,8 / 219,4 | 193,6 / 219,7 | 702,0 |
| `short` (`117`) | 4 | 20/20 | 0 / 0 | 5,76 | 155,5 / 196,0 | 2,2 / 175,1 | 208,5 / 452,6 | 221,2 / 534,3 | 935,4 |
| `short` (`117`) | 8 | 20/20 | 0 / 0 | 3,59 | 204,4 / 348,8 | 949,0 / 1.583,0 | 400,2 / 890,1 | 1.440,3 / 1.877,3 | 2.350,9 |
| `typical` (`101`) | 1 | 20/20 | 0 / 0 | 0,50 | 148,9 / 357,5 | 0,3 / 1,0 | 1.430,0 / 1.694,2 | 1.430,3 / 1.694,5 | 2.305,8 |
| `typical` (`101`) | 4 | 20/20 | 0 / 0 | **0,65** | 159,5 / 308,7 | 2.791,5 / 3.146,3 | 3.164,9 / 3.523,6 | 5.946,5 / **6.569,0** | 6.880,4 |
| `typical` (`101`) | 8 | 20/20 | 0 / 0 | 0,35 | 207,5 / **235,8** | 11.369,2 / 30.270,5 | 3.832,0 / 14.118,0 | 15.409,3 / 34.350,7 | 34.665,5 |
| `long` (`125`) | 1 | 12/12 | 0 / 0 | 0,30 | 149,3 / 210,9 | 0,2 / 0,6 | 2.974,6 / 3.476,5 | 2.975,2 / 3.476,8 | 4.021,7 |
| `long` (`125`) | 4 | 12/12 | 0 / 0 | 0,33 | 156,4 / 209,1 | 5.535,5 / 7.217,7 | 5.864,3 / 7.223,4 | 11.305,0 / **14.003,0** | 14.379,4 |
| `long` (`125`) | 8 | 12/12 | 0 / 0 | 0,24 | 207,1 / **300,7** | 19.026,6 / 33.045,0 | 6.052,8 / 19.019,7 | 25.498,8 / 38.759,3 | 39.211,8 |

---

## 3. Biểu đồ phân tích

![Latency p95 Sync vs Async](charts/01_latency_p95_sync_vs_async.png)

![Throughput theo Concurrency](charts/02_throughput_concurrency.png)

![Phân rã thời gian xử lý Sync vs Async](charts/03_stage_breakdown_sync_vs_async.png)

*(Ghi chú biểu đồ 3: tổng các median riêng lẻ `p50(DB) + p50(Pipeline) + p50(Overhead)` chỉ xấp xỉ để minh họa tỷ trọng từng giai đoạn, không đồng nhất về mặt toán học với `p50(Client E2E)` ở bảng 2.1.)*

---

## 4. Giải thích bản chất và Trade-offs (Trả lời câu hỏi Tuần 5)

1. **Sync trả gì vs Async trả gì trước?**
   - **Sync** giữ kết nối HTTP cho tới khi suy luận xong và trả trực tiếp kết quả Home/Office/POI. Ở `long` (`125`) với `C = 8`, **12/12 request đều vượt mốc 10 giây** (`p95 = 28,84 s`, sát ngưỡng timeout 30 s).
   - **Async** nhận request, validate input ngay và trả **`202 Accepted` + `job_id`** với `submit p95` chỉ **196–491 ms** trên mọi workload và mọi mức concurrency (kể cả `long` C=8 chỉ **300,7 ms**, nhanh hơn ~96× so với chờ Sync). Sau đó client poll `GET /v2/jobs/{id}` để lấy kết quả.

2. **`queue_wait` khác `processing` thế nào — và vì sao không kết luận Async luôn nhanh hơn?**
   - Ở `C = 1`, `queue_wait p50` gần như bằng 0 (`0,2–0,3 ms`), nên `job_e2e` xấp xỉ `processing`.
   - Khi tăng burst lên `C = 8` với chỉ `W = 2` worker:
     - Trên `long` (`125`), **Sync** kéo Knative scale nhiều pod đồng thời trên cụm 4 vCPU + Cloud SQL 1 vCPU → tranh chấp CPU khiến **`pipeline p50` phình gần 5 lần** (từ `2,77 s` lên `13,59 s`) và `db_read p50` tăng 3,2 lần (`474 ms` → `1.505 ms`).
     - Trên **Async (`W = 2`)**, vì chỉ có 2 worker chạy đồng thời nên `processing p50` được giữ ổn định hơn (**`6,05 s`** so với `15,14 s` server_total của Sync!), nhưng 6 job còn lại phải nằm chờ trong hàng đợi → **`queue_wait p50` nhảy lên `19,03 s`** (p95 `33,05 s`), kéo tổng `job_e2e p95` lên **`38,76 s`** (chậm hơn Sync `28,84 s` về tổng thời gian hoàn thành job!).
   - Ở `C = 4` (tải vừa): Async lại **tốt hơn cả Sync về p95 hoàn thành job** trên cả `typical` (`6,57 s` vs `12,09 s`) lẫn `long` (`14,00 s` vs `18,18 s`) vì kiểm soát tranh chấp CPU tốt hơn Knative burst 4 pod lạnh/nóng cùng lúc!

3. **`p50`, `p95` và `throughput` trả lời những câu hỏi khác nhau nào?**
   - **`p50`** cho biết trải nghiệm điển hình; **`p95`** vạch rõ đuôi chậm do cold-start/Knative scaling (`overhead_or_queue p95 = 8,4–12,2 s` ở Sync C=4/8) hoặc hàng đợi dài (`queue_wait p95 = 30,3–33,0 s` ở Async C=8).
   - **`throughput` (req/s)** đo năng lực thông qua của toàn hệ thống:
     - Với tác vụ nhẹ/precomputed (`153`, DB ~27 ms, pipeline 0 ms): **Sync đạt 17,10 req/s** ở C=8 (gấp **1,7×** Async 9,92 req/s), vì Async bị trần bởi 2 worker và chi phí poll 200 ms.
     - Với tác vụ nặng CPU (`101`, `125`): cả Sync lẫn Async đều **bão hòa throughput ở C=4** (`0,60–0,65 req/s` cho `101`; `0,33–0,39 req/s` cho `125`) và **giảm nhẹ ở C=8** do tranh chấp CPU trên cụm 2 node `e2-standard-2`.

4. **Khuyến nghị kiến trúc sản phẩm cho GeoLife:**
   - **Màn hình đặt xe tương tác (cần kết quả tức thì):** dùng **Sync** kết hợp **precompute sẵn** (như nhánh `153` chỉ mất ~28 ms server, đạt >17 req/s) hoặc giới hạn lịch sử ngắn/vừa (`117`, `101`).
   - **Tái suy luận nền / lịch sử dài (`125`, gần 100k điểm) / xử lý theo lô (burst):** dùng **Async Queue + Worker pool** để client nhận `202` trong ~200 ms, tránh timeout HTTP và không làm nghẽn CPU của cụm phục vụ live; điều chỉnh `ASYNC_WORKERS` theo số vCPU thực tế (`W = 3–4` trên cụm 4 vCPU để giảm `queue_wait`).

5. **Giới hạn của phép đo:**
   - Traffic chạy từ Cloud Shell qua `kubectl port-forward` nên `client_e2e_ms` và `submit_ms` gồm thêm ~145–165 ms độ trễ vòng lặp port-forward Cloud Shell ↔ GKE Singapore (`server_total_ms`, `db_ms`, `pipeline_ms`, `queue_wait_ms`, `processing_ms` đo bên trong cụm nên không bị ảnh hưởng bởi độ trễ này).
   - Chưa đo kịch bản hỗn hợp nhiều user ngẫu nhiên cùng lúc hoặc tự động scale số worker Async.

---

## 6. Bổ sung 01/12 · Chuyển hàng chờ Async sang Pub/Sub + Cloud SQL

### 6.1 Vì sao đổi

Bản đo ở mục 2 dùng hàng chờ nằm trong RAM của **1 pod** `geolife-async` (`queue.Queue(maxsize=64)` + 2 luồng worker).
Pod đó khởi động lại thì mất mọi việc đang chờ, và không chạy được nhiều pod cổng Async vì mỗi pod giữ hàng chờ riêng.

Bản mới (`ASYNC_BACKEND=pubsub`, code trong [`src/geolife_inference/durable_jobs.py`](../../src/geolife_inference/durable_jobs.py)):

- **Cổng Async** (`Deployment geolife-async`, **2 pod**): ghi việc vào bảng `geolife_async.jobs` trên Cloud SQL,
  rồi gửi **chỉ `job_id`** lên topic Pub/Sub `geolife-async-jobs`. Vẫn giữ trần 64 việc chờ (đếm trong DB) và trả `503 queue_full`.
- **Worker** (`Deployment geolife-async-worker`, 1 pod, `ASYNC_WORKERS=2` để so được với bản cũ): kéo tin từ subscription
  `geolife-async-jobs-worker` (ack deadline 120 s), gọi `POST /v2/locations/infer`, ghi kết quả vào Cloud SQL rồi mới **ack**.
- Pod chết giữa chừng → tin chưa ack được Pub/Sub giao lại; tin trùng của việc đã xong được ack bỏ qua; lỗi tạm `502/503/504`
  thử lại tối đa 3 lần. Pod truy cập Pub/Sub bằng **Workload Identity** (KSA `geolife-knative/geolife-async`), không dùng khóa.
- Triển khai bằng [`scripts/setup_gcp_pubsub_async.sh`](../../scripts/setup_gcp_pubsub_async.sh); image build bằng Cloud Build
  (Docker trong Cloud Shell không đẩy được lên Artifact Registry), digest
  `asia-southeast1-docker.pkg.dev/project-03fd42dd-48b7-4be5-842/geolife/geolife-inference:cp3-pubsub-20261201085245`.
- Kiểm thử: `tests/test_durable_jobs.py` giả lập worker chết, giao trùng, lỗi tạm, hàng đầy, Pub/Sub/DB sập (toàn bộ test suite 156 passed).

### 6.2 Kết quả đo lại (cùng script, cùng 24 ô, 01/12/2026)

Dữ liệu: `artifacts/cp3/cp3_gke_benchmark_pubsub.json`. Async **216/216 thành công, 0 lỗi, 0 `queue_full`**;
log của gateway, worker và Knative đều `privacy_clean = true`. Mỗi ô ghi **RAM (26/11) → Pub/Sub (01/12)**, đơn vị ms:

| Workload | C | OK | `submit` p95 | `queue_wait` p50 | `processing` p50 | `job_e2e` p95 | req/s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| short `117` | 1 | 20/20 | 355,1 → **513,5** | 0,3 → **176,1** | 192,8 → 199,8 | 219,7 → **590,0** | 1,78 → 1,18 |
| short `117` | 4 | 20/20 | 196,0 → **1.183,4** | 2,2 → **3.358,4** | 208,5 → 270,4 | 534,3 → **4.331,1** | 5,75 → 0,96 |
| short `117` | 8 | 20/20 | 348,8 → **2.729,7** | 949,0 → **5.933,6** | 400,2 → 665,5 | 1.877,3 → **15.242,1** | 3,59 → 0,73 |
| typical `101` | 1 | 20/20 | 357,5 → **409,0** | 0,3 → **179,4** | 1.430,0 → 1.496,0 | 1.694,5 → **2.218,2** | 0,50 → 0,43 |
| typical `101` | 4 | 20/20 | 308,7 → **1.389,8** | 2.791,5 → **5.049,2** | 3.164,9 → 3.331,8 | 6.569,0 → **15.707,0** | 0,65 → 0,40 |
| typical `101` | 8 | 20/20 | 235,8 → **2.574,6** | 11.369,2 → **16.788,3** | 3.832,0 → 3.872,0 | 34.350,7 → **31.724,4** | 0,35 → 0,31 |
| long `125` | 1 | 12/12 | 210,9 → **531,3** | 0,2 → **167,3** | 2.974,6 → 3.189,6 | 3.476,8 → **3.699,1** | 0,29 → 0,26 |
| long `125` | 4 | 12/12 | 209,1 → **1.296,7** | 5.535,5 → **9.778,8** | 5.864,3 → 6.330,2 | 14.003,0 → **18.092,3** | 0,33 → 0,23 |
| long `125` | 8 | 12/12 | 300,7 → **3.120,9** | 19.026,6 → **20.199,4** | 6.052,8 → 9.239,7 | 38.759,3 → **73.210,2** | 0,23 → 0,16 |
| precomputed `153` | 1 | 20/20 | 358,8 → **564,1** | 0,3 → **193,7** | 40,6 → 45,1 | 148,2 → **378,9** | 0,92 → 0,74 |
| precomputed `153` | 4 | 20/20 | 490,6 → **1.224,5** | 1,2 → **1.652,8** | 54,7 → 60,7 | 79,8 → **3.175,4** | 4,56 → 1,31 |
| precomputed `153` | 8 | 20/20 | 397,7 → **2.304,6** | 69,5 → **5.071,6** | 71,0 → 64,1 | 287,7 → **7.046,3** | 9,92 → 1,15 |

![Async: hàng chờ trong RAM so với Pub/Sub](charts/07_async_memory_vs_pubsub.png)

Sync không đi qua phần mới và gần như không đổi, trừ ô `long 125, C=8`: **2/12 request quá hạn 30 s** (lần trước 12/12 thành công
nhưng đều > 10 s; p95 của 10 request còn lại 29,98 s). Chưa xác minh nguyên nhân; nghi Cloud SQL 1 vCPU bận hơn vì giờ phải
phục vụ thêm kết nối của gateway/worker.

### 6.3 Giải thích

- **Bền hơn:** việc nằm trong Pub/Sub + Cloud SQL nên pod chết không mất việc, chạy được nhiều pod gateway.
- **Chậm hơn rõ, chủ yếu do cách cài đặt bản đầu, không phải do Pub/Sub:**
  1. Mỗi thao tác (nhận vé, mỗi lần app hỏi trạng thái 5 lần/giây, nhận việc, ghi kết quả) **mở kết nối TLS mới** tới Cloud SQL 1 vCPU.
  2. Nhận vé được **xếp hàng bằng một khóa chung** (`pg_advisory_xact_lock`) để đếm đúng trần 64, cộng một lượt HTTPS publish.
  3. Mỗi việc thêm 4 lượt gọi mạng (pull, claim, finish, ack) ≈ **0,17–0,19 s** ngay cả khi không ai chờ; với việc ~45 ms
     như `153` thì phần phụ lớn hơn chính việc tính → thông lượng Async `153` ở C=8 giảm **9,92 → 1,15 req/s**.
- **Hướng tối ưu (chưa làm):** giữ pool kết nối DB (`psycopg_pool`), bỏ khóa chung (đếm gần đúng hoặc dùng hạn mức của Pub/Sub),
  cache trạng thái việc để poll không chạm DB, kéo nhiều tin một lần và ack theo lô, tăng `ASYNC_WORKERS` lên 3–4.
- **Kết luận cho sản phẩm không đổi:** màn hình đặt xe vẫn dùng Sync + kết quả tính sẵn; Async dùng cho việc nền/lịch sử dài,
  nơi **không mất việc** quan trọng hơn vài giây chờ thêm.

### 6.4 Bản tối ưu (đo lại 01/12, `artifacts/cp3/cp3_gke_benchmark_pubsub_v2.json`)

Sửa ba nguyên nhân ở 6.3: giữ sẵn tối đa 8 kết nối Cloud SQL để dùng lại; bỏ khóa chung, gộp "đếm chỗ trống + ghi việc"
vào **một câu SQL** (lúc rất đông trần 64 có thể vượt vài việc, thử 16 luồng chỉ vượt 1); worker giữ kết nối Pub/Sub và
**gửi ack theo lô** bằng một luồng riêng. Async **216/216 thành công, 0 `queue_full`**, log sạch (`privacy_clean = true`).

Số liệu chọn lọc (p95 trừ khi ghi khác), mỗi ô: **RAM → Pub/Sub bản đầu → Pub/Sub tối ưu**:

| Ô (Async) | `submit` p95 (s) | `queue_wait` p50 (s) | `job_e2e` p95 (s) | req/s |
| --- | ---: | ---: | ---: | ---: |
| precomputed `153`, C=8 | 0,40 → 2,30 → **1,89** | 0,07 → 5,07 → **1,44** | 0,29 → 7,05 → **2,04** | 9,92 → 1,15 → **3,75** |
| short `117`, C=8 | 0,35 → 2,73 → **2,35** | 0,95 → 5,93 → **1,37** | 1,88 → 15,24 → **3,74** | 3,59 → 0,73 → **2,64** |
| typical `101`, C=8 | 0,24 → 2,57 → **2,60** | 11,37 → 16,79 → **15,73** | 34,35 → 31,72 → **29,89** | 0,35 → 0,31 → **0,36** |
| long `125`, C=8 | 0,30 → 3,12 → **2,24** | 19,03 → 20,20 → **22,81** | 38,76 → 73,21 → **42,71** | 0,23 → 0,16 → **0,19** |
| precomputed `153`, C=4 | 0,49 → 1,22 → **1,03** | 0,00 → 1,65 → **0,67** | 0,08 → 3,18 → **0,95** | 4,56 → 1,31 → **2,60** |
| mọi workload, C=1 | 0,21–0,36 → 0,41–0,56 → **0,50–0,70** | ≈0 → 0,17–0,19 → **0,14–0,15** | — | — |

![Async: ba bản hàng chờ](charts/08_async_three_versions.png)

- **Phần chờ hàng giảm mạnh** với việc nhanh (`153`, `117`): `job_e2e` p95 giảm 3–4 lần so với bản đầu; việc dài (`125`) từ
  73 s về 43 s, gần bản RAM (39 s). Việc vừa/dài vẫn bị giới hạn bởi **2 bộ xử lý**, không phải bởi hàng chờ.
- **Nhận vé gần như không nhanh hơn** (1,9–2,6 s ở C=8). Nguyên nhân tìm thấy sau lượt đo: bản này giữ kết nối Pub/Sub
  **theo từng luồng**, mà máy chủ của cổng Async tạo **luồng mới cho mỗi request** → mỗi lần nhận vé vẫn bắt tay TLS mới tới
  `pubsub.googleapis.com`. Đã sửa (dùng chung một nhóm kết nối giữa các luồng, có test) nhưng **chưa đo lại trên GKE**.
  Ngoài ra `kubectl port-forward svc/...` chỉ trỏ vào **1 trong 2 pod** gateway, nên lượt đo chưa dùng được pod thứ hai.
- **Sync dao động hơn hai lần trước** dù không đi qua phần mới: `short 117, C=4` p95 0,54 → 2,34 s; `long 125, C=8` có
  **4/12 request quá hạn 30 s** (bản đầu 2/12, lần 26/11 0/12). Chưa xác minh; nghi do Cloud SQL 1 vCPU và cụm 4 vCPU giờ còn
  phục vụ thêm 3 pod Async. Không nên đọc khác biệt Sync giữa ba lượt đo là do thay đổi code.
- **Kết luận giữ nguyên:** Pub/Sub đổi lấy độ bền (không mất việc khi pod chết) với chi phí khoảng 0,15 s chờ thêm mỗi việc và
  nhận vé chậm hơn; để rút ngắn `job_e2e` cho việc nặng cần thêm bộ xử lý (`ASYNC_WORKERS` 3–4) chứ không phải đổi hàng chờ.
