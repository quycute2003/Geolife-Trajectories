# CP3 · Tuần 6 · Phân tích Data Drift, False Alarms và Biến động Thời gian (182 user GeoLife)

Cập nhật **2026-11-28**. Thí nghiệm chạy bằng [scripts/run_cp3_drift_experiment.py](../../scripts/run_cp3_drift_experiment.py)
trên **toàn bộ 182 user / 24.177.772 điểm GPS sạch** của GeoLife (`dbscan-v1`, `baseline-v1`, seed
cố định `20261128`, thời gian chạy `742,6 s`). Toàn bộ kết quả gốc lưu tại
`artifacts/cp3/drift/drift_results.json`.

> **Tuyên bố phạm vi minh bạch:** Các kịch bản **D1, D2, D3** là **biến đổi mô phỏng có kiểm soát**
> đặt trên dữ liệu GeoLife sạch để đo độ nhạy của 3 tầng giám sát; **không mô tả các kịch bản này là
> sự cố production thật**. GeoLife không có nhãn Home/Office độc lập nên thay đổi tỷ lệ `predicted` /
> `unknown` phản ánh **độ phủ và hành vi đầu ra**, **không phải accuracy**.

---

## 1. Bảng kết quả 3 tầng giám sát (Reference vs D1, D2, D3 · 182 user)

| Kịch bản (182 user) | Tổng điểm GPS | `dt` median p50 (s) | Gap > 5 phút (%) | Ngày đêm TB / user | PSI(`dt`) / KS(`dt`) | Tổng Stays | DBSCAN Noise (%) | Home `predicted` (`unknown` %) | Office `predicted` (`unknown` %) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Reference (Baseline)** | 24.177.772 | 3,0 | 1,03% | 24,97 | 0,00 / 0,00 | 10.339 | 31,88% | 37 (`79,7%`) | 18 (`90,1%`) |
| **D1 · Sampling thưa ≥ 180 s** *(Battery Saver)* | 454.158 | **181,0** | **14,56%** | 23,75 | **8,22 / 1,00** | 7.424 (-28,2%) | 31,48% | 32 (`82,4%`) | 18 (`90,1%`) |
| **D2 · Mất 70% coverage đêm** *(22h–06h)* | 21.532.596 | 3,0 | 1,08% | **8,22 (-67,1%)** | 0,00 / 0,01 | 8.612 (-16,7%) | 34,67% | **16 (`91,2%`)** | 18 (`90,1%`) |
| **D3 · Nhiễu tọa độ 35 m RMS** *(Urban Canyon)* | 24.177.772 | 3,0 | 1,03% | 24,97 | 0,00 / 0,00 | **4.927 (-52,3%)** | **35,17%** | **26 (`85,7%`)** | **14 (`92,3%`)** |

*(Kiểm chứng khớp baseline: Reference tái lập chính xác 100% kết quả CP1/CP2 — 24.177.772 điểm,
10.339 stays, 3.296 noise stays = 31,88%, 37 Home và 18 Office.)*

![Tác động Drift D1-D3 qua 3 tầng giám sát](charts/04_drift_scenarios_impact.png)

### Bài học cốt lõi: vì sao cả 3 tầng giám sát đều KHÔNG thể thay thế nhau

1. **D1 (Sampling thưa ≥ 180 s — Battery Saver):**
   - Số điểm giảm **98,1%**, `gap > 5 phút` tăng **14 lần** (`1,03% → 14,56%`), `PSI(dt) = 8,22` và `PSI(gap) = 6,65`.
   - Trong khi đó, tỷ lệ `Home unknown` mới tăng nhẹ `+2,7 pp` (`79,7% → 82,4%`) và Office giữ nguyên `18`.
   - **Ý nghĩa:** nếu chỉ nhìn Output `unknown` rate sẽ phát hiện muộn; **Tầng 1 (Input quality: `dt`, gap rate)** bắt D1 sớm và rõ nhất.
2. **D2 (Mất 70% khối quan sát khung đêm 22:00–06:00):**
   - Tổng số điểm chỉ giảm nhẹ 10,9% (`24,18M → 21,53M`), `PSI(dt) ≈ 0,00`, `gap > 5 phút` giữ nguyên `1,08%`, và **Office vẫn 18/18 không đổi**.
   - Nhưng **`mean_night_observed_days` sập -67,1%** (`24,97 → 8,22` ngày, `KS = 0,2692`) làm **Home `predicted` sập hơn một nửa (`37 → 16`, `unknown` nhảy vọt `+11,5 pp` lên `91,2%`)**, với lý do `insufficient_evidence` tăng từ `133 → 164` user.
   - **Ý nghĩa:** giám sát tổng lượng GPS hay `dt` sẽ bỏ sót D2 hoàn toàn; bắt buộc theo dõi **coverage theo khung giờ (`night_observed_days` / `work_observed_days`)** và **`unknown` riêng cho từng vai trò (Home vs Office)**.
3. **D3 (Nhiễu tọa độ GPS 35 m RMS — Urban Canyon):**
   - Mọi chỉ số thời gian và khối lượng (`total_points`, `dt`, `gap > 5 phút`, `night_days`, `work_days`) đều **bằng 0 drift tuyệt đối** (`PSI = 0,00`)!
   - Tuy nhiên **Tầng 2 (`stays`) sập mạnh `-52,3%`** (`10.339 → 4.927` stays) do nhiễu 35 m đẩy các fix vượt bán kính 100 m của stay detector, DBSCAN noise tăng lên `35,17%`, kéo **Home giảm `37 → 26` (-29,7%)** và **Office giảm `18 → 14` (-22,2%)**.
   - **Ý nghĩa:** khi dữ liệu hỏng ở chiều không gian (tọa độ nhiễu), chỉ có **Tầng 2 (`stay_events`, `dbscan_noise_rate`)** và **Tầng 3 (`unknown`)** mới phát hiện được — còn kiểm tra timestamp/volume sẽ báo "xanh" giả!

---

## 2. Cơ cấu lý do `unknown` và Biến động tự nhiên theo thời gian trong GeoLife

![Lý do Home unknown và tách thời gian Early vs Late](charts/05_drift_unknown_reasons_and_temporal.png)

Để trả lời câu hỏi *"Dữ liệu lịch sử tĩnh khác luồng production đang thay đổi ở đâu?"*, ta tách theo
**mốc giữa thời gian** (`early_half` vs `late_half`) trên **106/182 user đủ điều kiện** (có khoảng
lịch ≥ 28 ngày và ≥ 14 ngày quan sát):

| Nửa thời gian (`N = 106` user) | Tổng điểm GPS | `dt` p50 (s) | Ngày đêm TB | Stays | DBSCAN Noise (%) | Home `predicted` | Office `predicted` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Nửa đầu (`early_half`)** | 9.643.915 | 3,5 | 16,28 | 4.781 | 30,54% | 25 (`23,6%`) | 13 (`12,3%`) |
| **Nửa sau (`late_half`)** | 13.632.617 | 2,0 | 24,56 | 5.198 | **35,65%** | 22 (`20,8%`) | **7 (`6,6%`)** |

- Ngay bên trong chính dataset lịch sử tĩnh (2007–2012), hành vi và điều kiện ghi GPS đã thay đổi tự
  nhiên (`PSI(dt) = 0,1085`, `PSI(gap) = 0,1805`, DBSCAN noise tăng `+5,1 pp` và Office `predicted`
  giảm từ `13 → 7` user dù tổng số điểm tăng).
- Trong production thực tế, hiện tượng đổi thiết bị, nâng cấp OS (thắt quyền vị trí nền ban đêm),
  đổi nơi làm việc/làm từ xa hoặc mùa vụ còn mạnh hơn nữa → **không thể đánh giá 1 lần offline rồi bỏ
  mặc không giám sát**.

---

## 3. Kiểm tra Báo giả (D0 · Control không drift · 500 lượt bootstrap)

Ta rút mẫu lặp (500 lượt) từ chính phân phối Reference 182 user (không thêm bất kỳ drift nào) ở 3 kích
thước cửa sổ giám sát **`N = 50`**, **`N = 100`** và **`N = 182`** user để đo **False Alarm Rate**:

| Luật cảnh báo thử nghiệm | False Alarm ở `N = 50` | False Alarm ở `N = 100` | False Alarm ở `N = 182` | Nhận xét chọn ngưỡng |
| --- | ---: | ---: | ---: | --- |
| `PSI(dt) > 0,25` | 3,6% | **0,0%** | **0,0%** | Rất ổn định ở mọi cỡ mẫu |
| `ΔGap(>5m) > +5 pp` | **0,0%** | **0,0%** | **0,0%** | 0% báo giả, bắt mạnh D1 (+13,5 pp) |
| `Night days` giảm `> 25%` | **16,6%** | 6,8% | **3,8%** | Cần cửa sổ `N ≥ 100` (hoặc ngưỡng Warning `-30%`) |
| `ΔDBSCAN noise > +8 pp` | **13,6%** | **3,6%** | **1,2%** | Cần `N ≥ 100` để báo giả < 5% |
| `ΔHome unknown > +8 pp` | **10,2%** | **2,4%** | **0,0%** | Cần `N ≥ 100` để báo giả < 5% (bắt tốt D2 `+11,5 pp`) |
| *Bất kỳ luật nào kích hoạt* | **37,6%** | 11,4% | **5,0%** | Không bật cảnh báo trên cửa sổ quá nhỏ (`N < 100`) |

![Tỷ lệ báo giả D0 theo cỡ mẫu](charts/06_d0_false_alarm_rates.png)

**Kết luận cho Runbook ([docs/cp3-runbook.md](../../docs/cp3-runbook.md)):**
- Đặt điều kiện **cỡ mẫu tối thiểu `N ≥ 100`** cho mọi cảnh báo tỷ lệ (tỷ lệ báo giả của `Home unknown` giảm từ `10,2% → 2,4%`, của `DBSCAN noise` giảm từ `13,6% → 3,6%`).
- Kết hợp kiểm tra chéo **Blue vs Green** và **3 tầng dữ liệu** trước khi quyết định hành động (xem sơ đồ Rollback vs Điều tra dữ liệu trong Runbook).
- Song song với phân tích offline 182 user trên, kịch bản live trên GKE đã chạy xác minh ngày
  **2026-11-29** ([scripts/setup_gcp_drift_alert.sh](../../scripts/setup_gcp_drift_alert.sh) +
  [scripts/trigger_gke_drift_demo.py](../../scripts/trigger_gke_drift_demo.py)) qua
  `POST /v1/locations/infer` lên `geolife-inference-cp3` (**0 byte ghi vào Cloud SQL**, dữ liệu gốc
  lưu tại `artifacts/cp3/drift/cloud_drift_demo_2026-11-29.json`):

| Pha thử live trên GKE (`/v1/locations/infer`) | Thành công | Home `predicted` / `unknown` | Office `predicted` | `zero_stays` | Lý do Home `unknown` |
| --- | ---: | ---: | ---: | ---: | --- |
| `baseline` (sạch, đủ đêm + giờ làm) | 10/10 | **10 / 0** | 10/10 | 0 | — |
| `d2_night_drop` (mất coverage đêm) | 7/7 | **0 / 7** | 7/7 | 0 | `insufficient_evidence` (7) |
| `d1_sparse` (sampling thưa) | 8/8 | **0 / 8** | 0/8 | **8** | `insufficient_evidence` (8) |

Tổng **15 lượt `home_status="unknown"`** và **8 lượt `stay_events=0`** được đẩy trực tiếp qua Cloud
Logging vào `geolife_cp3_home_unknown_count` và `geolife_cp3_zero_stays_count` (vượt ngưỡng `> 10`
trong 5 phút của Alert Policy **`GeoLife CP3 · Output Drift (Home Unknown Spike)`** trên Google
Cloud Monitoring Dashboard **`GeoLife CP3 · Data & Output Drift Monitor`**).
