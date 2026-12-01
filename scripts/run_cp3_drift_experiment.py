"""Run the full 182-user CP3 Data Drift experiment (Reference, D0-D3, and Early-vs-Late split)."""
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from math import cos, pi, sqrt
from pathlib import Path
from time import monotonic

import numpy as np
import pandas as pd

from geolife_inference.clustering import group_locations
from geolife_inference.config import Config
from geolife_inference.features import cluster_features, observation_coverage
from geolife_inference.inference import infer_locations
from geolife_inference.stays import detect_stays


SEED = 20261128
METERS_PER_DEG_LAT = 111_320.0
CLEANED_PATH = Path("artifacts/preprocessing/cleaned_points.csv.gz")
OUT_DIR = Path("artifacts/cp3/drift")


def _user_seed(user_id: str, tag: str) -> int:
    digest = hashlib.sha256(f"{SEED}:{tag}:{user_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little") % (2**32 - 1)


def _recompute_segments(df: pd.DataFrame, max_gap_s: float = 300.0) -> tuple[pd.DataFrame, np.ndarray]:
    if df.empty:
        return df, np.array([], dtype=float)
    df = df.sort_values(["trajectory_id", "timestamp"], kind="stable").copy()
    ts_ns = df["timestamp"].astype("int64").to_numpy()
    traj = df["trajectory_id"].to_numpy()
    orig_seg = df["observation_segment"].to_numpy()

    same_traj = np.zeros(len(df), dtype=bool)
    same_traj[1:] = traj[1:] == traj[:-1]
    dt = np.full(len(df), np.nan, dtype=float)
    dt[1:] = np.where(same_traj[1:], (ts_ns[1:] - ts_ns[:-1]) / 1e9, np.nan)

    seg_break = np.zeros(len(df), dtype=bool)
    seg_break[1:] = (~same_traj[1:]) | (orig_seg[1:] != orig_seg[:-1]) | (dt[1:] > max_gap_s)
    df["observation_segment"] = np.cumsum(seg_break) + 1
    valid_dt = dt[np.isfinite(dt) & (dt > 0)]
    return df, valid_dt


def _transform_d1_sparse(df: pd.DataFrame, min_interval_s: float = 180.0) -> pd.DataFrame:
    """Battery-saver downsampling: keep fixes at least min_interval_s apart per trajectory."""
    if df.empty:
        return df
    df = df.sort_values(["trajectory_id", "timestamp"], kind="stable")
    ts_ns = df["timestamp"].astype("int64").to_numpy()
    traj = df["trajectory_id"].to_numpy()
    threshold_ns = int(min_interval_s * 1e9)
    keep = np.zeros(len(df), dtype=bool)
    last_traj = None
    last_ts = -1
    for i in range(len(df)):
        t = traj[i]
        ts = ts_ns[i]
        if t != last_traj or (ts - last_ts) >= threshold_ns:
            keep[i] = True
            last_traj = t
            last_ts = ts
    return df.iloc[keep].copy()


def _transform_d2_night_drop(df: pd.DataFrame, user_id: str, drop_prob: float = 0.70, tz: str = "Asia/Shanghai") -> pd.DataFrame:
    """Background-kill drift: drop 70% of night-window (22:00-06:00 local) trajectory-date blocks."""
    if df.empty:
        return df
    local_ts = df["timestamp"].dt.tz_convert(tz)
    hours = local_ts.dt.hour.to_numpy()
    is_night = (hours >= 22) | (hours < 6)
    if not np.any(is_night):
        return df.copy()
    night_dates = local_ts.dt.strftime("%Y-%m-%d").to_numpy()
    traj = df["trajectory_id"].to_numpy()
    keys = np.array([f"{t}|{d}" for t, d in zip(traj[is_night], night_dates[is_night])])
    unique_keys = np.unique(keys)
    rng = np.random.default_rng(_user_seed(user_id, "d2_night"))
    dropped_keys = set(unique_keys[rng.random(len(unique_keys)) < drop_prob])
    if not dropped_keys:
        return df.copy()
    keep = np.ones(len(df), dtype=bool)
    night_idx = np.flatnonzero(is_night)
    for pos, k in zip(night_idx, keys):
        if k in dropped_keys:
            keep[pos] = False
    return df.iloc[keep].copy()


def _transform_d3_noise(df: pd.DataFrame, user_id: str, rms_m: float = 35.0) -> pd.DataFrame:
    """Urban canyon GPS drift: add 2D isotropic Gaussian noise with radial RMS = rms_m."""
    if df.empty:
        return df
    out = df.copy()
    rng = np.random.default_rng(_user_seed(user_id, "d3_noise"))
    sigma_m = rms_m / sqrt(2.0)
    dn = rng.normal(0.0, sigma_m, size=len(out))
    de = rng.normal(0.0, sigma_m, size=len(out))
    lat = out["latitude"].to_numpy(dtype=float)
    lon = out["longitude"].to_numpy(dtype=float)
    cos_lat = np.clip(np.cos(np.deg2rad(lat)), 0.05, 1.0)
    out["latitude"] = np.clip(lat + dn / METERS_PER_DEG_LAT, -89.9999, 89.9999)
    out["longitude"] = ((lon + de / (METERS_PER_DEG_LAT * cos_lat) + 180.0) % 360.0) - 180.0
    return out


def _evaluate_one(df: pd.DataFrame, user_id: str, config: Config, model_version: str = "dbscan-v1") -> dict:
    clean, valid_dt = _recompute_segments(df, max_gap_s=config.max_gap_minutes * 60.0)
    if clean.empty:
        return {
            "user_id": user_id,
            "points": 0,
            "dt_median_s": None,
            "dt_p95_s": None,
            "gap_over_5m_rate": None,
            "observed_minutes": 0.0,
            "observed_days": 0,
            "night_observed_days": 0,
            "work_observed_days": 0,
            "stay_events": 0,
            "noise_stays": 0,
            "noise_proportion": None,
            "locations": 0,
            "home_status": "unknown",
            "home_reason": "insufficient_evidence",
            "home_score": None,
            "office_status": "unknown",
            "office_reason": "insufficient_evidence",
            "office_score": None,
        }
    stays, _ = detect_stays(clean, config)
    grouped = group_locations(stays, config, model_version)
    coverage = observation_coverage(clean, config)
    locations = cluster_features(grouped, coverage, config)
    pred = infer_locations(locations, coverage, config)
    n_stays = len(grouped)
    n_noise = int((grouped.cluster_id == -1).sum()) if n_stays else 0
    home = pred["home"]
    office = pred["office"]
    return {
        "user_id": user_id,
        "points": int(len(clean)),
        "dt_median_s": float(np.median(valid_dt)) if len(valid_dt) else None,
        "dt_p95_s": float(np.percentile(valid_dt, 95)) if len(valid_dt) else None,
        "gap_over_5m_rate": float(np.mean(valid_dt > 300.0)) if len(valid_dt) else None,
        "observed_minutes": float(coverage["observed_minutes"]),
        "observed_days": int(coverage["observed_days"]),
        "calendar_span_days": int(coverage["calendar_span_days"]),
        "night_observed_days": int(coverage["night_observed_days"]),
        "work_observed_days": int(coverage["work_observed_days"]),
        "stay_events": int(n_stays),
        "noise_stays": int(n_noise),
        "noise_proportion": float(n_noise / n_stays) if n_stays else None,
        "locations": int(len(locations)),
        "home_status": home["status"],
        "home_reason": home.get("reason") if home["status"] != "predicted" else None,
        "home_score": float(home["candidate"]["evidence_score"]) if home.get("candidate") else None,
        "office_status": office["status"],
        "office_reason": office.get("reason") if office["status"] != "predicted" else None,
        "office_score": float(office["candidate"]["evidence_score"]) if office.get("candidate") else None,
    }


def process_user_payload(args: tuple[str, pd.DataFrame]) -> dict:
    user_id, df = args
    config = Config()
    res = {"user_id": user_id}
    res["reference"] = _evaluate_one(df, user_id, config, "dbscan-v1")
    res["d1_sparse_180s"] = _evaluate_one(_transform_d1_sparse(df, 180.0), user_id, config, "dbscan-v1")
    res["d2_night_drop_70"] = _evaluate_one(_transform_d2_night_drop(df, user_id, 0.70, config.timezone), user_id, config, "dbscan-v1")
    res["d3_noise_35m"] = _evaluate_one(_transform_d3_noise(df, user_id, 35.0), user_id, config, "dbscan-v1")

    # Natural temporal split inside GeoLife for users spanning >= 28 calendar days & >= 14 observed days
    ref = res["reference"]
    if ref.get("calendar_span_days", 0) >= 28 and ref.get("observed_days", 0) >= 14:
        ts_min, ts_max = df["timestamp"].min(), df["timestamp"].max()
        mid = ts_min + (ts_max - ts_min) / 2
        res["temporal_early"] = _evaluate_one(df[df["timestamp"] < mid].copy(), user_id, config, "dbscan-v1")
        res["temporal_late"] = _evaluate_one(df[df["timestamp"] >= mid].copy(), user_id, config, "dbscan-v1")
    return res


def compute_psi(ref_vals: list[float], cur_vals: list[float], bins: int = 8) -> float | None:
    if len(ref_vals) < 10 or len(cur_vals) < 10:
        return None
    r = np.asarray(ref_vals, dtype=float)
    c = np.asarray(cur_vals, dtype=float)
    edges = np.unique(np.quantile(r, np.linspace(0.0, 1.0, bins + 1)))
    if len(edges) < 3:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf
    rc, _ = np.histogram(r, bins=edges)
    cc, _ = np.histogram(c, bins=edges)
    rp = np.clip(rc / rc.sum(), 1e-4, 1.0)
    cp = np.clip(cc / cc.sum(), 1e-4, 1.0)
    return float(np.sum((cp - rp) * np.log(cp / rp)))


def compute_ks(ref_vals: list[float], cur_vals: list[float]) -> float | None:
    if not ref_vals or not cur_vals:
        return None
    r = np.sort(np.asarray(ref_vals, dtype=float))
    c = np.sort(np.asarray(cur_vals, dtype=float))
    grid = np.sort(np.concatenate([r, c]))
    cdf_r = np.searchsorted(r, grid, side="right") / len(r)
    cdf_c = np.searchsorted(c, grid, side="right") / len(c)
    return float(np.max(np.abs(cdf_r - cdf_c)))


def summarize_scenario(rows: list[dict], ref_rows: list[dict]) -> dict:
    n = len(rows)
    total_points = sum(r["points"] for r in rows)
    total_stays = sum(r["stay_events"] for r in rows)
    total_noise = sum(r["noise_stays"] for r in rows)
    dt_meds = [r["dt_median_s"] for r in rows if r["dt_median_s"] is not None]
    ref_dt_meds = [r["dt_median_s"] for r in ref_rows if r["dt_median_s"] is not None]
    gap_rates = [r["gap_over_5m_rate"] for r in rows if r["gap_over_5m_rate"] is not None]
    ref_gap_rates = [r["gap_over_5m_rate"] for r in ref_rows if r["gap_over_5m_rate"] is not None]
    night_days = [r["night_observed_days"] for r in rows]
    ref_night_days = [r["night_observed_days"] for r in ref_rows]
    work_days = [r["work_observed_days"] for r in rows]

    home_pred = sum(1 for r in rows if r["home_status"] == "predicted")
    office_pred = sum(1 for r in rows if r["office_status"] == "predicted")
    home_unk_rate = (n - home_pred) / n
    office_unk_rate = (n - office_pred) / n

    def reason_counts(role: str) -> dict:
        counts: dict[str, int] = {}
        for r in rows:
            if r[f"{role}_status"] != "predicted":
                key = r[f"{role}_reason"] or "unknown"
                counts[key] = counts.get(key, 0) + 1
        return counts

    return {
        "users": n,
        "total_points": int(total_points),
        "total_stays": int(total_stays),
        "total_noise_stays": int(total_noise),
        "dbscan_noise_rate": round(total_noise / total_stays, 4) if total_stays else None,
        "dt_median_p50_s": round(float(np.median(dt_meds)), 2) if dt_meds else None,
        "dt_median_p95_s": round(float(np.percentile(dt_meds, 95)), 2) if dt_meds else None,
        "mean_gap_over_5m_rate": round(float(np.mean(gap_rates)), 4) if gap_rates else None,
        "mean_night_observed_days": round(float(np.mean(night_days)), 2),
        "mean_work_observed_days": round(float(np.mean(work_days)), 2),
        "home_predicted_users": int(home_pred),
        "home_predicted_rate": round(home_pred / n, 4),
        "home_unknown_rate": round(home_unk_rate, 4),
        "home_unknown_reasons": reason_counts("home"),
        "office_predicted_users": int(office_pred),
        "office_predicted_rate": round(office_pred / n, 4),
        "office_unknown_rate": round(office_unk_rate, 4),
        "office_unknown_reasons": reason_counts("office"),
        "drift_scores_vs_ref": {
            "psi_dt_median": round(compute_psi(ref_dt_meds, dt_meds), 4) if compute_psi(ref_dt_meds, dt_meds) is not None else None,
            "ks_dt_median": round(compute_ks(ref_dt_meds, dt_meds), 4) if compute_ks(ref_dt_meds, dt_meds) is not None else None,
            "psi_gap_rate": round(compute_psi(ref_gap_rates, gap_rates), 4) if compute_psi(ref_gap_rates, gap_rates) is not None else None,
            "ks_night_days": round(compute_ks(ref_night_days, night_days), 4) if compute_ks(ref_night_days, night_days) is not None else None,
        },
    }


def evaluate_d0_false_alarms(ref_rows: list[dict], trials: int = 500) -> dict:
    """Bootstrap D0 control (no drift) to measure false alarm rates across sample sizes."""
    rng = np.random.default_rng(SEED)
    n_ref = len(ref_rows)
    base_dt = [r["dt_median_s"] for r in ref_rows if r["dt_median_s"] is not None]
    base_gap = float(np.mean([r["gap_over_5m_rate"] for r in ref_rows if r["gap_over_5m_rate"] is not None]))
    base_night = float(np.mean([r["night_observed_days"] for r in ref_rows]))
    base_stays = sum(r["stay_events"] for r in ref_rows)
    base_noise_rate = sum(r["noise_stays"] for r in ref_rows) / base_stays
    base_home_unk = sum(1 for r in ref_rows if r["home_status"] != "predicted") / n_ref

    out = {}
    for sample_n in (50, 100, 182):
        alarms = {
            "psi_dt_gt_0_25": 0,
            "gap_rate_delta_gt_5pp": 0,
            "night_days_drop_gt_25pct": 0,
            "dbscan_noise_delta_gt_8pp": 0,
            "home_unknown_delta_gt_8pp": 0,
            "any_warning_rule": 0,
        }
        for _ in range(trials):
            idx = rng.integers(0, n_ref, size=sample_n)
            sample = [ref_rows[i] for i in idx]
            s_dt = [r["dt_median_s"] for r in sample if r["dt_median_s"] is not None]
            s_gap = float(np.mean([r["gap_over_5m_rate"] for r in sample if r["gap_over_5m_rate"] is not None]))
            s_night = float(np.mean([r["night_observed_days"] for r in sample]))
            s_stays = sum(r["stay_events"] for r in sample)
            s_noise = sum(r["noise_stays"] for r in sample) / s_stays if s_stays else 0.0
            s_home_unk = sum(1 for r in sample if r["home_status"] != "predicted") / sample_n

            psi_dt = compute_psi(base_dt, s_dt) or 0.0
            f1 = psi_dt > 0.25
            f2 = (s_gap - base_gap) > 0.05
            f3 = (base_night - s_night) / base_night > 0.25
            f4 = (s_noise - base_noise_rate) > 0.08
            f5 = (s_home_unk - base_home_unk) > 0.08
            alarms["psi_dt_gt_0_25"] += int(f1)
            alarms["gap_rate_delta_gt_5pp"] += int(f2)
            alarms["night_days_drop_gt_25pct"] += int(f3)
            alarms["dbscan_noise_delta_gt_8pp"] += int(f4)
            alarms["home_unknown_delta_gt_8pp"] += int(f5)
            alarms["any_warning_rule"] += int(f1 or f2 or f3 or f4 or f5)

        out[f"n_{sample_n}"] = {k: round(v / trials, 4) for k, v in alarms.items()}
    return out


def iter_users_from_cleaned_csv(path: Path):
    cols = ["user_id", "trajectory_id", "latitude", "longitude", "timestamp", "observation_segment"]
    dtypes = {"user_id": str, "trajectory_id": str, "latitude": float, "longitude": float, "observation_segment": int}
    current_user = None
    buffers: list[pd.DataFrame] = []
    for chunk in pd.read_csv(path, usecols=cols, dtype=dtypes, chunksize=300_000):
        chunk["timestamp"] = pd.to_datetime(chunk["timestamp"], format="ISO8601", utc=True)
        for uid, grp in chunk.groupby("user_id", sort=False):
            if current_user is None:
                current_user = uid
            if uid != current_user:
                yield current_user, pd.concat(buffers, ignore_index=True)
                buffers = [grp]
                current_user = uid
            else:
                buffers.append(grp)
    if current_user is not None and buffers:
        yield current_user, pd.concat(buffers, ignore_index=True)


def main() -> None:
    started = monotonic()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    all_results: list[dict] = []

    print(f"Streaming {CLEANED_PATH} across all 182 users...", flush=True)
    with ProcessPoolExecutor(max_workers=4) as pool:
        futures = []
        for uid, df in iter_users_from_cleaned_csv(CLEANED_PATH):
            futures.append(pool.submit(process_user_payload, (uid, df)))
            # Bound queued user frames in memory while keeping workers busy
            if len(futures) >= 12:
                all_results.append(futures.pop(0).result())
                if len(all_results) % 25 == 0:
                    print(f"  Processed {len(all_results)}/182 users ({monotonic() - started:.1f}s)", flush=True)
        for fut in futures:
            all_results.append(fut.result())
            if len(all_results) % 25 == 0:
                print(f"  Processed {len(all_results)}/182 users ({monotonic() - started:.1f}s)", flush=True)

    all_results.sort(key=lambda r: r["user_id"])
    ref_rows = [r["reference"] for r in all_results]
    scenarios = {}
    for key in ("reference", "d1_sparse_180s", "d2_night_drop_70", "d3_noise_35m"):
        scenarios[key] = summarize_scenario([r[key] for r in all_results], ref_rows)

    temporal_pairs = [r for r in all_results if "temporal_early" in r]
    early_rows = [r["temporal_early"] for r in temporal_pairs]
    late_rows = [r["temporal_late"] for r in temporal_pairs]
    temporal_split = {
        "eligible_users": len(temporal_pairs),
        "early_half": summarize_scenario(early_rows, early_rows),
        "late_half": summarize_scenario(late_rows, early_rows),
    }

    false_alarms = evaluate_d0_false_alarms(ref_rows, trials=500)

    payload = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(monotonic() - started, 1),
        "seed": SEED,
        "model_version": "dbscan-v1",
        "config_version": "baseline-v1",
        "users_processed": len(all_results),
        "scenarios": scenarios,
        "temporal_split_geolife": temporal_split,
        "d0_control_false_alarm_rates": false_alarms,
        "per_user": all_results,
    }
    out_file = OUT_DIR / "drift_results.json"
    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"DONE in {payload['elapsed_seconds']}s -> {out_file}", flush=True)
    for k, v in scenarios.items():
        print(
            f"  {k:18s}: pts={v['total_points']:>10,d} stays={v['total_stays']:>6,d} "
            f"noise={v['dbscan_noise_rate']} home_pred={v['home_predicted_users']:>2d} "
            f"(unk={v['home_unknown_rate']:.1%}) office_pred={v['office_predicted_users']:>2d} "
            f"(unk={v['office_unknown_rate']:.1%}) gap5m={v['mean_gap_over_5m_rate']} "
            f"night_d={v['mean_night_observed_days']} drift={v['drift_scores_vs_ref']}"
        )
    print("  D0 false alarm rates:", json.dumps(false_alarms))
    print("  Temporal split eligible users:", temporal_split["eligible_users"],
          "early home/office:", temporal_split["early_half"]["home_predicted_users"], "/", temporal_split["early_half"]["office_predicted_users"],
          "late home/office:", temporal_split["late_half"]["home_predicted_users"], "/", temporal_split["late_half"]["office_predicted_users"])


if __name__ == "__main__":
    main()
