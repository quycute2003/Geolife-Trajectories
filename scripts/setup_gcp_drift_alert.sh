#!/usr/bin/env bash
# Add Drift & Output-Quality Log-based Metrics, Dashboard, and Alerting Policy on GCP Cloud Monitoring.
set -euo pipefail

PROJECT_ID="${1:-$(gcloud config get-value project 2>/dev/null)}"
if [[ -z "$PROJECT_ID" ]]; then
  echo "Usage: bash scripts/setup_gcp_drift_alert.sh [PROJECT_ID]" >&2
  exit 2
fi

CLUSTER_NAME="${CLUSTER_NAME:-geolife-cp2}"
NAMESPACE="${NAMESPACE:-geolife-knative}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

BASE_FILTER="resource.type=\"k8s_container\" AND resource.labels.cluster_name=\"${CLUSTER_NAME}\" AND resource.labels.namespace_name=\"${NAMESPACE}\" AND jsonPayload.event=\"inference_request\""

upsert_log_metric() {
  local name="$1"
  local cfg="$2"
  if gcloud logging metrics describe "$name" --project="$PROJECT_ID" >/dev/null 2>&1; then
    gcloud logging metrics update "$name" --project="$PROJECT_ID" --config-from-file="$cfg" --quiet
  else
    gcloud logging metrics create "$name" --project="$PROJECT_ID" --config-from-file="$cfg" --quiet
  fi
}

echo "[1/3] Creating/updating Drift log-based metrics in project ${PROJECT_ID}..."

cat <<EOF > "${TMP_DIR}/metric_home_unknown.yaml"
name: geolife_cp3_home_unknown_count
description: "GeoLife CP3 inference responses where Home role is unknown (grouped by reason)"
filter: '${BASE_FILTER} AND jsonPayload.http_status=200 AND jsonPayload.home_status="unknown"'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
    - key: model_version
      valueType: STRING
    - key: reason
      valueType: STRING
labelExtractors:
  model_version: 'EXTRACT(jsonPayload.model_version)'
  reason: 'EXTRACT(jsonPayload.home_unknown_reason)'
EOF
upsert_log_metric "geolife_cp3_home_unknown_count" "${TMP_DIR}/metric_home_unknown.yaml"

cat <<EOF > "${TMP_DIR}/metric_zero_stays.yaml"
name: geolife_cp3_zero_stays_count
description: "GeoLife CP3 inference responses detecting zero stay events (input sparsity or GPS noise indicator)"
filter: '${BASE_FILTER} AND jsonPayload.http_status=200 AND jsonPayload.stay_events=0'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
    - key: model_version
      valueType: STRING
labelExtractors:
  model_version: 'EXTRACT(jsonPayload.model_version)'
EOF
upsert_log_metric "geolife_cp3_zero_stays_count" "${TMP_DIR}/metric_zero_stays.yaml"

echo "[2/3] Creating Cloud Monitoring Drift Dashboard (if not already present)..."
DASH_TITLE="GeoLife CP3 · Data & Output Drift Monitor"
EXISTING_DASH="$(gcloud monitoring dashboards list --project="$PROJECT_ID" --filter="displayName=\"${DASH_TITLE}\"" --format='value(name)' 2>/dev/null || true)"

cat <<EOF > "${TMP_DIR}/drift_dashboard.json"
{
  "displayName": "${DASH_TITLE}",
  "gridLayout": {
    "columns": "2",
    "widgets": [
      {
        "title": "Home Unknown Count by Reason (Output Drift Signal)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_home_unknown_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_SUM",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.reason", "metric.label.model_version"]
                  }
                }
              },
              "plotType": "STACKED_BAR"
            }
          ]
        }
      },
      {
        "title": "Zero-Stay Responses / min (Input Sparsity / Noise Signal)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_zero_stays_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_SUM",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.model_version"]
                  }
                }
              },
              "plotType": "STACKED_BAR"
            }
          ]
        }
      },
      {
        "title": "All Requests by Home Status (predicted vs unknown)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_request_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_SUM",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.home_status", "metric.label.model_version"]
                  }
                }
              },
              "plotType": "STACKED_AREA"
            }
          ]
        }
      },
      {
        "title": "All Requests by Office Status (predicted vs unknown)",
        "xyChart": {
          "dataSets": [
            {
              "timeSeriesQuery": {
                "timeSeriesFilter": {
                  "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_request_count\" resource.type=\"k8s_container\"",
                  "aggregation": {
                    "alignmentPeriod": "60s",
                    "perSeriesAligner": "ALIGN_SUM",
                    "crossSeriesReducer": "REDUCE_SUM",
                    "groupByFields": ["metric.label.office_status", "metric.label.model_version"]
                  }
                }
              },
              "plotType": "STACKED_AREA"
            }
          ]
        }
      }
    ]
  }
}
EOF

if [[ -n "$EXISTING_DASH" ]]; then
  echo "Drift dashboard already exists: ${EXISTING_DASH}"
else
  gcloud monitoring dashboards create --project="$PROJECT_ID" --config-from-file="${TMP_DIR}/drift_dashboard.json" --quiet
fi

echo "[3/3] Creating Drift Alerting Policy (if not already present)..."
ALERT_TITLE="GeoLife CP3 · Output Drift (Home Unknown Spike)"
EXISTING_ALERT="$(gcloud monitoring policies list --project="$PROJECT_ID" --filter="displayName=\"${ALERT_TITLE}\"" --format='value(name)' 2>/dev/null || true)"

cat <<EOF > "${TMP_DIR}/alert_drift.json"
{
  "displayName": "${ALERT_TITLE}",
  "documentation": {
    "content": "Home unknown count exceeded 10 responses in 5 minutes. Follow docs/cp3-runbook.md: (1) Check Cloud Logging jsonPayload.home_unknown_reason and stay_events; (2) Compare Blue vs Green — DO NOT blindly rollback if both models show elevated unknown due to upstream GPS sparsity or night-coverage loss; (3) Investigate mobile SDK / ingestion pipeline first.",
    "mimeType": "text/markdown"
  },
  "combiner": "OR",
  "conditions": [
    {
      "displayName": "geolife_cp3_home_unknown_count > 10 in 5m",
      "conditionThreshold": {
        "filter": "metric.type=\"logging.googleapis.com/user/geolife_cp3_home_unknown_count\" AND resource.type=\"k8s_container\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "perSeriesAligner": "ALIGN_SUM",
            "crossSeriesReducer": "REDUCE_SUM"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 10,
        "duration": "0s",
        "trigger": {"count": 1}
      }
    }
  ],
  "enabled": true
}
EOF

if [[ -n "$EXISTING_ALERT" ]]; then
  echo "Alert policy already exists: ${ALERT_TITLE}"
else
  gcloud monitoring policies create --project="$PROJECT_ID" --policy-from-file="${TMP_DIR}/alert_drift.json" --quiet
fi

echo "Done! Drift metrics, dashboard, and alert policy ready on Google Cloud Monitoring."
