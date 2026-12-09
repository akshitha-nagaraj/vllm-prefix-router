#!/usr/bin/env bash
# Record the hardware and software the GPU runs used, next to the results.
#
#   ./gpu/record-env.sh results/gpu-env.txt
#
# Run once per session, after the vLLM pods are ready and before the first run.
set -euo pipefail
out=${1:-results/gpu-env.txt}
{
  echo "# recorded $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "## kubectl context / namespace"
  kubectl config current-context
  kubectl config view --minify -o jsonpath='{..namespace}'; echo
  for pod in $(kubectl get pods -l app=vllm -o name); do
    echo "## $pod"
    echo "region/gpu:"
    kubectl get "$pod" -o jsonpath='node={.spec.nodeName}{"\n"}image={.status.containerStatuses[0].imageID}{"\n"}args={.spec.containers[0].args}{"\n"}resources={.spec.containers[0].resources}{"\n"}'
    node=$(kubectl get "$pod" -o jsonpath='{.spec.nodeName}')
    # Nautilus forbids `get node <name>` but allows listing nodes by label.
    kubectl get nodes -l "kubernetes.io/hostname=$node" -o jsonpath='{.items[0].metadata.labels.topology\.kubernetes\.io/region} gpu={.items[0].metadata.labels.nvidia\.com/gpu\.product} memory_mib={.items[0].metadata.labels.nvidia\.com/gpu\.memory} driver={.items[0].metadata.labels.nvidia\.com/cuda\.driver-version\.full}{"\n"}'
    kubectl exec "$pod" -- nvidia-smi --query-gpu=name,memory.total,driver_version,clocks.max.sm --format=csv
    kubectl exec "$pod" -- python3 -c "import vllm, torch; print('vllm', vllm.__version__, 'torch', torch.__version__, 'cuda', torch.version.cuda)"
    # vLLM logs the KV cache capacity it actually allocated, in tokens.
    kubectl logs "$pod" | grep -iE "KV cache|prefix caching|max_num_seqs|cuda graph" | head -20
  done
  echo "## router"
  kubectl get deployment router -o jsonpath='image={.spec.template.spec.containers[0].image}{"\n"}env={.spec.template.spec.containers[0].env}{"\n"}'
} | tee "$out"
