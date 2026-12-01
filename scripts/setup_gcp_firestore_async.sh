#!/usr/bin/env bash
# Run in Cloud Shell from the extracted CP3 source directory.
set -euo pipefail
export PYTHONIOENCODING=utf-8

if (( $# != 1 && $# != 3 )) || { (( $# == 3 )) && [[ "$2" != --image ]]; }; then
  printf 'Usage: bash scripts/setup_gcp_firestore_async.sh PROJECT_ID [--image IMAGE@sha256:DIGEST]\n' >&2
  exit 2
fi

project_id=$1
image=${3:-}
if [[ ! "$project_id" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || { (( $# == 3 )) && [[ -z "$image" ]]; }; then
  printf 'Provide a valid Google Cloud project ID and a digest if using --image.\n' >&2
  exit 2
fi

region=asia-southeast1
zone=asia-southeast1-b
cluster=geolife-cp2
namespace=geolife-knative
ksa=geolife-async
repository="$region-docker.pkg.dev/$project_id/geolife/geolife-inference"
gcp=(gcloud --project="$project_id" --quiet)

step() { printf '\n==> %s\n' "$*"; }
stop() { printf '%s\n' "$*" >&2; exit 1; }

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$repo_root"
renderer=(python3)
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
if ! python3 -c 'import yaml' 2>/dev/null; then
  python3 -m venv "$work_dir/render-env"
  renderer=("$work_dir/render-env/bin/python")
  "${renderer[@]}" -m pip install --quiet PyYAML==6.0.3
fi
if [[ -n "$image" ]]; then
  "${renderer[@]}" scripts/render_gke_api.py --async-image "$image" --project "$project_id" > "$work_dir/async.yaml"
fi

step "Kiểm tra cụm GKE và Workload Identity"
"${gcp[@]}" container clusters describe "$cluster" --zone="$zone" --format=json |
  python3 -c '
import json, sys
cluster = json.load(sys.stdin)
pool = cluster.get("workloadIdentityConfig", {}).get("workloadPool")
enabled = any(
    node_pool.get("config", {}).get("workloadMetadataConfig", {}).get("mode") == "GKE_METADATA"
    for node_pool in cluster.get("nodePools", [])
)
if pool != sys.argv[1] + ".svc.id.goog" or not enabled:
    raise SystemExit("Cụm hoặc nhóm máy GKE chưa có cấu hình Workload Identity cần thiết.")
' "$project_id"
"${gcp[@]}" container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
kube=(kubectl --context="gke_${project_id}_${zone}_${cluster}" -n "$namespace")
"${kube[@]}" get namespace "$namespace" >/dev/null

step "Kiểm tra cơ sở dữ liệu Firestore"
"${gcp[@]}" services enable firestore.googleapis.com
database=$( "${gcp[@]}" firestore databases list --format=json | python3 -c '
import json, sys
databases = json.load(sys.stdin)
for db in databases:
    if db["name"].endswith("/databases/(default)"):
        print(db.get("type"), db.get("locationId"))
        break
' )
if [[ -z "$database" ]]; then
  "${gcp[@]}" firestore databases create --database='(default)' --type=firestore-native --location="$region"
elif [[ "$database" != "FIRESTORE_NATIVE $region" ]]; then
  stop "Firestore (default) đang ở $database. Cần FIRESTORE_NATIVE $region."
fi

step "Cấp quyền cho tài khoản Kubernetes $ksa"
project_number=$("${gcp[@]}" projects describe "$project_id" --format='value(projectNumber)')
[[ "$project_number" =~ ^[0-9]+$ ]] || stop 'Không đọc được số dự án.'
principal="principal://iam.googleapis.com/projects/$project_number/locations/global/workloadIdentityPools/$project_id.svc.id.goog/subject/ns/$namespace/sa/$ksa"
"${gcp[@]}" projects add-iam-policy-binding "$project_id" \
  --member="$principal" --role=roles/datastore.user --condition=None --format=none

if [[ -z "$image" ]]; then
  step "Build image postgres bằng Cloud Build"
  tag="$repository:cp3-firestore-$(date -u +%Y%m%d%H%M%S)"
  digest=$("${gcp[@]}" builds submit . --config=infra/cloudbuild-postgres.yaml \
    --substitutions="_IMAGE=$tag" --suppress-logs --format='value(results.images[0].digest)')
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || stop "Không đọc được digest của $tag."
  image="$repository@$digest"
  "${renderer[@]}" scripts/render_gke_api.py --async-image "$image" --project "$project_id" > "$work_dir/async.yaml"
fi

step "Triển khai image $image"
previous=$("${kube[@]}" get deploy/geolife-async --ignore-not-found \
  -o 'jsonpath={.metadata.annotations.deployment\.kubernetes\.io/revision}')
if [[ -n "$previous" ]]; then
  printf 'Phiên bản trước: %s. Có thể quay lại bằng kubectl -n %s rollout undo deployment/geolife-async --to-revision=%s\n' \
    "$previous" "$namespace" "$previous"
fi
"${kube[@]}" apply --dry-run=server -f "$work_dir/async.yaml"
"${kube[@]}" apply -f "$work_dir/async.yaml"
"${kube[@]}" rollout status deployment/geolife-async --timeout=240s
step "Kiểm tra hàng chờ, Firestore và một kết quả Async"
"${kube[@]}" exec -i deploy/geolife-async -- /app/.venv/bin/python - <<'PY'
import json
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

base = "http://127.0.0.1:8080"
client = build_opener(ProxyHandler({}))

def request(path, data=None):
    req = Request(base + path, data=data, headers={"Content-Type": "application/json"})
    with client.open(req, timeout=15) as response:
        return response.status, json.load(response)

try:
    _, health = request("/health")
    if (health.get("job_store"), health.get("workers"), health.get("max_queue_size")) != ("firestore", 2, 64):
        raise SystemExit("Cổng Async có cấu hình khác với kế hoạch đo.")
    print("Kho: Firestore | Bộ xử lý: 2 | Hàng chờ: 64")

    deadline = monotonic() + 60
    while True:
        try:
            status, accepted = request("/v2/jobs/infer", b'{"user_id":"117"}')
            break
        except HTTPError as error:
            if error.code != 503 or monotonic() >= deadline:
                raise
            sleep(2)
    if status != 202 or not accepted.get("job_id"):
        raise SystemExit("Cổng Async không trả mã việc.")

    deadline = monotonic() + 90
    while monotonic() < deadline:
        sleep(0.2)
        try:
            _, job = request("/v2/jobs/" + accepted["job_id"])
        except HTTPError as error:
            if error.code != 503:
                raise
            continue
        if job["status"] == "failed":
            raise SystemExit("Việc chạy thử báo failed. Kiểm tra log của cổng Async.")
        if job["status"] == "succeeded":
            if (job.get("result") or {}).get("data_snapshot_id") != "geolife-1.3-full-v1":
                raise SystemExit("Kết quả chạy thử dùng bộ dữ liệu khác với mốc so sánh.")
            print("Việc chạy thử đã lưu kết quả vào Firestore.")
            break
    else:
        raise SystemExit("Quá hạn khi chờ kết quả chạy thử.")
except HTTPError as error:
    raise SystemExit(f"Chạy thử gặp HTTP {error.code}.") from None
PY
