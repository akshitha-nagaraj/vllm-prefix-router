#!/usr/bin/env bash
# Entrypoint for each vLLM replica on Nautilus. Records the environment in the
# pod log (read back later by gpu/record-env.sh, even after the pod has exited),
# starts vLLM with the given arguments, and stops it once it has been idle for
# a while, so a finished or abandoned session frees its GPU without anyone
# running kubectl. Exits 0 on an idle stop, so the Job counts it as complete.
set -u

echo "=== env node=${NODE_NAME:-?} pod_ip=${POD_IP:-?}"
nvidia-smi --query-gpu=name,memory.total,driver_version,clocks.max.sm --format=csv,noheader \
  | sed 's/^/=== gpu /'
python3 -c "import vllm, torch; print('=== versions vllm', vllm.__version__, 'torch', torch.__version__, 'cuda', torch.version.cuda)"

vllm serve "$@" &
vllm_pid=$!
python3 /scripts/idle_exit.py "$vllm_pid" &
wait "$vllm_pid"
code=$?
if [[ -f /tmp/idle-exit ]]; then
  echo "=== stopped after being idle: $(cat /tmp/idle-exit)"
  exit 0
fi
exit "$code"
