#!/usr/bin/env bash
# Run one load test against one routing policy and save the per-request CSV.
#
#   ./run-experiment.sh <policy> <name> [VAR=value ...]
#   ./run-experiment.sh cache_aware shared-4 SESSION_RATE=0.3 N_SYSTEM_PROMPTS=4
#
# VAR=value pairs are passed to the load generator (see loadgen/loadgen.py).
# Optional environment variables, for running on a cluster other than kind:
#   LOADGEN_IMAGE        image to run (default vllm-loadgen:dev, loaded with `kind load`)
#   LOADGEN_PULL_POLICY  imagePullPolicy (default Never)
#   LOADGEN_CPU          if set, request and limit this much CPU (and 1Gi) for the load generator
#   LOADGEN_REGION       if set, run the load generator only on nodes in this region
#   RECORD_ENV           if set, write results/<name>-<policy>.env.txt (pods, nodes,
#                        regions, image digests) with gpu/record-env.sh after the run
# Results go to results/<name>-<policy>.csv (per request) and
# results/<name>-<policy>.metrics.json (per-replica vLLM cache counters for the run).
set -euo pipefail

policy=$1
name=$2
shift 2

loadgen_image=${LOADGEN_IMAGE:-vllm-loadgen:dev}
pull_policy=${LOADGEN_PULL_POLICY:-Never}
resources=""
if [[ -n "${LOADGEN_CPU:-}" ]]; then
  resources="          resources:
            requests: {cpu: \"$LOADGEN_CPU\", memory: 1Gi}
            limits: {cpu: \"$LOADGEN_CPU\", memory: 1Gi}"
fi
affinity=""
if [[ -n "${LOADGEN_REGION:-}" ]]; then
  affinity="      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - {key: topology.kubernetes.io/region, operator: In, values: [\"$LOADGEN_REGION\"]}"
fi
echo "kubectl context: $(kubectl config current-context)" >&2

# Keep the Mac from idle-sleeping while this script runs; a sleep mid-run stalls
# the cluster and corrupts the latency measurements.
if command -v caffeinate >/dev/null; then
  caffeinate -i -w $$ &
fi

# Restart the router so every run starts with an empty routing table.
kubectl set env deployment/router POLICY="$policy" >/dev/null
kubectl rollout restart deployment/router >/dev/null
kubectl rollout status deployment/router --timeout=120s >/dev/null

env_lines=""
for kv in "$@"; do
  env_lines+="            - {name: \"${kv%%=*}\", value: \"${kv#*=}\"}"$'\n'
done

kubectl delete job loadgen --ignore-not-found >/dev/null
kubectl create -f - >/dev/null <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: loadgen
spec:
  backoffLimit: 0 # a failed run should be looked at, not silently retried
  template:
    spec:
      restartPolicy: Never
${affinity}
      containers:
        - name: loadgen
          image: ${loadgen_image}
          imagePullPolicy: ${pull_policy}
${resources}
          env:
            - {name: SEED, value: "0"}
${env_lines}
EOF

echo "running: policy=$policy $*" >&2
kubectl wait --for=condition=complete job/loadgen --timeout=3600s >/dev/null
mkdir -p results
logs=$(kubectl logs job/loadgen)
sed -n '/^---CSV---$/,$p' <<<"$logs" | tail -n +2 > "results/$name-$policy.csv"
sed -n '/^---METRICS---$/{n;p;}' <<<"$logs" > "results/$name-$policy.metrics.json"
sed '/^---METRICS---$/,$d' <<<"$logs" >&2
echo "saved results/$name-$policy.csv and .metrics.json" >&2
if [[ -n "${RECORD_ENV:-}" ]]; then
  "$(dirname "$0")/gpu/record-env.sh" "results/$name-$policy.env.txt" >/dev/null
  echo "saved results/$name-$policy.env.txt" >&2
fi
