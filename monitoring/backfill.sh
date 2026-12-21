#!/usr/bin/env bash
# Load metrics recorded during GPU runs into the local Prometheus (monitoring/prometheus.yaml),
# so the Grafana dashboard shows them. Nothing runs on the GPU cluster for this.
#
#   ./monitoring/backfill.sh results/metrics/*.prom.gz
#
# Then open the dashboard and set the time range to the one printed at the end.
set -euo pipefail
(( $# )) || { echo "usage: $0 FILE.prom.gz ..." >&2; exit 1; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
python3 "$(dirname "$0")/backfill.py" "$@" > "$tmp/runs.om" 2> "$tmp/range.txt" || {
    cat "$tmp/range.txt" >&2  # backfill.py's error message
    exit 1
}

pod=$(kubectl get pod -l app=prometheus -o jsonpath='{.items[0].metadata.name}')
kubectl cp "$tmp/runs.om" "$pod:/prometheus/backfill.om"
# Blocks written into the data directory are picked up by Prometheus within a few minutes.
kubectl exec "$pod" -- sh -c 'promtool tsdb create-blocks-from openmetrics /prometheus/backfill.om /prometheus && rm /prometheus/backfill.om'
cat "$tmp/range.txt"
