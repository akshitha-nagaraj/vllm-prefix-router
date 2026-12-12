#!/usr/bin/env bash
# Start one GPU session on Nautilus. After this returns the laptop can sleep or
# disconnect: the sweep runs in the cluster and the GPUs free themselves.
#
#   ./gpu/start-session.sh <runs file> <replicas>
#   ./gpu/start-session.sh gpu/runs/gpucalib.txt 2
#   CHUNKS_PER_BACKEND=2500 ./gpu/start-session.sh gpu/runs/gpu2r-t2500.txt 2   # G4
#
# Creates the vLLM Job (one pod with <replicas> GPUs), the three routers, the results volume
# and the sweep Job. Later, ./gpu/fetch-results.sh copies the results back.
# Never touches anything not named here (other projects share the namespace).
set -euo pipefail
cd "$(dirname "$0")/.."

runs=${1:?runs file, e.g. gpu/runs/gpucalib.txt}
replicas=${2:?number of vLLM replicas}
[[ -f $runs ]] || { echo "no such runs file: $runs" >&2; exit 1; }

context=$(kubectl config current-context)
echo "kubectl context: $context"
[[ $context == nautilus || -n ${ALLOW_CONTEXT:-} ]] || { echo "not nautilus; set ALLOW_CONTEXT=1 to override" >&2; exit 1; }

for job in vllm sweep; do
  if kubectl get job "$job" >/dev/null 2>&1; then
    echo "job/$job already exists. If its session is over, run ./gpu/fetch-results.sh first." >&2
    exit 1
  fi
done

# The scripts and runs files go in as ConfigMaps, recreated so they match the checkout.
kubectl create configmap vllm-scripts --from-file=gpu/scripts/vllm-run.sh \
  --from-file=gpu/scripts/idle_exit.py --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap sweep-scripts --from-file=gpu/scripts/sweep.sh --from-file=gpu/scripts/scrape_metrics.py \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap sweep-runs --from-file=gpu/runs/ --dry-run=client -o yaml | kubectl apply -f -

# CHUNKS_PER_BACKEND overrides the routers' table size (experiment G4); default 1300.
chunks=${CHUNKS_PER_BACKEND:-1300}
kubectl apply -f vllm-service.yaml -f gpu/results-pvc.yaml
ports=8000; for ((i = 1; i < replicas; i++)); do ports+=",$((8000 + i))"; done # 8000,8001,...
sed -e "/name: CHUNKS_PER_BACKEND/{n;s/value: \"[0-9]*\"/value: \"$chunks\"/;}" \
  -e "/name: BACKEND_PORTS/{n;s/value: \"[0-9,]*\"/value: \"$ports\"/;}" \
  gpu/routers.yaml | kubectl apply -f -
# The routers re-resolve replicas every 2 seconds but read BACKEND_PORTS only at
# start, so restart any left running with a different replica count.
kubectl rollout restart deployment router-round-robin router-cache-aware router-hybrid
kubectl rollout status deployment router-round-robin router-cache-aware router-hybrid --timeout=300s
# Sizes per replica: 3 CPUs, 16Gi memory, 5Gi disk on top of 20Gi for the weights.
# The first calibration (2 replicas, up to 16 sessions/s) peaked at 2.8 CPUs and 21.7Gi
# for the whole pod, 5.4Gi of it not reclaimable. Smaller requests fit more nodes.
sed -e "s/N_REPLICAS\"/$replicas\"/; s/: N_REPLICAS$/: $replicas/" \
  -e "s/CPU_TOTAL/$((3 * replicas))/" -e "s/MEMORY_TOTAL/$((16 * replicas))Gi/" \
  -e "s/DISK_TOTAL/$((20 + 5 * replicas))Gi/" \
  gpu/vllm-job.yaml | kubectl create -f -
sed -e "s|RUNS_FILE|$(basename "$runs")|" -e "s|REPLICAS_COUNT|$replicas|" \
  gpu/sweep-job.yaml | kubectl create -f -

echo "started: $(basename "$runs") on $replicas replicas."
echo "check progress: kubectl logs job/sweep    (waits for GPUs first)"
echo "when done:      ./gpu/fetch-results.sh"
