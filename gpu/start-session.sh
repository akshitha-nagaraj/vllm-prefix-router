#!/usr/bin/env bash
# Start one GPU session on Nautilus. After this returns the laptop can sleep or
# disconnect: the sweep runs in the cluster and the GPUs free themselves.
#
#   ./gpu/start-session.sh <runs file> <replicas>
#   ./gpu/start-session.sh gpu/runs/gpucalib.txt 2
#
# Creates the vLLM Job (<replicas> GPUs), the three routers, the results volume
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
kubectl create configmap sweep-scripts --from-file=gpu/scripts/sweep.sh \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap sweep-runs --from-file=gpu/runs/ --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f vllm-service.yaml -f gpu/routers.yaml -f gpu/results-pvc.yaml
sed -e "s/^\(  parallelism:\) [0-9]*/\1 $replicas/" -e "s/^\(  completions:\) [0-9]*/\1 $replicas/" \
  gpu/vllm-job.yaml | kubectl create -f -
sed -e "s|RUNS_FILE|$(basename "$runs")|" -e "s|REPLICAS_COUNT|$replicas|" \
  gpu/sweep-job.yaml | kubectl create -f -

echo "started: $(basename "$runs") on $replicas replicas."
echo "check progress: kubectl logs job/sweep    (waits for GPUs first)"
echo "when done:      ./gpu/fetch-results.sh"
