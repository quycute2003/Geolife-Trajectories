"""Send synthetic baseline vs drifted GPS payloads to GKE POST /v1/locations/infer (zero Cloud SQL writes)."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from math import cos, radians, sqrt
import random
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


OPENER = build_opener(ProxyHandler({}))
METERS_PER_DEG = 111_320.0


def build_synthetic_user_points(seed: int, *, mode: str) -> list[dict]:
    """Generate a 2-week GPS trace (Asia/Shanghai nights + weekday work) under clean or drifted conditions."""
    rng = random.Random(seed)
    points: list[dict] = []
    # Base coordinates in Beijing (Asia/Shanghai = UTC+8)
    home_lat, home_lon = 39.9000, 116.3000
    office_lat, office_lon = 39.9300, 116.3400
    # 2024-01-01 is Monday
    base_day = datetime(2024, 1, 1, tzinfo=timezone.utc)
    noise_rms = 3.0 if mode == "baseline" else (45.0 if mode == "d3_noise" else 3.0)
    sigma = noise_rms / sqrt(2.0)

    def add_visit(traj_id: str, start_utc: datetime, lat: float, lon: float, minutes: int, step_min: int):
        cos_lat = max(0.1, cos(radians(lat)))
        t = 0
        while t <= minutes:
            dn = rng.gauss(0.0, sigma)
            de = rng.gauss(0.0, sigma)
            ts = (start_utc + timedelta(minutes=t)).strftime("%Y-%m-%dT%H:%M:%SZ")
            points.append({
                "trajectory_id": traj_id,
                "latitude": round(lat + dn / METERS_PER_DEG, 6),
                "longitude": round(lon + de / (METERS_PER_DEG * cos_lat), 6),
                "timestamp": ts,
            })
            t += step_min

    # 6 days spanning 2 ISO weeks (Mon/Tue/Wed of week 1 and week 2)
    visit_days = [0, 1, 2, 7, 8, 9]
    for idx, day_offset in enumerate(visit_days):
        day = base_day + timedelta(days=day_offset)
        # Night visit: 23:00-00:30 Asia/Shanghai = 15:00-16:30 UTC
        if mode != "d2_night_drop" or idx == 0:
            step = 7 if mode == "d1_sparse" else 2
            add_visit(f"night_{idx}", day + timedelta(hours=15), home_lat, home_lon, 30, step)
        # Work visit: 10:00-11:30 Asia/Shanghai = 02:00-03:30 UTC
        step = 7 if mode == "d1_sparse" else 2
        add_visit(f"work_{idx}", day + timedelta(hours=2), office_lat, office_lon, 30, step)
    return points


def call_v1(port: int, host: str, user_id: str, points: list[dict]) -> tuple[int, dict]:
    req = Request(
        f"http://127.0.0.1:{port}/v1/locations/infer",
        data=json.dumps({"user_id": user_id, "points": points}).encode("utf-8"),
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("Host", host)
    try:
        resp = OPENER.open(req, timeout=30.0)
    except HTTPError as err:
        resp = err
    with resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18088)
    parser.add_argument("--host", default="geolife-inference.geolife-knative.svc.cluster.local")
    parser.add_argument("--baseline-count", type=int, default=10)
    parser.add_argument("--drift-count", type=int, default=15)
    args = parser.parse_args()

    phases = [
        ("baseline", args.baseline_count),
        ("d2_night_drop", args.drift_count // 2),
        ("d1_sparse", args.drift_count - args.drift_count // 2),
    ]
    summary = {}
    for phase, count in phases:
        home_pred = 0
        office_pred = 0
        zero_stays = 0
        reasons = {}
        ok = 0
        for i in range(count):
            pts = build_synthetic_user_points(20261128 + i * 31, mode=phase)
            st, body = call_v1(args.port, args.host, f"drift-sim-{phase}-{i:02d}", pts)
            if st == 200:
                ok += 1
                if body["home"]["status"] == "predicted":
                    home_pred += 1
                else:
                    r = body["home"].get("reason", "unknown")
                    reasons[r] = reasons.get(r, 0) + 1
                if body["office"]["status"] == "predicted":
                    office_pred += 1
                if body["diagnostics"]["stay_events"] == 0:
                    zero_stays += 1
        summary[phase] = {
            "sent": count,
            "ok": ok,
            "home_predicted": home_pred,
            "home_unknown": ok - home_pred,
            "office_predicted": office_pred,
            "zero_stays": zero_stays,
            "home_unknown_reasons": reasons,
        }
        print(f"[{phase:14s}] ok={ok}/{count} home_pred={home_pred} home_unk={ok - home_pred} office_pred={office_pred} zero_stays={zero_stays} reasons={reasons}", flush=True)

    print("\n=== BEGIN_CLOUD_DRIFT_DEMO_JSON ===")
    print(json.dumps(summary, indent=2))
    print("=== END_CLOUD_DRIFT_DEMO_JSON ===")


if __name__ == "__main__":
    main()
