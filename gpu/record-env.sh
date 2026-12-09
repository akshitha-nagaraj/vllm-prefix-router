#!/usr/bin/env bash
# Record where and on what a run ran: every vLLM replica, the router and the
# load generator, each with its node, region, image digest and (for vLLM) GPU.
#
#   ./gpu/record-env.sh results/<name>-<policy>.env.txt
#
# run-experiment.sh calls this after each run when RECORD_ENV is set, while the
# finished load generator pod still exists.
set -euo pipefail
out=${1:-results/gpu-env.txt}

# Nautilus forbids `get node <name>` but allows listing nodes by label.
node_info() {
  kubectl get nodes -l "kubernetes.io/hostname=$1" -o jsonpath='region={.items[0].metadata.labels.topology\.kubernetes\.io/region} zone={.items[0].metadata.labels.topology\.kubernetes\.io/zone} gpu={.items[0].metadata.labels.nvidia\.com/gpu\.product} driver={.items[0].metadata.labels.nvidia\.com/cuda\.driver-version\.full}'
}

pod_info() {
  local pod=$1 node
  node=$(kubectl get "$pod" -o jsonpath='{.spec.nodeName}')
  echo "## $pod"
  echo "node=$node $(node_info "$node")"
  kubectl get "$pod" -o jsonpath='image={.spec.containers[0].image}{"\n"}imageID={.status.containerStatuses[0].imageID}{"\n"}resources={.spec.containers[0].resources}{"\n"}'
}

{
  echo "# recorded $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  # The namespace is left out on purpose: it identifies the lab, and these files are public.
  echo "context=$(kubectl config current-context)"
  for pod in $(kubectl get pods -l app=vllm -o name); do
    pod_info "$pod"
    kubectl get "$pod" -o jsonpath='args={.spec.containers[0].args}{"\n"}'
    kubectl exec "$pod" -- nvidia-smi --query-gpu=name,memory.total,driver_version,clocks.max.sm --format=csv,noheader
    kubectl exec "$pod" -- python3 -c "import vllm, torch; print('vllm', vllm.__version__, 'torch', torch.__version__, 'cuda', torch.version.cuda)"
    # The KV cache capacity vLLM actually allocated, in tokens, and load stats.
    kubectl logs "$pod" | grep -E "GPU KV cache size|Model loading took" | sed 's/^.*\] //'
  done
  for pod in $(kubectl get pods -l app=router -o name) $(kubectl get pods -l job-name=loadgen -o name); do
    pod_info "$pod"
  done
  kubectl get deployment router -o jsonpath='router_env={.spec.template.spec.containers[0].env}{"\n"}'
  kubectl get job loadgen -o jsonpath='loadgen_env={.spec.template.spec.containers[0].env}{"\n"}' 2>/dev/null || true
} > "$out"
cat "$out"
