#!/usr/bin/env bash
# Sample each vLLM pod's CPU and memory (metrics-server) and GPU utilization and
# memory (nvidia-smi) every INTERVAL seconds, appending CSV rows to a file.
# Used to set resource requests from measured peaks. Stop it with Ctrl-C.
#
#   ./gpu/sample-usage.sh results/gpucalib-usage.csv [INTERVAL]
set -uo pipefail
out=$1
interval=${2:-10}
[[ -s "$out" ]] || echo "time,pod,cpu_millicores,memory_mib,gpu_util_pct,gpu_mem_mib" > "$out"
while true; do
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  for pod in $(kubectl get pods -l app=vllm -o jsonpath='{.items[*].metadata.name}'); do
    top=$(kubectl top pod "$pod" --no-headers 2>/dev/null | awk '{gsub("m","",$2); gsub("Mi","",$3); print $2","$3}')
    gpu=$(kubectl exec "$pod" -- nvidia-smi --query-gpu=utilization.gpu,memory.used \
          --format=csv,noheader,nounits 2>/dev/null | tr -d ' ')
    echo "$now,$pod,${top:-,},${gpu:-,}" >> "$out"
  done
  sleep "$interval"
done
