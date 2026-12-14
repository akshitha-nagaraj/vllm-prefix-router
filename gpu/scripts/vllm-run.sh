#!/usr/bin/env bash
# Entrypoint of a vLLM pod on Nautilus: one `vllm serve` per GPU in the pod,
# replica i on GPU i and port 8000+i. Sessions run one pod per replica (N_REPLICAS=1).
#
# Records the environment in the pod log (read back later by gpu/record-env.sh,
# even after the pod has exited), starts the replicas with the given arguments,
# and stops them all once they have been idle for a while, so a finished or
# abandoned session frees its GPUs without anyone running kubectl. Exits 0 on an
# idle stop, and 42 if the other pods' replicas were not ready in time (the Job
# then retries; see vllm-job.yaml). If any replica exits on its own, the others
# are stopped too and the pod fails: a session with a missing replica is no use.
set -u

n=$(nvidia-smi -L | wc -l)
if [[ $n -ne ${N_REPLICAS:?} ]]; then
  echo "=== error: $n GPUs visible, expected N_REPLICAS=$N_REPLICAS" >&2
  exit 1
fi

echo "=== env node=${NODE_NAME:-?} pod_ip=${POD_IP:-?} replicas=$n"
nvidia-smi --query-gpu=index,name,memory.total,driver_version,clocks.max.sm --format=csv,noheader \
  | sed 's/^/=== gpu /'
python3 -c "import vllm, torch; print('=== versions vllm', vllm.__version__, 'torch', torch.__version__, 'cuda', torch.version.cuda)"

pids=()
for ((i = 0; i < n; i++)); do
  # Each replica gets its own compile cache, so two compiles can't race on one
  # directory. Every log line is prefixed with the replica's port.
  CUDA_VISIBLE_DEVICES=$i VLLM_CACHE_ROOT=/root/.cache/vllm-$i \
    vllm serve "$@" --port $((8000 + i)) > >(sed -u "s/^/[$((8000 + i))] /") 2>&1 &
  pids+=($!)
done
python3 /scripts/idle_exit.py "${pids[@]}" &

wait -n "${pids[@]}"
code=$?
kill "${pids[@]}" 2>/dev/null
wait "${pids[@]}" 2>/dev/null
if [[ -f /tmp/pair-timeout ]]; then
  echo "=== stopped waiting alone: $(cat /tmp/pair-timeout)"
  exit 42
fi
if [[ -f /tmp/idle-exit ]]; then
  echo "=== stopped after being idle: $(cat /tmp/idle-exit)"
  exit 0
fi
echo "=== a replica exited on its own (code $code); stopped the others"
exit $(( code == 0 ? 1 : code ))
