#!/usr/bin/env bash
# Runs a list of load tests inside the cluster, so no laptop has to stay awake.
# Runs in the load generator image as the sweep Job (gpu/sweep-job.yaml).
#
# RUNS names a runs file, one run per line:
#   <policy> <name> VAR=value ...
# The run talks to the router for that policy (router-round-robin, router-cache-aware,
# router-hybrid), resets its routing table first, and saves
#   /results/<name>-<policy>.csv           per request
#   /results/<name>-<policy>.metrics.json  vLLM cache counters for the run
#   /results/<name>-<policy>.log           load generator log
#   /results/<name>-<policy>.prom.gz       router and vLLM /metrics every 5s (scrape_metrics.py),
#                                          for loading into a local Prometheus afterwards
# exactly as run-experiment.sh does on kind. A run whose CSV already exists is
# skipped, so a restarted sweep resumes where it stopped.
set -uo pipefail

RUNS=${RUNS:?path to a runs file}
OUT=${OUT:-/results}
VLLM_HOST=${VLLM_HOST:-vllm}
REPLICAS=${REPLICAS:?number of vLLM replicas}
# One vLLM pod serves all replicas, replica i on port 8000+i (see vllm-run.sh).
VLLM_PORTS=8000; for ((i = 1; i < REPLICAS; i++)); do VLLM_PORTS+=",$((8000 + i))"; done
export VLLM_PORTS
PAUSE=${PAUSE:-60}                  # seconds between runs, as on kind
# Once the first replica is ready, give up if the rest aren't ready this many
# seconds later (they start together, so this only catches a broken replica).
# Before that, wait as long as it takes to get GPUs (hours, on a busy day): the
# Job's own deadline bounds it, and waiting costs no GPU.
READY_TIMEOUT=${READY_TIMEOUT:-1800}
mkdir -p "$OUT"

log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$OUT/sweep.log"; }

# CPU used by this container (the load generator) every 5 seconds, in millicores,
# one number per line, until killed. The load generator is one Python process, so
# near 1000 it can't send faster and latency would rise because of the client.
sample_cpu() {
  local prev now
  prev=$(sed -n 's/^usage_usec //p' /sys/fs/cgroup/cpu.stat)
  while sleep 5; do
    now=$(sed -n 's/^usage_usec //p' /sys/fs/cgroup/cpu.stat)
    echo $(( (now - prev) / 5000 ))
    prev=$now
  done
}

# Number of vLLM replicas (pod IP and port) that answer /health.
ready_replicas() {
  python3 - "$VLLM_HOST" "$VLLM_PORTS" <<'EOF'
import socket, sys, httpx
ports = sys.argv[2].split(",")
try:
    ips = {i[4][0] for i in socket.getaddrinfo(sys.argv[1], 8000, type=socket.SOCK_STREAM)}
except socket.gaierror:
    ips = set()
ok = 0
for addr in (f"{ip}:{port}" for ip in ips for port in ports):
    try:
        ok += httpx.get(f"http://{addr}/health", timeout=5).status_code == 200
    except httpx.HTTPError:
        pass
print(ok)
EOF
}

log "sweep $RUNS: waiting for $REPLICAS ready replicas of $VLLM_HOST"
first_ready=""
while :; do
  n=$(ready_replicas)
  (( n == REPLICAS )) && break
  if (( n > 0 )) && [[ -z $first_ready ]]; then
    first_ready=$SECONDS
    log "$n of $REPLICAS replicas ready; waiting up to ${READY_TIMEOUT}s for the rest"
  fi
  if [[ -n $first_ready ]] && (( SECONDS - first_ready > READY_TIMEOUT )); then
    log "only $n of $REPLICAS replicas ready ${READY_TIMEOUT}s after the first; giving up"
    exit 2
  fi
  sleep 15
done
log "all $REPLICAS replicas ready"

first=1
while read -r policy name vars; do
  [[ -z "${policy:-}" || $policy == \#* ]] && continue
  base="$OUT/$name-$policy"
  if [[ -s $base.csv ]]; then
    log "skip $name-$policy (already done)"
    continue
  fi
  [[ $first == 1 ]] || sleep "$PAUSE"
  first=0
  # A replica that restarted mid-sweep would start with a cold cache and new IP.
  n=$(ready_replicas)
  if [[ $n -ne $REPLICAS ]]; then
    log "only $n of $REPLICAS replicas ready before $name-$policy; stopping"
    exit 3
  fi
  router="http://router-${policy//_/-}:8080"
  if ! python3 -c 'import sys, httpx; httpx.post(sys.argv[1] + "/reset", timeout=10).raise_for_status()' "$router"; then
    log "could not reset $router; stopping"
    exit 4
  fi
  log "run $name-$policy: $vars"
  sample_cpu > "$base.cpu" &
  sampler=$!
  rm -f "$base.prom.gz"
  python3 /scripts/scrape_metrics.py "$base.prom.gz" "$router" "$VLLM_HOST" "$VLLM_PORTS" \
    "$name" "$policy" &
  scraper=$!
  # shellcheck disable=SC2086  # vars is a list of VAR=value words
  if ! env SEED=0 $vars ROUTER_URL="$router" VLLM_HOST="$VLLM_HOST" \
      python3 /app/loadgen.py < /dev/null > "$base.out" 2> "$base.log"; then
    log "load generator failed for $name-$policy (see $base.log); stopping"
    exit 5
  fi
  kill "$sampler"
  kill "$scraper"
  wait "$scraper" # it finishes its current reading, so the file ends cleanly
  # Appended to the run's log, which fetch-results.sh copies to results/.
  sort -n "$base.cpu" | awk '{v[NR] = $1} END {if (NR) printf "loadgen cpu_millicores: max=%d median=%d samples=%d\n", v[NR], v[int((NR + 1) / 2)], NR}' >> "$base.log"
  rm -f "$base.cpu"
  sed -n '/^---METRICS---$/{n;p;}' "$base.out" > "$base.metrics.json"
  sed -n '/^---CSV---$/,$p' "$base.out" | tail -n +2 > "$base.csv.tmp"
  mv "$base.csv.tmp" "$base.csv" # last, so only a complete run counts as done
  rm "$base.out"
  log "done $name-$policy: $(grep -E 'hit rate|requests:|loadgen cpu' "$base.log" | tr '\n' ' ')"
done < "$RUNS"

touch "$OUT/$(basename "$RUNS" .txt).done"
log "sweep $RUNS finished"
