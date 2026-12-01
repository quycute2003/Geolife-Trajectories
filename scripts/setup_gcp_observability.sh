#!/usr/bin/env bash
# Configure Google Cloud Logging log-based metrics, Cloud Monitoring Dashboard,
# and Alerting Policies for the GeoLife CP3 deployment on GKE (geolife-cp2).
set -euo pipefail

PROJECT_ID="${1:-$(gcloud config get-value project 2>/dev/null)}"
if [[ -z "$PROJECT_ID" ]]; then
  echo "Usage: bash scripts/setup_gcp_observability.sh [PROJECT_ID]" >&2
  exit 2
fi

CLUSTER_NAME="${CLUSTER_NAME:-geolife-cp2}"
NAMESPACE="${NAMESPACE:-geolife-knative}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

BASE_FILTER="resource.type=\"k8s_container\" AND resource.labels.cluster_name=\"${CLUSTER_NAME}\" AND resource.labels.namespace_name=\"${NAMESPACE}\" AND (jsonPayload.event=\"inference_request\" OR jsonPayload.event=\"async_job_completed\")"

upsert_log_metric() {
  local name="$1"
  local cfg="$2"
  if gcloud logging metrics describe "$name" --project="$PROJECT_ID" >/dev/null 2>&1; then
    gcloud logging metrics update "$name" --project="$PROJECT_ID" --config-from-file="$cfg" --quiet
  else
    gcloud logging metrics create "$name" --project="$PROJECT_ID" --config-from-file="$cfg" --quiet
  fi
}

echo "[1/3] Creating/updating Cloud Logging log-based metrics in project ${PROJECT_ID}..."

cat <<EOF > "${TMP_DIR}/metric_requests.yaml"
name: geolife_cp3_request_count
description: "GeoLife CP3 inference requests and async jobs by serving mode, model, status, and role outcomes"
filter: '${BASE_FILTER}'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
    - key: serving_mode
      valueType: STRING
    - key: model_version
      valueType: STRING
    - key: http_status
      valueType: INT64
    - key: home_status
      valueType: STRING
    - key: office_status
      valueType: STRING
labelExtractors:
  serving_mode: 'EXTRACT(jsonPayload.serving_mode)'
  model_version: 'EXTRACT(jsonPayload.model_version)'
  http_status: 'EXTRACT(jsonPayload.http_status)'
  home_status: 'EXTRACT(jsonPayload.home_status)'
  office_status: 'EXTRACT(jsonPayload.office_status)'
EOF
upsert_log_metric "geolife_cp3_request_count" "${TMP_DIR}/metric_requests.yaml"

cat <<EOF > "${TMP_DIR}/metric_duration.yaml"
name: geolife_cp3_duration_ms
description: "GeoLife CP3 end-to-end service latency distribution (ms) extracted from structured JSON logs"
filter: '${BASE_FILTER} AND jsonPayload.duration_ms>=0'
valueExtractor: 'EXTRACT(jsonPayload.duration_ms)'
metricDescriptor:
  metricKind: DELTA
  valueType: DISTRIBUTION
  unit: ms
  labels:
    - key: serving_mode
      valueType: STRING
    - key: model_version
      valueType: STRING
labelExtractors:
  serving_mode: 'EXTRACT(jsonPayload.serving_mode)'
  model_version: 'EXTRACT(jsonPayload.model_version)'
bucketOptions:
  exponentialBuckets:
    numFiniteBuckets: 20
    growthFactor: 1.5
    scale: 10.0
EOF
upsert_log_metric "geolife_cp3_duration_ms" "${TMP_DIR}/metric_duration.yaml"

cat <<EOF > "${TMP_DIR}/metric_queue_wait.yaml"
name: geolife_cp3_queue_wait_ms
description: "GeoLife CP3 async queue wait time distribution (ms)"
filter: 'resource.type="k8s_container" AND resource.labels.cluster_name="${CLUSTER_NAME}" AND resource.labels.namespace_name="${NAMESPACE}" AND jsonPayload.event="async_job_completed" AND jsonPayload.queue_wait_ms>=0'
valueExtractor: 'EXTRACT(jsonPayload.queue_wait_ms)'
metricDescriptor:
  metricKind: DELTA
  valueType: DISTRIBUTION
  unit: ms
  labels:
    - key: model_version
      valueType: STRING
labelExtractors:
  model_version: 'EXTRACT(jsonPayload.model_version)'
bucketOptions:
  exponentialBuckets:
    numFiniteBuckets: 20
    growthFactor: 1.5
    scale: 5.0
EOF
upsert_log_metric "geolife_cp3_queue_wait_ms" "${TMP_DIR}/metric_queue_wait.yaml"

cat <<EOF > "${TMP_DIR}/metric_errors.yaml"
name: geolife_cp3_error_count
description: "GeoLife CP3 5xx inference or worker errors"
filter: '${BASE_FILTER} AND jsonPayload.http_status>=500'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
    - key: serving_mode
      valueType: STRING
    - key: model_version
      valueType: STRING
labelExtractors:
  serving_mode: 'EXTRACT(jsonPayload.serving_mode)'
  model_version: 'EXTRACT(jsonPayload.model_version)'
EOF
upsert_log_metric "geolife_cp3_error_count" "${TMP_DIR}/metric_errors.yaml"

echo "[2/3] Creating Cloud Monitoring Dashboard (if not already present)..."
DASHBOARD_TITLE="GeoLife CP3 · GKE Serving & Observability"
EXISTING_DASH="$(gcloud monitoring dashboards list --project="$PROJECT_ID" --filter="displayName=\"${DASHBOARD_TITLE}\"" --format='value(name)' 2>/dev/null || true)"

cat <<EOF > "${TMP_DIR}/dashboard.json"
{
  "displayName": "${DASHBOARD_TITLE}",
  "gridLayout": {
    "columns": "2",
    "widgets": [
      {
        "title": "Inference Requests / min (Sync vs Async)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_request_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_RATE",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.serving_mode", "metric.label.model_version"]
                  }
                }
              },
              "plotType": "LINE"
            }
          ]
        }
      },
      {
        "title": "Service Latency p95 (ms)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_duration_ms\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_PERCENTILE_95",
                    "crossSeriesReducer": "REDUCE_NONE"
                  }
                }
              },
              "plotType": "LINE"
            }
          ]
        }
      },
      {
        "title": "Async Queue Wait p95 (ms)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_queue_wait_ms\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_PERCENTILE_95",
                    "crossSeriesReducer": "REDUCE_NONE"
                  }
                }
              },
              "plotType": "LINE"
            }
          ]
        }
      },
      {
        "title": "Server 5xx Error Count",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_error_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_SUM",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.serving_mode", "metric.label.model_version"]
                  }
                }
              },
              "plotType": "STACKED_BAR"
            }
          ]
        }
      },
      {
        "title": "GKE Container CPU Usage (geolife-knative)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"kubernetes.io/container/cpu/core_usage_time\" resource.type=\"k8s_container\" resource.label.namespace_name=\"${NAMESPACE}\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_RATE",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["resource.label.container_name"]
                  }
                }
              },
              "plotType": "LINE"
            }
          ]
        }
      },
      {
        "title": "GKE Container Memory Used (bytes, geolife-knative)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"kubernetes.io/container/memory/used_bytes\" resource.type=\"k8s_container\" resource.label.namespace_name=\"${NAMESPACE}\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_MEAN",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["resource.label.container_name"]
                  }
                }
              },
              "plotType": "LINE"
            }
          ]
        }
      }
    ]
  }
}
EOF

if [[ -n "$EXISTING_DASH" ]]; then
  echo "Dashboard already exists: ${EXISTING_DASH}"
else
  gcloud monitoring dashboards create --project="$PROJECT_ID" --config-from-file="${TMP_DIR}/dashboard.json" --quiet
fi

echo "[3/3] Creating Cloud Monitoring Alerting Policies (if not already present)..."

create_alert_if_missing() {
  local title="$1"
  local file="$2"
  local existing
  existing="$(gcloud monitoring policies list --project="$PROJECT_ID" --filter="displayName=\"${title}\"" --format='value(name)' 2>/dev/null || true)"
  if [[ -n "$existing" ]]; then
    echo "Alert policy already exists: ${title}"
  else
    gcloud monitoring policies create --project="$PROJECT_ID" --policy-from-file="$file" --quiet
  fi
}

cat <<EOF > "${TMP_DIR}/alert_latency.json"
{
  "displayName": "GeoLife CP3 · High Inference Latency (p95 > 5000 ms)",
  "documentation": {
    "content": "Service p95 latency exceeded 5000 ms for 5 minutes. Check Cloud Logging jsonPayload.db_ms vs jsonPayload.pipeline_ms vs queue_wait_ms and inspect Cloud SQL CPU before rolling back.",
    "mimeType": "text/markdown"
  },
  "combiner": "OR",
  "conditions": [
    {
      "displayName": "geolife_cp3_duration_ms p95 > 5000 ms",
      "conditionThreshold": {
        "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_duration_ms\" AND resource.type=\"k8s_container\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "perSeriesAligner": "ALIGN_PERCENTILE_95"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 5000,
        "duration": "0s",
        "trigger": {"count": 1}
      }
    }
  ],
  "enabled": true
}
EOF
create_alert_if_missing "GeoLife CP3 · High Inference Latency (p95 > 5000 ms)" "${TMP_DIR}/alert_latency.json"

cat <<EOF > "${TMP_DIR}/alert_errors.json"
{
  "displayName": "GeoLife CP3 · Server 5xx Errors Detected",
  "documentation": {
    "content": "One or more 5xx responses occurred in geolife-knative. Inspect Cloud Logging severity=ERROR and jsonPayload.error_code. If isolated to the canary/new Revision, run knative_rollout.py rollback.",
    "mimeType": "text/markdown"
  },
  "combiner": "OR",
  "conditions": [
    {
      "displayName": "geolife_cp3_error_count > 0",
      "conditionThreshold": {
        "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_error_count\" AND resource.type=\"k8s_container\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "perSeriesAligner": "ALIGN_SUM",
            "crossSeriesReducer": "REDUCE_SUM"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 0,
        "duration": "0s",
        "trigger": {"count": 1}
      }
    }
  ],
  "enabled": true
}
EOF
create_alert_if_missing "GeoLife CP3 · Server 5xx Errors Detected" "${TMP_DIR}/alert_errors.json"

echo "Done! Open Google Cloud Console -> Logging (Logs Explorer) & Monitoring (Dashboards / Alerting)."
