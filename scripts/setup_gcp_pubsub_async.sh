#!/usr/bin/env bash
# Move the CP3 async gateway from an in-memory queue to Pub/Sub + Cloud SQL job store on GKE.
# Run in Cloud Shell from the repo root:
#   bash scripts/setup_gcp_pubsub_async.sh PROJECT_ID [--image REGION-docker.pkg.dev/PROJECT/REPO/geolife-inference@sha256:...]
# Without --image the script builds target `postgres` from this checkout and pushes it to Artifact Registry.
# Idempotent: rerunning keeps the topic/subscription, rotates the async DB password and redeploys.
set -euo pipefail

if (( $# != 1 && $# != 3 )) || { (( $# == 3 )) && [[ "$2" != --image ]]; }; then
  printf 'Usage: bash scripts/setup_gcp_pubsub_async.sh PROJECT_ID [--image IMAGE@sha256:DIGEST]\n' >&2
  exit 2
fi
project_id=$1
image=${3:-}
if [[ ! "$project_id" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]; then
  printf 'Invalid Google Cloud project ID: %s\n' "$project_id" >&2
  exit 2
fi

region=asia-southeast1
zone=asia-southeast1-b
cluster=geolife-cp2
instance=geolife-cp2-pg
database=geolife
namespace=geolife-knative
ksa=geolife-async
topic=geolife-async-jobs
subscription=geolife-async-jobs-worker
db_user=geolife_async
registry="$region-docker.pkg.dev/$project_id/geolife"
gcp=(gcloud --project="$project_id" --quiet)

step() { printf '\n==> %s\n' "$*"; }

step "Kết nối cụm GKE $cluster"
"${gcp[@]}" container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
kubectl get namespace "$namespace" >/dev/null

step "Bật Pub/Sub API, tạo topic và subscription"
"${gcp[@]}" services enable pubsub.googleapis.com
if ! "${gcp[@]}" pubsub topics describe "$topic" >/dev/null 2>&1; then
  "${gcp[@]}" pubsub topics create "$topic"
fi
if ! "${gcp[@]}" pubsub subscriptions describe "$subscription" >/dev/null 2>&1; then
  # 120 s ack deadline > 60 s upstream timeout; undelivered jobs older than 1 h are dropped.
  "${gcp[@]}" pubsub subscriptions create "$subscription" --topic="$topic" \
    --ack-deadline=120 --message-retention-duration=1h --expiration-period=never
fi

step "Cấp quyền Pub/Sub cho Kubernetes ServiceAccount $namespace/$ksa (Workload Identity)"
project_number=$("${gcp[@]}" projects describe "$project_id" --format='value(projectNumber)')
principal="principal://iam.googleapis.com/projects/$project_number/locations/global/workloadIdentityPools/$project_id.svc.id.goog/subject/ns/$namespace/sa/$ksa"
"${gcp[@]}" pubsub topics add-iam-policy-binding "$topic" \
  --member="$principal" --role=roles/pubsub.publisher --format=none
"${gcp[@]}" pubsub subscriptions add-iam-policy-binding "$subscription" \
  --member="$principal" --role=roles/pubsub.subscriber --format=none

step "Tạo/đổi mật khẩu user Cloud SQL $db_user và Secret geolife-async-postgres"
db_password=$(openssl rand -hex 24)
if "${gcp[@]}" sql users list --instance="$instance" --format='value(name)' | grep -Fxq "$db_user"; then
  "${gcp[@]}" sql users set-password "$db_user" --instance="$instance" --password="$db_password"
else
  "${gcp[@]}" sql users create "$db_user" --instance="$instance" --password="$db_password"
fi
private_ip=$("${gcp[@]}" sql instances describe "$instance" --format=json |
  python3 -c 'import json,sys; print(next(a["ipAddress"] for a in json.load(sys.stdin)["ipAddresses"] if a["type"] == "PRIVATE"))')
secret_file=$(mktemp)
chmod 600 "$secret_file"
trap 'rm -f "$secret_file"' EXIT
printf 'host=%s port=5432 dbname=%s user=%s password=%s sslmode=require connect_timeout=5' \
  "$private_ip" "$database" "$db_user" "$db_password" > "$secret_file"
kubectl -n "$namespace" create secret generic geolife-async-postgres --from-file=dsn="$secret_file" \
  --dry-run=client -o yaml | kubectl apply -f -
rm -f "$secret_file"
unset db_password

if [[ -z "$image" ]]; then
  step "Build image target postgres và đẩy lên $registry"
  "${gcp[@]}" auth configure-docker "$region-docker.pkg.dev"
  tag="$registry/geolife-inference:cp3-pubsub-$(date -u +%Y%m%d%H%M%S)"
  docker build --platform linux/amd64 --target postgres -t "$tag" .
  docker push "$tag"
  image=$(docker inspect --format='{{index .RepoDigests 0}}' "$tag")
fi
printf 'Image: %s\n' "$image"

step "Render và triển khai gateway + worker"
python3 -c 'import yaml' 2>/dev/null || pip3 install --user --quiet PyYAML
manifest=$(python3 scripts/render_gke_api.py --async-pubsub-image "$image" --project "$project_id")
printf '%s\n' "$manifest" | kubectl apply --dry-run=server -f -
printf '%s\n' "$manifest" | kubectl apply -f -
kubectl -n "$namespace" rollout status deployment/geolife-async --timeout=240s
kubectl -n "$namespace" rollout status deployment/geolife-async-worker --timeout=240s

step "Kiểm tra nhanh: gửi 1 việc cho user 117 qua gateway và chờ kết quả"
kubectl -n "$namespace" exec deploy/geolife-async -- /app/.venv/bin/python -c '
import json, time, urllib.request as u
op = u.build_opener(u.ProxyHandler({}))
req = u.Request("http://127.0.0.1:8080/v2/jobs/infer", data=b"{\"user_id\": \"117\"}",
                headers={"Content-Type": "application/json"})
job = json.load(op.open(req, timeout=15))
print("submit:", job["status"], "queue_depth:", job["queue_depth"])
for _ in range(300):
    time.sleep(0.2)
    st = json.load(op.open("http://127.0.0.1:8080/v2/jobs/" + job["job_id"], timeout=15))
    if st["status"] in ("succeeded", "failed"):
        print("job:", st["status"], "queue_wait_ms:", st["queue_wait_ms"], "processing_ms:", st["processing_ms"],
              "job_e2e_ms:", st["job_e2e_ms"], "model:", (st.get("result") or {}).get("model_version"))
        break
else:
    raise SystemExit("job did not finish in 60 s")
'
kubectl -n "$namespace" exec deploy/geolife-async -- /app/.venv/bin/python -c '
import json, urllib.request as u
print("health:", json.load(u.build_opener(u.ProxyHandler({})).open("http://127.0.0.1:8080/health", timeout=10)))
'
printf '\nXong. Chạy benchmark như CP3 (port-forward svc/geolife-async 18089:80) để so với bản hàng chờ trong RAM.\n'
