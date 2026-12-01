# CP3 · Tuần 5A · Đo hiệu năng Sync và Async trên GKE

Mốc **26/11/2026** chạy trên cụm GKE `geolife-cp2` (`asia-southeast1-b`, hai máy
`e2-standard-2`, tổng 4 vCPU và 16 GiB RAM), với Cloud SQL PostgreSQL 18 (`geolife-cp2-pg`,
1 vCPU, 3,75 GiB RAM) và bộ dữ liệu `geolife-1.3-full-v1`.

- **Sync.** Máy gửi gọi `POST /v2/locations/infer` qua Kourier tới phiên bản Knative
  `geolife-inference-cp3` (`dbscan-v1`, `containerConcurrency: 1`, `min-scale: 0`) và chờ kết quả.
- **Async.** Máy gửi gọi `POST /v2/jobs/infer`, nhận `job_id` và hỏi trạng thái qua
  `GET /v2/jobs/{job_id}` mỗi 0,2 giây. Một pod trên GKE giữ hàng chờ 64 chỗ trong RAM.
  Hai bộ xử lý gọi cùng dịch vụ suy luận nội bộ.
- **Cách so sánh.** Tính từ lúc gửi yêu cầu đến lúc nhận kết quả tại máy gửi. Sync dùng `client_e2e`,
  Async dùng `client_poll_e2e`. Cả hai đi qua `kubectl port-forward` từ Cloud Shell. Sync có hạn chờ
  30 giây, Async có hạn hỏi trạng thái 90 giây sau khi nhận `job_id`. p50 là mốc giữa, p95 là
  thời gian chờ mà ít nhất 95% lượt thành công không vượt quá. Lượt lỗi và quá hạn được báo riêng.

## 1. Mốc tham chiếu 26/11 · Hàng chờ và kết quả trong RAM

Nguồn `artifacts/cp3/cp3_gke_benchmark.json`. Có **432 lượt đo** trong 24 nhóm, cộng 8 lượt khởi động
thử. Cả hai chế độ hoàn thành toàn bộ lượt đo, với 0 lỗi, 0 quá hạn và 0 lần hàng chờ đầy.

| Tác vụ | Mẫu | Điểm GPS | Khởi động Sync tại máy gửi (ms) | Khởi động Async tại máy gửi (ms) |
| --- | --- | ---: | ---: | ---: |
| Ngắn | `117` | 341 | 400,5 | 515,1 |
| Điển hình | `101` | 13.738 | 1.412,8 | 1.539,3 |
| Dài | `125` | 96.522 | 3.697,4 | 3.281,7 |
| Tính sẵn | `153` | 2.156.994 | 636,3 | 750,1 |

## 2. Kết quả mốc 26/11

C là số yêu cầu đồng thời. Thông lượng là số lượt hoàn tất thành công mỗi giây tại máy gửi.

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

### 2.2 Async

| Tác vụ | C | Thành công | Lỗi / Quá hạn | Thông lượng (lượt/giây) | Thời gian tại máy gửi p50 / p95 (ms) | Chờ hàng p50 (ms) | Xử lý p50 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `precomputed` (`153`) | 1 | 20/20 | 0 / 0 | 0,92 | 1.008,2 / 1.505,0 | 0,3 | 40,6 |
| `precomputed` (`153`) | 4 | 20/20 | 0 / 0 | 4,56 | 783,5 / 991,3 | 1,2 | 54,7 |
| `precomputed` (`153`) | 8 | 20/20 | 0 / 0 | 9,92 | 638,6 / 802,8 | 69,5 | 71,0 |
| `short` (`117`) | 1 | 20/20 | 0 / 0 | 1,78 | 500,4 / 702,0 | 0,3 | 192,8 |
| `short` (`117`) | 4 | 20/20 | 0 / 0 | 5,75 | 557,8 / 935,4 | 2,2 | 208,5 |
| `short` (`117`) | 8 | 20/20 | 0 / 0 | 3,59 | 1.707,8 / 2.350,9 | 949,0 | 400,2 |
| `typical` (`101`) | 1 | 20/20 | 0 / 0 | 0,50 | 1.966,2 / 2.305,8 | 0,3 | 1.430,0 |
| `typical` (`101`) | 4 | 20/20 | 0 / 0 | 0,65 | 6.370,6 / 6.880,4 | 2.791,5 | 3.164,9 |
| `typical` (`101`) | 8 | 20/20 | 0 / 0 | 0,35 | 15.725,0 / 34.665,5 | 11.369,2 | 3.832,0 |
| `long` (`125`) | 1 | 12/12 | 0 / 0 | 0,29 | 3.249,1 / 4.021,7 | 0,2 | 2.974,6 |
| `long` (`125`) | 4 | 12/12 | 0 / 0 | 0,33 | 11.480,7 / 14.379,4 | 5.535,5 | 5.864,3 |
| `long` (`125`) | 8 | 12/12 | 0 / 0 | 0,23 | 25.939,6 / 39.211,8 | 19.026,6 | 6.052,8 |

Hai cột chờ hàng và xử lý đo trong pod để chẩn đoán. Thời gian tại máy gửi còn gồm mạng và thời gian
hỏi trạng thái.

## 3. Nhận xét từ mốc 26/11

- Với 8 yêu cầu đồng thời, p95 của Sync và Async lần lượt là **0,46 và 0,80 giây** cho mẫu tính sẵn
  `153`, **1,11 và 2,35 giây** cho mẫu ngắn `117`. Với mẫu `153`, thông lượng lần lượt là **17,10**
  và **9,92 lượt/giây**.
- Ở mức 4 yêu cầu đồng thời, p95 của Sync và Async lần lượt là **12,09 và 6,88 giây** cho mẫu điển
  hình `101`, **18,18 và 14,38 giây** cho mẫu dài `125`.
- Với mẫu dài ở mức 8 yêu cầu đồng thời, p95 là **28,84 giây Sync** và **39,21 giây Async**.
  Trong pod Async, thời gian chờ hàng p50 là **19,03 giây** và thời gian xử lý p50 là **6,05 giây**.
- Phép đo phản ánh cấu hình cụm và đường truyền Cloud Shell tại thời điểm chạy. Các lượt đo dùng
  từng mẫu riêng và hai bộ xử lý Async cố định.

## 4. Lưu việc ở Firestore

Pod `geolife-async` giữ hàng chờ 64 chỗ trong RAM và chạy hai bộ xử lý. Mỗi `job_id` là khóa của
một bản ghi trong `geolife_async_jobs`. Bản ghi chứa trạng thái, mốc thời gian và kết quả hoặc lỗi.
Pod đọc và ghi bằng Firestore REST API với Workload Identity, dùng cấu hình mặc định cho thời hạn đọc
qua API là 24 giờ. Chính sách tự xóa sau hạn do người vận hành bật riêng nếu đồng ý với chi phí.

Khi pod dừng hoặc Firestore lỗi kéo dài, việc có thể kẹt ở `queued` hoặc `running`. Kết quả đã ghi
thành công vẫn đọc được sau khi pod thay thế, cho tới hạn.

## 5. Đo lại với Firestore

Lượt đo bắt đầu lúc **21:15 ngày 01/12/2026** theo giờ Việt Nam. Nguồn
`artifacts/cp3/cp3_gke_benchmark_firestore.json`. Lượt đo dùng cùng bộ dữ liệu, cỡ mẫu, ba mức đồng thời
và thời hạn chờ như ngày 26/11. Sync dùng bản `geolife-inference-cp3`. Cổng Async dùng image có mã
`sha256:299b14f0b9b6bcca9a87c46aec3ae14bea875760344d040efea80d2659ab4bbb`.
`/health` xác nhận Firestore, hai bộ xử lý và hàng chờ 64 chỗ.

Cả 8 lượt khởi động thử đều hoàn tất và được loại khỏi 432 lượt đo. **Async hoàn tất 216/216**,
0 lần quá hạn và 0 lần hàng chờ đầy. **Sync hoàn tất 215/216**. Lượt duy nhất thất bại chạm hạn
30 giây ở mẫu dài `125` với 8 yêu cầu đồng thời. Kiểm tra 28 dòng log Sync, 30 dòng log Async và
hai bản chụp `/metrics` trong tệp đo, không thấy trường tọa độ GPS hay `user_id`.

| Tác vụ | C | Sync p50 / p95 (giây) | Async p50 / p95 (giây) | Thông lượng Sync | Thông lượng Async | Sync thành công | Async thành công |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Tính sẵn (153) | 1 | 0,75 / 1,28 | 1,28 / 1,94 | 1,24 | 0,76 | 20/20 | 20/20 |
| Tính sẵn (153) | 4 | 0,28 / 0,93 | 0,88 / 1,91 | 9,08 | 3,71 | 20/20 | 20/20 |
| Tính sẵn (153) | 8 | 0,29 / 0,41 | 0,70 / 0,97 | 22,35 | 7,50 | 20/20 | 20/20 |
| Ngắn (117) | 1 | 0,36 / 0,54 | 0,54 / 0,75 | 2,62 | 1,66 | 20/20 | 20/20 |
| Ngắn (117) | 4 | 0,45 / 0,58 | 0,65 / 1,91 | 8,15 | 4,08 | 20/20 | 20/20 |
| Ngắn (117) | 8 | 0,92 / 1,42 | 2,51 / 3,15 | 6,20 | 2,74 | 20/20 | 20/20 |
| Điển hình (101) | 1 | 1,75 / 3,96 | 2,02 / 2,56 | 0,46 | 0,48 | 20/20 | 20/20 |
| Điển hình (101) | 4 | 5,61 / 9,84 | 6,37 / 7,28 | 0,60 | 0,61 | 20/20 | 20/20 |
| Điển hình (101) | 8 | 12,54 / 20,56 | 15,50 / 28,87 | 0,56 | 0,40 | 20/20 | 20/20 |
| Dài (125) | 1 | 3,15 / 3,41 | 3,59 / 6,62 | 0,32 | 0,26 | 12/12 | 12/12 |
| Dài (125) | 4 | 9,64 / 19,06 | 11,97 / 13,07 | 0,37 | 0,33 | 12/12 | 12/12 |
| Dài (125) | 8 | 18,88 / 28,87 | 26,14 / 38,85 | 0,28 | 0,23 | 11/12 | 12/12 |

Thông lượng tính theo lượt thành công mỗi giây. Mỗi giá trị p95 chỉ tính trên các lượt thành công
của nhóm, nên p95 Sync **28,87 giây** ở hàng cuối dựa trên 11 lượt.

- **Cùng lượt đo 01/12.** Ở 8 yêu cầu đồng thời, mẫu tính sẵn có p95 **0,41 giây Sync** và
  **0,97 giây Async**. Với mẫu dài, p95 là **28,87 giây Sync** và **38,85 giây Async**. Ở 4 yêu cầu
  đồng thời, p95 mẫu dài là **19,06 giây Sync** và **13,07 giây Async**.
- **So Async với mốc RAM 26/11.** Có 9/12 nhóm có p95 cao hơn. Ở 8 yêu cầu đồng thời, p95 mẫu tính sẵn
  tăng từ **0,80 lên 0,97 giây**, mẫu ngắn tăng từ **2,35 lên 3,15 giây**, mẫu dài giảm từ
  **39,21 xuống 38,85 giây**. Sync cũng dao động giữa hai ngày, chẳng hạn p95 mẫu tính sẵn ở 4 yêu cầu
  đồng thời tăng từ **0,50 lên 0,93 giây**. So sánh này phản ánh cả hai lượt chạy trên GKE qua Cloud
  Shell. Hai lượt đo này chưa đủ để định lượng riêng phần chênh lệch do Firestore.

![Thời gian p95 từ lúc gửi yêu cầu đến lúc nhận kết quả](charts/01_latency_p95_sync_vs_async.png)

![Thông lượng theo số yêu cầu đồng thời](charts/02_throughput_concurrency.png)

![Phân rã thời gian của lượt đo tại vị trí p50](charts/03_stage_breakdown_sync_vs_async.png)

Biểu đồ phân rã lấy các phần thời gian từ đúng một lượt ở vị trí p50 của mỗi nhóm. Tổng mỗi cột là
thời gian máy gửi chờ kết quả. Phần còn lại bao gồm mạng và các bước khác, trong đó Async có thời gian
hỏi trạng thái.
