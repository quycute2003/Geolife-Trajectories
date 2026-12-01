# CP2 · So sánh model và tiêu chí release

## So sánh trên GeoLife

Hai lượt CLI đã lưu bao phủ **182 user, 18.670 trajectories, 24.876.978 điểm gốc**
và **24.177.772 điểm sau làm sạch**. Cả hai dùng pipeline `0.2.0`, `baseline-v1` và
toàn bộ lịch sử của từng user. Phạm vi trong audit, coverage, chẩn đoán trước gom cụm
và **10.339 bản ghi lần dừng** khớp. Audit cũ chưa lưu hash của GPS đầu vào. [Báo cáo CP1](../cp1/benchmark.md)

| Chỉ số | `heuristic-v1` | `dbscan-v1` |
| --- | ---: | ---: |
| Cụm | 3.577 | 552 |
| Lần dừng bị gắn nhãn nhiễu | 0 | 3.296 (31,88%) |
| POI | 265 | 202 |
| User có gợi ý Home | 28 (15,38%) | 37 (20,33%) |
| User có gợi ý Office | 8 (4,40%) | 18 (9,89%) |

| Vai trò | Cả hai `unknown` | Heuristic `unknown` → DBSCAN gợi ý | Heuristic gợi ý → DBSCAN `unknown` | Cả hai gợi ý | Cách nhau ≤200 m | Trung vị khoảng cách |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Home | 145 | 9 | 0 | 28 | 28/28 | 0,42 m |
| Office | 164 | 10 | 0 | 8 | 8/8 | 2,54 m |

Ngưỡng 200 m từ CP1 mô tả mức đồng thuận theo khoảng cách Haversine giữa hai gợi ý.
GeoLife thiếu nhãn Home và Office độc lập nên độ đúng của các gợi ý bổ sung chưa được xác nhận.

```powershell
$env:VIRTUAL_ENV = (Resolve-Path .venv).Path
py -X utf8 scripts/compare_release_models.py
```

Script tạo `summary.json`, `user-metrics.csv` và `user-role-comparison.csv` trong
`artifacts/cp2/model-comparison/`.

## Ca kiểm tra bắt buộc

Các ca GPS tổng hợp dùng `baseline-v1`, timezone `Asia/Shanghai` và dung sai **25 m**
cho mỗi tọa độ gợi ý.

| Ca | Home kỳ vọng | Office kỳ vọng |
| --- | --- | --- |
| Năm lần ghé đêm và năm lần ghé giờ làm, qua hai tuần | 39,9000° N · 116,3000° E | 39,9300° N · 116,3400° E |
| Năm lần ghé đêm, qua hai tuần | 39,9000° N · 116,3000° E | `unknown` |
| Một lần dừng 10 phút | `unknown` | `unknown` |

Cả hai model đã qua ba ca khi gọi API v1 qua WSGI. Chạy lại bằng lệnh sau.

```powershell
py -X utf8 -m pytest -q tests/test_contract_cli.py -k release_location_expectations
```

Trước canary, kiểm tra các ca tọa độ trên bản đã đóng gói và xác nhận model, pipeline, hash
cấu hình và snapshot thực thi. Với API v2, đối chiếu user `101` với JSON CLI của từng model.
Kiểm tra cả ID vắng, ID sai kiểu, ID có số 0 đầu, lịch sử ngắn và lịch sử vượt giới hạn.

## Benchmark Lambda local

Ngày 2026-11-12, cùng image `geolife-lambda:local` (`def73db5f385`) chạy với PostgreSQL local,
snapshot `geolife-1.3`, pipeline `0.2.0` và `baseline-v1`. Mỗi cặp lịch sử và model có
một container riêng, giới hạn 2 CPU và 2 GiB, một lượt warmup và năm lượt đo. Ba user được
chọn theo p10, p50 và max về số điểm trong 128 lịch sử có từ 1 đến 100.000 điểm.

| User | Điểm GPS | Model | DB p50 (ms) | Suy luận p50 (ms) | Handler p50 (ms) | Handler max (ms) | Peak RSS (MiB) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 117 · ngắn | 341 | `heuristic-v1` | 33,8 | 55,0 | 89,1 | 99,9 | 169,0 |
| 117 · ngắn | 341 | `dbscan-v1` | 36,1 | 63,0 | 100,2 | 195,3 | 170,5 |
| 145 · điển hình | 9.907 | `heuristic-v1` | 137,1 | 103,2 | 247,4 | 364,1 | 177,5 |
| 145 · điển hình | 9.907 | `dbscan-v1` | 134,8 | 96,7 | 232,9 | 256,7 | 177,5 |
| 125 · dài | 96.522 | `heuristic-v1` | 1.175,5 | 892,6 | 2.050,4 | 2.360,0 | 251,7 |
| 125 · dài | 96.522 | `dbscan-v1` | 1.082,0 | 867,2 | 1.951,8 | 2.244,6 | 253,5 |

Cả 30 lượt đo đều trả HTTP 200 ở handler. Với lịch sử điển hình và dài, đọc DB chiếm
55,4–58,2% thời gian handler theo trung vị tỷ lệ của từng lượt. Số đo DB gồm mở kết nối,
truy vấn, nhận dữ liệu và dựng DataFrame. Peak RSS tính cho tiến trình Python từ khi khởi
động đến hết lượt đo. [Lệnh benchmark](../../README.md#đo-hiệu-năng-lambda-local)

Số đo từng lượt và image ID đầy đủ nằm trong `artifacts/cp2/lambda-local-benchmark.json`.
Kế hoạch hiện tại đo cold start và p95 đầu cuối trên [Knative local](../../docs/cp2-knative-deploy.md)
trước khi chốt ngưỡng canary.

## Canary Knative local ngày 2026-11-17

Người dùng đã tạo cluster Docker Desktop Kubernetes `v1.36.1`, cài Knative Serving và Kourier,
deploy Blue và Green. Hai Revision qua Kourier đều trả HTTP 200, khớp toàn bộ JSON CLI user `101`
và qua kiểm tra ID vắng, ID kiểu số. Một lượt `sample --requests 100` qua URL live cho kết quả sau.

| Model | Trọng số | Request thành công | p95 phía client |
| --- | ---: | ---: | ---: |
| `heuristic-v1` | 90% | 88 | 594 ms |
| `dbscan-v1` | 10% | 12 | 5.219 ms |

Tổng 100 lượt có 0 lỗi. Lượt đo này xác nhận chia traffic trên cluster. Cỡ mẫu theo model
chưa đạt mức 100 lượt mỗi bản trong bảng đề xuất. Script tính p95 theo nearest rank, nên p95
của 12 lượt Green là giá trị lớn nhất trong mẫu. Chưa có từng latency và log cold start để
xác định nguyên nhân. P95 Green vượt mốc đề xuất 5 giây và cần đo bổ sung trước khi chọn promote.

Sau lượt canary, người dùng rollback về Blue và kiểm tra cùng URL live. HTTP 200,
`model_version=heuristic-v1`, kết quả user `101` khớp CLI; các ca ID vắng và ID sai kiểu đều qua.
Stopwatch phía PowerShell ghi 11,5309006 giây cho chuỗi lệnh rollback và toàn bộ lượt kiểm thử.
Thời gian này gồm các lệnh CLI và request kiểm tra. Độ trễ đổi Route riêng chưa được đo tách.

Sau thời gian rảnh, hai request liên tiếp đến `/version` của Blue đều trả 200, cùng cấu hình.
Lần đầu mất 4,283861 giây, lần sau 0,010708 giây. Chưa có output xác nhận pod bằng 0 và sự kiện
pod trong lượt báo cáo, nên đây là số đo sau thời gian rảnh và lượt ngay sau đó. Cần đối chiếu
vòng đời pod để xác nhận cold start. Endpoint `/version` chỉ trả metadata; thời gian suy luận
GPS cần đo riêng qua `/v2/locations/infer`.

### Đo riêng từng Revision sau warmup

Người dùng chạy `sample --track green --warmup 1 --requests 100`, sau đó chạy tương tự cho
Blue. Cả hai gọi suy luận user `101`, cùng snapshot và cấu hình, tuần tự qua Kourier.

| Model | Warmup được loại khỏi p95 | Lượt đo thành công | Lỗi | p95 lượt đo |
| --- | ---: | ---: | ---: | ---: |
| `dbscan-v1` | 4.969 ms | 100 | 0 | 563 ms |
| `heuristic-v1` | 5.000 ms | 100 | 0 | 594 ms |

P95 Green bằng khoảng 94,8% p95 Blue. Với workload user `101` sau warmup, hai bản đạt cỡ mẫu
và các mốc p95 đề xuất. Lượt đo này dùng từng URL tag tuần tự, khác với lượt canary có hai bản
nhận traffic xen kẽ. Các lần warmup chậm phù hợp với khả năng có chi phí khởi động; chưa có
log vòng đời pod để xác nhận nguyên nhân của từng request. Client hiện chờ tối đa 60 giây,
nên phép đo chưa kiểm tra deadline 10 giây ở bảng đề xuất. Các độ dài lịch sử khác còn cần đo.

Sau promote, người dùng gọi lại URL live và xác nhận HTTP 200, `model_version=dbscan-v1`,
pipeline `0.2.0`, cấu hình `baseline-v1`, kết quả user `101` khớp JSON CLI. Có 13.738 điểm,
29 lần dừng, 3 địa điểm, Home `predicted`, Office `unknown`. Các ca ID vắng và ID kiểu số đều qua.

## Scale-to-zero và cold start trên Knative ngày 2026-11-18

Đo qua Kourier trên Docker Desktop với `POST /v2/locations/infer`, body chỉ có `user_id=101`
và snapshot `geolife-1.3-demo-v1` (13.738 điểm cho user này). Với từng URL tag, xác nhận danh sách
pod của Revision trống, gửi hai request liên tiếp rồi quan sát pod mới Ready. Route live lúc đo
có Blue 0% và Green 100%.

| Revision | Pod trước lượt gọi đầu | Lượt gọi đầu | Lượt gọi ngay sau | Pod sau lượt đo |
| --- | ---: | ---: | ---: | --- |
| Blue (`heuristic-v1`) | 0 | 5.037 ms | 543 ms | 2 pod, có pod Ready |
| Green (`dbscan-v1`) | 0 | 6.177 ms | 568 ms | 2 pod, có pod Ready |

Cả bốn request trả HTTP 200 và khớp toàn bộ JSON CLI sau khi bổ sung metadata config và snapshot
cho bản đối chiếu. Số đo là thời gian phía client qua port-forward. Mỗi dòng là một cặp request;
số p95 sau warmup ở lượt 100 request đã ghi riêng. `artifacts/cp2/knative-cold-start.json` lưu dấu
thời gian, tên và UID pod mới, latency chưa làm tròn và kết quả đối chiếu.

## Canary Knative với PostgreSQL ngày 2026-11-19

Hai Revision trong `geolife-knative-postgres` dùng image `dev.local/geolife-api:0.2.0-postgres`
và cùng snapshot PostgreSQL `geolife-1.3-full-v1`. Snapshot có 182 user, 24.876.978 điểm GPS
và 108 kết quả tính trước cho lịch sử dài. API qua hai URL preview khớp toàn bộ JSON CLI cho
`101` (13.738 điểm, suy luận khi gọi) và `153` (2.156.994 điểm, dùng kết quả tính trước).

| Revision | Trọng số canary | Request thành công | P95 đầu cuối |
| --- | ---: | ---: | ---: |
| Blue `heuristic-v1` | 90% | 88/100 | 938 ms |
| Green `dbscan-v1` | 10% | 12/100 | 890 ms |

Gửi 100 request suy luận cho `101` qua URL live, ghi nhận 0 lỗi. P95 mô tả lần diễn tập,
với 12 mẫu ở Green. Promote trả `dbscan-v1`, rollback trả `heuristic-v1` trên cùng URL, đều
khớp CLI. Đổi Route về Blue mất khoảng 1,3 giây. Toàn bộ thao tác rollback và kiểm tra API
mất 8,55 giây. Sau diễn tập, live ở Blue 100% và Green vẫn có URL preview.

Khi từng Revision đang ở 0 pod, request suy luận đầu tiên của Blue mất 6.437 ms và Green
mất 6.688 ms. Request kế tiếp lần lượt mất 938 ms và 781 ms. Đây là phép đo từng cặp request
qua URL preview khi làm nóng Revision.

Lượt đầu dừng ở canary khi PostgreSQL ngừng chạy và API trả 503. Instance ban đầu báo lỗi
checkpoint khi khởi động lại. Lượt hoàn tất dùng một instance nạp lại từ snapshot full tại
`artifacts/cp2/postgres-knative-rehearsal/data`. Xem `artifacts/cp2/knative-postgres-rollout.log`
cho lần đầu và `artifacts/cp2/knative-postgres-restored.log` cho lần hoàn tất.

## Canary trên GKE ngày 2026-11-25

Cụm GKE `geolife-cp2` chạy Knative Serving và Kourier v1.24.0 tại `asia-southeast1-b`
(context `gke_project-03fd42dd-48b7-4be5-842_asia-southeast1-b_geolife-cp2`).
Service `geolife-inference` trong namespace `geolife-knative` phục vụ nội bộ tại URL live
`http://geolife-inference.geolife-knative.svc.cluster.local`. Hai Revision `geolife-inference-blue`
(`heuristic-v1`) và `geolife-inference-green` (`dbscan-v1`) dùng cùng snapshot `geolife-1.3-full-v1`
trên Cloud SQL PostgreSQL 18. Log import ghi 182 user, 24.876.978 điểm GPS và 108 kết quả tính trước.

Build target `postgres` từ commit `644b1432b0419ce98e186931af6b362f589b6fd0` xác minh
container tải được API và driver PostgreSQL, rồi đẩy image
`ghcr.io/quycute2003/geolife-inference@sha256:a2d574de1623cd01c99d3977e7314bf52c859af4cc11b8a2cc97778230e8d4b9`.
[Kết quả GitHub Actions](https://github.com/quycute2003/Geolife-Trajectories/actions/runs/45549033917)

### Kiểm thử API và đối chiếu toàn bộ JSON CLI trên GKE

Qua port-forward `kourier-internal` từ Cloud Shell (`2026-11-25T09:25:23Z`), khi Route đang ở
trọng số 90/10, hai URL tag
`http://blue-geolife-inference.geolife-knative.svc.cluster.local` và
`http://green-geolife-inference.geolife-knative.svc.cluster.local` cùng được kiểm tra đầy đủ:

- `/health` trả HTTP `200` và `{"status":"ok"}` trên cả hai Revision (Blue `10.681,3 ms`,
  Green `9.884,2 ms` sau trạng thái rảnh).
- `/version` trả HTTP `200` kèm `Cache-Control: no-store`, `pipeline_version=0.2.0`,
  `config_version=baseline-v1`, `config_sha256=a1e6ce4aac7398df9df9f66d768fcafee50cea241f94bc48654e4717ea5dc6ea`
  và `model_version` tương ứng (`heuristic-v1` ở Blue, `dbscan-v1` ở Green), khớp metadata trong
  response suy luận.
- `POST /v2/locations/infer` cho user `101` (13.738 điểm, suy luận khi gọi) và `153` (2.156.994 điểm,
  kết quả tính trước) đều trả HTTP `200`, `Cache-Control: no-store`, `data_snapshot_id=geolife-1.3-full-v1`
  và **khớp toàn bộ JSON CLI** (SHA-256 chuẩn hóa và SHA-256 JSON gốc khớp tuyệt đối cả bốn cặp
  user/model, gồm `inference_id`):
  - Blue `heuristic-v1`: `101` (29 stays, 13 cụm, Home `unknown`, Office `unknown`, `1.927,8 ms`),
    `153` (497 stays, 281 cụm, Home `unknown`, Office `unknown`, `2.790,1 ms`).
  - Green `dbscan-v1`: `101` (29 stays, 3 cụm, Home `predicted`, Office `unknown`, `1.655,0 ms`),
    `153` (497 stays, 17 cụm, Home `unknown`, Office `predicted`, `863,0 ms`).
- Các ca biên qua trên cả hai Revision: `user_id="999"` trả HTTP `404` (`user_not_found`),
  `user_id=101` (kiểu số) trả HTTP `422` (`validation_error`).

### Lượt canary 90/10

Lượt canary gọi `POST /v2/locations/infer` cho user `101` 100 lần qua cùng URL live
và ghi nhận 100 lượt thành công, 0 lỗi.

| Revision | Trọng số Route | Request thực tế |
| --- | ---: | ---: |
| Blue `heuristic-v1` | 90% | 92/100 |
| Green `dbscan-v1` | 10% | 8/100 |

Lượt này xác minh phân luồng qua cả hai Revision trên cùng URL live với tỷ lệ quan sát 92/8.

### Đo p95 đầu cuối theo từng model trên GKE

Đo riêng từng URL tag tuần tự qua port-forward `kourier-internal` với cùng request
`POST /v2/locations/infer` cho user `101` (13.738 điểm), 1 lượt warmup loại khỏi p95 và **100 lượt đo**
mỗi model với deadline phía client **10 giây** (tính p95 theo nearest rank).

| Model | Warmup (loại khỏi p95) | Thành công | Lỗi HTTP | Timeout (>10 s) | Min (ms) | p50 (ms) | p95 (ms) | Max (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Blue `heuristic-v1` | 1.968,1 ms | 100/100 | 0 | 0 | 1.513,1 | 1.918,4 | 2.242,8 | 2.335,4 |
| Green `dbscan-v1` | 10.847,6 ms | 100/100 | 0 | 0 | 1.470,9 | 1.706,3 | 2.126,2 | 2.383,2 |

- **Đối chiếu ngưỡng đề xuất (workload user `101` sau warmup):** đạt cỡ mẫu 100/100 mỗi bản,
  0% lỗi HTTP (≤1%), 0 timeout ở deadline 10 giây, p95 cả hai bản đều dưới 5 giây
  (`2.242,8 ms` và `2.126,2 ms`) và p95 `dbscan-v1` bằng **94,8%** p95 `heuristic-v1` (≤120%).
- **Lưu ý thực tế:** lượt warmup của Green sau thời gian rảnh mất `10.847,6 ms` (vượt 10 giây),
  tương tự `/health` đầu tiên của Blue (`10.681,3 ms`) và Green (`9.884,2 ms`), phản ánh chi phí
  khởi động lại pod khi scale-to-zero; cần tính tới warmup hoặc `minScale` nếu production yêu cầu
  deadline 10 giây cho cả request lạnh. Phép đo trên GKE mới chạy tuần tự cho `user_id="101"`;
  các độ dài lịch sử khác và tải đồng thời chưa đo p95 100 lượt trên cloud.

### Diễn tập promote 0/100 và rollback 100/0 trên GKE

Thực hiện liên tiếp trên **cùng URL live** `http://geolife-inference.geolife-knative.svc.cluster.local`:

| Bước | Trọng số Route | Thời gian đổi Route | Kết quả kiểm tra trên URL live |
| --- | --- | ---: | --- |
| Promote | Blue `0%` / Green `100%` | `1,813 s` | HTTP `200`, `/health` (`144,7 ms`), `/version` = `dbscan-v1` (`153,8 ms`), `geolife-1.3-full-v1`, khớp toàn bộ JSON CLI cho `101` (`1.839,6 ms`) và `153` (`647,1 ms`), qua ca 404/422. |
| Rollback | Blue `100%` (gỡ tag `green`) | `1,910 s` | HTTP `200`, `/health` (`8.807,4 ms` sau khi Blue rảnh), `/version` = `heuristic-v1` (`157,4 ms`), `geolife-1.3-full-v1`, khớp toàn bộ JSON CLI cho `101` (`1.625,6 ms`) và `153` (`3.398,5 ms`), qua ca 404/422. |

Tổng thời gian rollback kèm toàn bộ lượt kiểm tra API live là **16,265 giây** (gồm 1,910 giây đổi Route
và 8,807 giây đánh thức pod Blue ở lệnh `/health` đầu tiên). Sau diễn tập, Route bàn giao ở trạng thái
**Blue (`geolife-inference-blue`, `heuristic-v1`) = 100%** trên URL live
`http://geolife-inference.geolife-knative.svc.cluster.local` (tag `green` đã được gỡ theo đúng hành vi
`knative_rollout.py rollback`). Bằng chứng JSON đầy đủ lưu tại `artifacts/cp2/gke-cp2-verify-2026-11-25.json`.

## Kiểm tra gói MLflow ngày 2026-11-18

Đã tạo script `scripts/register_mlflow_models.py` và wrapper thực thi
`scripts/mlflow_geolife_model.py`. Gói model có code, cấu hình và snapshot SQLite để gọi
suy luận bằng `user_id`. Hai thuật toán được lưu thành version của `geolife-home-office`
và gắn alias theo tên thuật toán sau khi tải lại version và kiểm tra thành công.

Lượt kiểm tra dùng MLflow 3.18.0 với thư viện core đã khóa, backend riêng tại
`artifacts/cp2/mlflow-check/`. Từng model được tải trong tiến trình mới chạy ngoài repo;
đã xác nhận import code từ bundle và đối chiếu mọi trường JSON CLI cho toàn bộ snapshot:
user `101`, `117`, `125`, `145`, tổng 120.508 GPS points. Cả hai bản khớp trước và sau
đăng ký; ID số, rỗng, quá dài và vắng đều bị từ chối. Ba regression tests qua, gồm tải
model sau khi xóa artifact nguồn và từ chối snapshot/config trong bundle bị sửa.

Lượt đăng ký vào server local tại `http://127.0.0.1:5001` đã hoàn tất. Trong
`geolife-home-office`, bản lịch sử ngày 2026-11-18 là version 1 (`heuristic-v1`) và version 2
(`dbscan-v1`) gắn snapshot SQLite demo `geolife-1.3-demo-v1` và ID image local
`sha256:9af6aa69e5b48342e37b566c6b01b8e7489db523c91d65527f8c9cfc13ba864e` (lưu trong
`artifacts/cp2/mlflow/registration.json`).

### Đồng bộ MLflow với bản phát hành GKE ngày 2026-11-25

Để xử lý chênh lệch giữa snapshot demo trong MLflow v1/v2 với snapshot full trên Cloud SQL GKE
(không nhồi file SQLite full 3,51 GB vào artifact store), đã đăng ký **version 3** và **version 4**
vào `geolife-home-office` và chuyển alias `@heuristic-v1` → v3, `@dbscan-v1` → v4 (giữ v1/v2 làm
lịch sử). Mỗi bundle vẫn giữ gói pyfunc nhẹ để tải lại trong tiến trình mới ngoài repo và kiểm
chứng khớp toàn bộ JSON CLI trên 4 user kiểm chứng (`verification_snapshot_id=geolife-1.3-demo-v1`,
120.508 điểm), đồng thời gắn bằng chứng kiểm thử GKE (`artifacts/cp2/gke-cp2-verify-2026-11-25.json`)
và metadata bản cloud (`data_snapshot_id=geolife-1.3-full-v1`, digest GHCR, Revision GKE).
Cả v3 và v4 đều `READY`, `cli_parity=passed`; báo cáo lưu tại
`artifacts/cp2/mlflow/registration-gke.json`.

#### Bảng truy vết phiên bản trên GKE

| Model (`model_version`) | MLflow version & alias | MLflow Run ID | Knative Revision (`geolife-knative`) | Image digest GHCR | Cấu hình (`config_version` / `config_sha256`) | Snapshot phục vụ / kiểm chứng |
| --- | --- | --- | --- | --- | --- | --- |
| `heuristic-v1` (Blue) | `v3` · `@heuristic-v1` (`READY`, `cli_parity=passed`) | `05b39587aca84b4fafed7acf0d7b4d04` | `geolife-inference-blue` | `ghcr.io/quycute2003/geolife-inference@sha256:a2d574de1623cd01c99d3977e7314bf52c859af4cc11b8a2cc97778230e8d4b9` (commit `644b143`) | `baseline-v1` · `a1e6ce4aac7398df9df9f66d768fcafee50cea241f94bc48654e4717ea5dc6ea` | Phục vụ: `geolife-1.3-full-v1` (Cloud SQL, 182 user) · Bundle kiểm chứng: `geolife-1.3-demo-v1` (4 user) |
| `dbscan-v1` (Green) | `v4` · `@dbscan-v1` (`READY`, `cli_parity=passed`) | `c1bec8d7d91448d798c1384cbc493365` | `geolife-inference-green` | `ghcr.io/quycute2003/geolife-inference@sha256:a2d574de1623cd01c99d3977e7314bf52c859af4cc11b8a2cc97778230e8d4b9` (commit `644b143`) | `baseline-v1` · `a1e6ce4aac7398df9df9f66d768fcafee50cea241f94bc48654e4717ea5dc6ea` | Phục vụ: `geolife-1.3-full-v1` (Cloud SQL, 182 user) · Bundle kiểm chứng: `geolife-1.3-demo-v1` (4 user) |

### Kiểm tra giao diện đặt xe nối Knative trên GKE ngày 2026-11-26

Đã chạy `ride_booking.py --knative --namespace geolife-knative --snapshot geolife-1.3-full-v1 --full-geolife-users --allow-cloudshell-preview`
trong Cloud Shell (port-forward `kourier-internal` cổng `18081` → `http://geolife-inference.geolife-knative.svc.cluster.local`,
kèm snapshot metadata MLflow v3/v4 từ `artifacts/cp2/mlflow/registry-gke-snapshot.json`) và mở qua
**Cloud Shell Web Preview** (cổng `8080`).

- Chọn **Người dùng `009`** trên Route Blue 100% (`heuristic-v1`): API GKE trả gợi ý **Nhà** tại
  tọa độ `40.00279, 116.34398` (điểm đón mô phỏng `40.00499, 116.34118`), hiển thị bản đồ nền
  OpenStreetMap cùng hai ghim và màn hình **Xem lại chuyến đi** với nút **Xác nhận chuyến mô phỏng**.
- Mục **Phiên bản gợi ý** hiển thị đúng `Kourier / Knative · Blue · heuristic-v1 · geolife-1.3-full-v1`
  và **`MLflow v3 · Khớp metadata suy luận.`** (hết lệch metadata so với bản v1/v2 trước đó).
- Ghi nhận thực tế: ở lần tải đầu tiên, kết nối tới `tile.openstreetmap.org` vượt timeout 8 giây nên
  UI tự chuyển sang lưới tọa độ dự phòng vẫn giữ đủ ghim; sau khi đổi kích thước khung hình (mở
  DevTools), bản đồ nền OpenStreetMap tải và hiển thị bình thường.

## Ngưỡng canary đề xuất cho demo

Dùng `heuristic-v1` làm bản Blue đối chứng và `dbscan-v1` làm bản Green thử nghiệm. Cả hai dùng chung snapshot,
`baseline-v1` và tập request hợp lệ có các độ dài lịch sử đã đo. Chạy riêng các ca cố ý gửi input sai.

| Tiêu chí | Ngưỡng đề xuất |
| --- | --- |
| Chức năng | Qua toàn bộ ca bắt buộc và metadata khớp với bản thực thi. |
| Cỡ mẫu | Tối thiểu 100 lượt gọi hợp lệ được gán cho mỗi bản. |
| Mã HTTP bất ngờ | Tối đa 1% số lượt hợp lệ được gán cho mỗi bản. |
| Timeout phía client | Deadline 10 giây, 0 timeout trong mẫu của mỗi bản. |
| p95 đầu cuối | Tối đa 5 giây mỗi bản. p95 DBSCAN đồng thời tối đa 120% p95 heuristic khi đo cùng tập request và mức tải. |

Đo latency từ lúc client gửi request đến khi nhận xong response. Tính p95 trên các lượt thành công
và báo kèm số lỗi, timeout và cỡ mẫu theo version. Dùng log phía server để quy lỗi cho version
khi response thiếu metadata. Ghi riêng số lỗi chưa quy được version và xử lý chúng trước khi promote.
Mốc 5 giây, deadline 10 giây và mức chênh 20% là ngưỡng ban đầu cho demo. Xác nhận lại bằng
số đo baseline Knative và thời gian chờ của màn hình chọn điểm đến. Mẫu canary 100 request tổng
trong hướng dẫn chạy dùng để minh họa phân luồng. Khi so với bảng trên, dùng cỡ mẫu theo từng model.

**Đánh giá để chọn phiên bản** dùng các ca chức năng trên bản đã đóng gói và số đo từ Knative.
**Cải thiện độ đúng của gợi ý** cần tập có nhãn độc lập và tiêu chí cải thiện được chốt trước.
