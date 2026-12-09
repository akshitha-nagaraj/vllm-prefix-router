#!/usr/bin/env bash
# Record where and on what a session ran: every vLLM replica, router and sweep
# pod, each with its node, zone, region and image digest, plus (for vLLM) the
# GPU, versions, KV cache size and measured usage from its log.
#
#   ./gpu/record-env.sh <output file>
#
# Works on running and finished pods alike (finished ones are kept 3 days), so
# it needs no exec into a live pod. gpu/fetch-results.sh calls it and copies the
# result to every run of the session as results/<name>-<policy>.env.txt.
set -euo pipefail
out=${1:?output file}

# Nautilus forbids `get node <name>` but allows listing nodes by label.
node_info() {
  kubectl get nodes -l "kubernetes.io/hostname=$1" -o jsonpath='region={.items[0].metadata.labels.topology\.kubernetes\.io/region} zone={.items[0].metadata.labels.topology\.kubernetes\.io/zone} gpu={.items[0].metadata.labels.nvidia\.com/gpu\.product} driver={.items[0].metadata.labels.nvidia\.com/cuda\.driver-version\.full}'
}

pod_info() {
  local pod=$1 node
  node=$(kubectl get "$pod" -o jsonpath='{.spec.nodeName}')
  echo "## $pod"
  echo "node=$node $(node_info "$node")"
  kubectl get "$pod" -o jsonpath='pod_ip={.status.podIP}{"\n"}phase={.status.phase}{"\n"}image={.spec.containers[0].image}{"\n"}imageID={.status.containerStatuses[0].imageID}{"\n"}resources={.spec.containers[0].resources}{"\n"}env={.spec.containers[0].env}{"\n"}'
}

{
  echo "# recorded $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  # The namespace is left out on purpose: it identifies the lab, and these files are public.
  echo "context=$(kubectl config current-context)"
  for pod in $(kubectl get pods -l app=vllm -o name); do
    pod_info "$pod"
    kubectl get "$pod" -o jsonpath='args={.spec.containers[0].args}{"\n"}'
    log=$(kubectl logs "$pod" -c vllm 2>/dev/null || true)
    # GPU and versions (printed by vllm-run.sh), the KV cache vLLM actually
    # allocated, load time, why it stopped.
    grep -E '^=== (gpu|versions|stopped)|GPU KV cache size|Model loading took' <<<"$log" | sed 's/^.*\] //' || true
    # Peak usage over the session, from the usage lines idle_exit.py prints.
    python3 -c '
import re, sys
rows = [dict(re.findall(r"(\w+)=(\d+)", l)) for l in sys.stdin if l.startswith("=== usage")]
for k in ["cpu_millicores", "memory_mib", "gpu_util_pct", "gpu_mem_mib"]:
    v = [int(r[k]) for r in rows if k in r]
    if v: print(f"usage_{k}: max={max(v)} median={sorted(v)[len(v)//2]} samples={len(v)}")
' <<<"$log"
  done
  for pod in $(kubectl get pods -l app=router -o name) $(kubectl get pods -l app=sweep -o name); do
    pod_info "$pod"
  done
} > "$out"
cat "$out"
