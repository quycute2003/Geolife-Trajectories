"""Run the CP3 Sync vs Async serving benchmark matrix against GKE (stdlib-only for Cloud Shell)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import re
import socket
import subprocess
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


WORKLOADS = (
    {"name": "short", "user_id": "117", "points": 341, "requests": 20},
    {"name": "typical", "user_id": "101", "points": 13738, "requests": 20},
    {"name": "long", "user_id": "125", "points": 96522, "requests": 12},
    {"name": "precomputed", "user_id": "153", "points": 2156994, "requests": 20},
)
CONCURRENCIES = (1, 4, 8)
OPENER = build_opener(ProxyHandler({}))
PRIVATE_FIELDS = re.compile(r'"(?:latitude|longitude|lat|lon|user_id)"\s*:', re.IGNORECASE)


def percentile_nr(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(p * len(ordered)) - 1], 1)


def summarize(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "min_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "min_ms": round(min(values), 1),
        "p50_ms": percentile_nr(values, 0.50),
        "p95_ms": percentile_nr(values, 0.95),
        "max_ms": round(max(values), 1),
    }


def breakdown_at_p50(mode: str, samples: list[dict]) -> dict | None:
    if not samples:
        return None
    if mode == "sync":
        total_key, first_key, second_key = "client_e2e_ms", "db_ms", "pipeline_ms"
    else:
        total_key, first_key, second_key = "client_poll_e2e_ms", "queue_wait_ms", "processing_ms"
    ordered = sorted(samples, key=lambda sample: sample[total_key])
    sample = ordered[math.ceil(len(ordered) * 0.5) - 1]
    total, first, second = sample[total_key], sample.get(first_key), sample.get(second_key)
    if first is None or second is None or not all(math.isfinite(v) and v >= 0 for v in (total, first, second)):
        return None
    other = total - first - second
    if other < -0.1:
        return None
    # All inputs are rounded by their producers. Reconcile at most 0.1 ms of rounding.
    first = min(first, total)
    second = min(second, total - first)
    return {total_key: total, first_key: first, second_key: second, "other_ms": total - first - second}


def _float_header(headers, name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def http_json(url: str, *, payload=None, host_header=None, timeout_s: float = 30.0):
    req = Request(url)
    if host_header:
        req.add_header("Host", host_header)
    if payload is not None:
        req.data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    started = monotonic()
    try:
        resp = OPENER.open(req, timeout=timeout_s)
    except HTTPError as err:
        resp = err
    with resp:
        raw = resp.read()
        elapsed_ms = (monotonic() - started) * 1000.0
        headers = resp.headers
        body = json.loads(raw.decode("utf-8")) if raw else {}
        return resp.status, body, headers, elapsed_ms


def http_text(url: str, *, host_header=None, timeout_s: float = 15.0) -> str:
    req = Request(url)
    if host_header:
        req.add_header("Host", host_header)
    with OPENER.open(req, timeout=timeout_s) as resp:
        return resp.read().decode("utf-8", errors="replace")


def call_sync_once(sync_url: str, host_header: str, user_id: str, snapshot: str, timeout_s: float) -> dict:
    try:
        status, body, headers, client_ms = http_json(
            sync_url, payload={"user_id": user_id}, host_header=host_header, timeout_s=timeout_s
        )
        ok = status == 200 and body.get("data_snapshot_id") == snapshot
        server_ms = _float_header(headers, "X-GeoLife-Server-Ms")
        db_ms = _float_header(headers, "X-GeoLife-DB-Ms")
        pipe_ms = _float_header(headers, "X-GeoLife-Pipeline-Ms")
        overhead_ms = round(max(0.0, client_ms - server_ms), 1) if server_ms is not None else None
        return {
            "ok": ok,
            "status": status,
            "timeout": False,
            "over_10s": client_ms > 10000.0,
            "model": body.get("model_version"),
            "client_e2e_ms": round(client_ms, 1),
            "server_total_ms": server_ms,
            "db_ms": db_ms,
            "pipeline_ms": pipe_ms,
            "overhead_or_queue_ms": overhead_ms,
            "error": None if ok else f"HTTP {status} {body.get('error')}",
        }
    except (TimeoutError, socket.timeout) as err:
        return {"ok": False, "status": 0, "timeout": True, "over_10s": True, "error": f"timeout: {err}"}
    except URLError as err:
        is_to = isinstance(err.reason, (TimeoutError, socket.timeout))
        return {"ok": False, "status": 0, "timeout": is_to, "over_10s": is_to, "error": f"url_error: {err}"}
    except Exception as err:
        return {"ok": False, "status": 0, "timeout": False, "over_10s": False, "error": f"{type(err).__name__}: {err}"}


def call_async_once(
    async_base: str, user_id: str, snapshot: str, *, poll_interval_s: float, poll_timeout_s: float
) -> dict:
    submit_started = monotonic()
    try:
        status, accepted, _, submit_ms = http_json(
            f"{async_base}/v2/jobs/infer", payload={"user_id": user_id}, timeout_s=15.0
        )
    except Exception as err:
        return {"ok": False, "status": 0, "timeout": False, "queue_full": False, "error": f"submit_err: {err}"}

    if status == 503 and isinstance(accepted.get("error"), dict) and accepted["error"].get("code") == "queue_full":
        return {"ok": False, "status": 503, "timeout": False, "queue_full": True, "submit_ms": round(submit_ms, 1), "error": "queue_full"}
    if status != 202 or "job_id" not in accepted:
        return {"ok": False, "status": status, "timeout": False, "queue_full": False, "submit_ms": round(submit_ms, 1), "error": f"HTTP {status} {accepted}"}

    job_id = accepted["job_id"]
    deadline = monotonic() + poll_timeout_s
    polls = 0
    while monotonic() < deadline:
        sleep(poll_interval_s)
        polls += 1
        try:
            pst, job, _, _ = http_json(f"{async_base}/v2/jobs/{job_id}", timeout_s=15.0)
        except Exception as err:
            return {"ok": False, "status": 0, "timeout": False, "queue_full": False, "submit_ms": round(submit_ms, 1), "error": f"poll_err: {err}"}
        if pst != 200:
            return {"ok": False, "status": pst, "timeout": False, "queue_full": False, "submit_ms": round(submit_ms, 1), "error": f"poll HTTP {pst}"}
        if job.get("status") in ("succeeded", "failed"):
            poll_e2e_ms = (monotonic() - submit_started) * 1000.0
            res = job.get("result") or {}
            ok = job["status"] == "succeeded" and res.get("data_snapshot_id") == snapshot
            return {
                "ok": ok,
                "status": job.get("upstream_status") or 200,
                "timeout": False,
                "queue_full": False,
                "model": res.get("model_version"),
                "submit_ms": round(submit_ms, 1),
                "queue_wait_ms": job.get("queue_wait_ms"),
                "processing_ms": job.get("processing_ms"),
                "job_e2e_ms": job.get("job_e2e_ms"),
                "client_poll_e2e_ms": round(poll_e2e_ms, 1),
                "upstream_db_ms": job.get("upstream_db_ms"),
                "upstream_pipeline_ms": job.get("upstream_pipeline_ms"),
                "polls": polls,
                "error": None if ok else str(job.get("error")),
            }
    return {"ok": False, "status": 0, "timeout": True, "queue_full": False, "submit_ms": round(submit_ms, 1), "error": "poll_timeout"}


def run_cell(mode: str, workload: dict, concurrency: int, args) -> dict:
    n = args.requests_override or workload["requests"]
    user_id = workload["user_id"]
    sync_url = f"http://127.0.0.1:{args.sync_port}/v2/locations/infer"
    async_base = f"http://127.0.0.1:{args.async_port}"

    wall_start = monotonic()
    if mode == "sync":
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            results = list(pool.map(
                lambda _: call_sync_once(sync_url, args.sync_host, user_id, args.snapshot, args.sync_timeout),
                range(n),
            ))
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            results = list(pool.map(
                lambda _: call_async_once(
                    async_base, user_id, args.snapshot,
                    poll_interval_s=args.poll_interval, poll_timeout_s=args.poll_timeout,
                ),
                range(n),
            ))
    wall_s = monotonic() - wall_start

    ok_items = [r for r in results if r["ok"]]
    errors = [r for r in results if not r["ok"]]
    timeouts = sum(1 for r in results if r.get("timeout"))
    cell = {
        "mode": mode,
        "workload": workload["name"],
        "user_id": user_id,
        "points": workload["points"],
        "concurrency": concurrency,
        "requested": n,
        "success": len(ok_items),
        "errors": len(errors),
        "timeouts": timeouts,
        "wall_seconds": round(wall_s, 3),
        "throughput_rps": round(len(ok_items) / wall_s, 3) if wall_s > 0 else 0.0,
        "breakdown_p50": breakdown_at_p50(mode, ok_items),
        "first_error": errors[0].get("error") if errors else None,
    }
    if mode == "sync":
        cell["over_10s_count"] = sum(1 for r in ok_items if r.get("over_10s"))
        cell["client_e2e"] = summarize([r["client_e2e_ms"] for r in ok_items])
        cell["server_total"] = summarize([r["server_total_ms"] for r in ok_items if r.get("server_total_ms") is not None])
        cell["db_read"] = summarize([r["db_ms"] for r in ok_items if r.get("db_ms") is not None])
        cell["pipeline"] = summarize([r["pipeline_ms"] for r in ok_items if r.get("pipeline_ms") is not None])
        cell["overhead_or_queue"] = summarize([r["overhead_or_queue_ms"] for r in ok_items if r.get("overhead_or_queue_ms") is not None])
    else:
        cell["queue_full_503"] = sum(1 for r in results if r.get("queue_full"))
        cell["submit"] = summarize([r["submit_ms"] for r in ok_items if r.get("submit_ms") is not None])
        cell["queue_wait"] = summarize([r["queue_wait_ms"] for r in ok_items if r.get("queue_wait_ms") is not None])
        cell["processing"] = summarize([r["processing_ms"] for r in ok_items if r.get("processing_ms") is not None])
        cell["job_e2e"] = summarize([r["job_e2e_ms"] for r in ok_items if r.get("job_e2e_ms") is not None])
        cell["client_poll_e2e"] = summarize([r["client_poll_e2e_ms"] for r in ok_items if r.get("client_poll_e2e_ms") is not None])

    p95_ms = cell["client_e2e" if mode == "sync" else "client_poll_e2e"]["p95_ms"]
    extra = (
        f"submit_p95={cell['submit']['p95_ms']}ms qwait_p95={cell['queue_wait']['p95_ms']}ms proc_p95={cell['processing']['p95_ms']}ms"
        if mode == "async"
        else f"db_p50={cell['db_read']['p50_ms']}ms pipe_p50={cell['pipeline']['p50_ms']}ms ovh_p95={cell['overhead_or_queue']['p95_ms']}ms"
    )
    print(
        f"[{mode:5s}] {workload['name']:11s} C={concurrency} -> ok={cell['success']}/{n} "
        f"err={cell['errors']} to={timeouts} rps={cell['throughput_rps']:.2f} client_p95={p95_ms}ms ({extra})",
        flush=True,
    )
    return cell


def kubectl_text(namespace: str, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["kubectl", "-n", namespace, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout


def inspect_pod_logs_privacy(namespace: str) -> dict:
    checks = {}
    for label, selector in (
        ("sync", "serving.knative.dev/service=geolife-inference"),
        ("async", "app=geolife-async"),
    ):
        raw = kubectl_text(namespace, "logs", "-l", selector, "--tail=30", "--all-containers=false") or ""
        json_lines = []
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    json_lines.append(json.loads(line))
                except ValueError:
                    pass
        leaked = PRIVATE_FIELDS.search(raw) is not None
        checks[label] = {
            "structured_json_lines": len(json_lines),
            "privacy_clean": False if leaked else (True if json_lines else None),
        }
    return checks


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync-port", type=int, default=18088)
    parser.add_argument("--async-port", type=int, default=18089)
    parser.add_argument("--sync-host", default="geolife-inference.geolife-knative.svc.cluster.local")
    parser.add_argument("--namespace", default="geolife-knative")
    parser.add_argument("--snapshot", default="geolife-1.3-full-v1")
    parser.add_argument("--sync-timeout", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=0.2)
    parser.add_argument("--poll-timeout", type=float, default=90.0)
    parser.add_argument("--requests-override", type=int, help="Override request count per cell for quick smoke test")
    parser.add_argument("--output", default="/tmp/cp3_gke_benchmark.json")
    args = parser.parse_args()

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "sync_host": args.sync_host,
        "snapshot": args.snapshot,
        "config": {
            "sync_timeout_s": args.sync_timeout,
            "poll_interval_s": args.poll_interval,
            "poll_timeout_s": args.poll_timeout,
            "concurrencies": list(CONCURRENCIES),
        },
        "warmups": {"sync": {}, "async": {}},
        "cells": [],
    }

    sync_url = f"http://127.0.0.1:{args.sync_port}/v2/locations/infer"
    async_base = f"http://127.0.0.1:{args.async_port}"
    status, health, _, _ = http_json(f"{async_base}/health")
    if status != 200:
        parser.error("Async health check failed.")
    report["async_health"] = {key: health.get(key) for key in ("job_store", "workers", "max_queue_size")}
    report["async_image"] = kubectl_text(
        args.namespace, "get", "deployment/geolife-async", "-o", "jsonpath={.spec.template.spec.containers[0].image}",
    )
    report["sync_revision"] = kubectl_text(
        args.namespace, "get", "ksvc/geolife-inference", "-o", "jsonpath={.status.latestReadyRevisionName}",
    )

    print("=== Warm-up Sync & Async ===", flush=True)
    for w in WORKLOADS:
        ws = call_sync_once(sync_url, args.sync_host, w["user_id"], args.snapshot, timeout_s=60.0)
        report["warmups"]["sync"][w["name"]] = ws
        print(f"  warmup sync  {w['name']:11s}: ok={ws['ok']} ms={ws.get('client_e2e_ms')} model={ws.get('model')}", flush=True)
        wa = call_async_once(async_base, w["user_id"], args.snapshot, poll_interval_s=0.2, poll_timeout_s=90.0)
        report["warmups"]["async"][w["name"]] = wa
        print(f"  warmup async {w['name']:11s}: ok={wa['ok']} client_ms={wa.get('client_poll_e2e_ms')}ms", flush=True)

    print("=== Running Sync vs Async Benchmark Matrix ===", flush=True)
    for w in WORKLOADS:
        for c in CONCURRENCIES:
            report["cells"].append(run_cell("sync", w, c, args))
            report["cells"].append(run_cell("async", w, c, args))

    try:
        report["metrics_snapshot"] = {
            "sync": http_text(f"http://127.0.0.1:{args.sync_port}/metrics", host_header=args.sync_host),
            "async": http_text(f"http://127.0.0.1:{args.async_port}/metrics"),
        }
    except Exception as err:
        report["metrics_snapshot_error"] = str(err)

    report["log_privacy_check"] = inspect_pod_logs_privacy(args.namespace)

    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)

    compact = {k: v for k, v in report.items() if k != "metrics_snapshot"}
    compact["metrics_lines"] = {
        k: len(v.splitlines()) for k, v in report.get("metrics_snapshot", {}).items()
    }
    print("\n=== BEGIN_CP3_BENCHMARK_JSON ===")
    print(json.dumps(compact, indent=2))
    print("=== END_CP3_BENCHMARK_JSON ===")


if __name__ == "__main__":
    main()
