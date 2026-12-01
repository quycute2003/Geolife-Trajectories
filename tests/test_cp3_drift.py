"""Unit tests for CP3 Tuần 6 drift transformations, PSI/KS calculations, and Cloud Drift demo payloads."""
from datetime import datetime, timedelta, timezone

import pandas as pd

from scripts.run_cp3_drift_experiment import (
    _recompute_segments,
    _transform_d1_sparse,
    _transform_d2_night_drop,
    _transform_d3_noise,
    compute_ks,
    compute_psi,
)
from scripts.trigger_gke_drift_demo import build_synthetic_user_points


def _make_clean_df(minutes, *, lat=39.9, lon=116.3, start_utc=None):
    start = start_utc or datetime(2024, 1, 1, 15, 0, tzinfo=timezone.utc)  # 23:00 Asia/Shanghai (night)
    return pd.DataFrame({
        "user_id": ["001"] * len(minutes),
        "trajectory_id": ["t1"] * len(minutes),
        "latitude": [lat] * len(minutes),
        "longitude": [lon] * len(minutes),
        "timestamp": [start + timedelta(minutes=m) for m in minutes],
        "observation_segment": [1] * len(minutes),
    })


def test_d1_sparse_downsamples_and_recomputes_segments():
    df = _make_clean_df([0, 1, 2, 3, 4, 5, 6, 12, 13])
    sparse = _transform_d1_sparse(df, min_interval_s=180.0)
    # Expect fixes kept at minutes 0, 3, 6, 12 (gap 6 -> 12 is 6 min > 5 min -> new segment)
    assert len(sparse) == 4
    recomp, valid_dt = _recompute_segments(sparse, max_gap_s=300.0)
    assert recomp["observation_segment"].tolist() == [1, 1, 1, 2]
    assert list(valid_dt) == [180.0, 180.0, 360.0]


def test_d2_night_drop_removes_night_only_and_preserves_daytime():
    night_df = _make_clean_df([0, 5, 10], start_utc=datetime(2024, 1, 1, 15, 0, tzinfo=timezone.utc))  # 23:00 Shanghai
    day_df = _make_clean_df([0, 5, 10], start_utc=datetime(2024, 1, 1, 2, 0, tzinfo=timezone.utc))   # 10:00 Shanghai
    day_df["trajectory_id"] = "t_day"
    combined = pd.concat([night_df, day_df], ignore_index=True)
    dropped = _transform_d2_night_drop(combined, "001", drop_prob=1.0, tz="Asia/Shanghai")
    assert set(dropped["trajectory_id"]) == {"t_day"}
    assert len(dropped) == 3


def test_d3_noise_is_deterministic_and_preserves_timestamps():
    df = _make_clean_df(list(range(200)))
    noisy1 = _transform_d3_noise(df, "001", rms_m=35.0)
    noisy2 = _transform_d3_noise(df, "001", rms_m=35.0)
    assert noisy1["latitude"].tolist() == noisy2["latitude"].tolist()
    assert noisy1["timestamp"].tolist() == df["timestamp"].tolist()
    assert not (noisy1["latitude"] == df["latitude"]).all()


def test_psi_ks_and_cloud_drift_payload_builder():
    base = [float(i) for i in range(1, 101)]
    shifted = [float(i + 50) for i in range(1, 101)]
    assert compute_psi(base, base) == 0.0
    assert compute_ks(base, base) == 0.0
    assert compute_psi(base, shifted) > 0.5
    assert compute_ks(base, shifted) == 0.5

    b_pts = build_synthetic_user_points(42, mode="baseline")
    d2_pts = build_synthetic_user_points(42, mode="d2_night_drop")
    d1_pts = build_synthetic_user_points(42, mode="d1_sparse")
    assert len(b_pts) > len(d2_pts) > len(d1_pts) > 0
