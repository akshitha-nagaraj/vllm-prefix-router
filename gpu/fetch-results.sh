#!/usr/bin/env bash
# Copy a finished session's results from the cluster into results/, record where
# it ran, and clean up. Safe to run while laptop-free sessions are long over:
# finished pods and their logs are kept for 3 days.
#
#   ./gpu/fetch-results.sh            # fetch, record, then delete the session
#   KEEP=1 ./gpu/fetch-results.sh     # fetch and record only, delete nothing
# The volume is ReadWriteOnce, so mid-sweep the reader can only start if it
# lands on the sweep pod's node; otherwise wait for the sweep to finish.
#
# Writes, for every run in the volume not yet in results/:
#   results/<name>-<policy>.{csv,metrics.json,log}   copied from the volume
#   results/metrics/<name>-<policy>.prom.gz          /metrics readings, if the sweep recorded them
#   results/<name>-<policy>.env.txt                  from gpu/record-env.sh, after
#     checking that the replica IPs in the run's metrics are this session's pods
set -euo pipefail
cd "$(dirname "$0")/.."
echo "kubectl context: $(kubectl config current-context)"

# A throwaway pod that mounts the results volume, to copy from.
kubectl delete pod results-reader --ignore-not-found >/dev/null
kubectl create -f - >/dev/null <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: results-reader
spec:
  restartPolicy: Never
  affinity: # the volume is in zone unl
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions:
              - {key: topology.kubernetes.io/zone, operator: In, values: [unl]}
  containers:
    - name: reader
      image: busybox:1.37
      command: [sleep, "1800"]
      resources:
        requests: {cpu: 100m, memory: 64Mi}
        limits: {cpu: 100m, memory: 64Mi}
      volumeMounts:
        - {name: results, mountPath: /results}
  volumes:
    - name: results
      persistentVolumeClaim: {claimName: vllm-results}
EOF
kubectl wait --for=condition=Ready pod/results-reader --timeout=300s >/dev/null

tmp=$(mktemp -d)
kubectl exec results-reader -- tar -C /results -cf - . | tar -C "$tmp" -xf -
kubectl delete pod results-reader --wait=false >/dev/null

session_env=$(mktemp)
"$(dirname "$0")/record-env.sh" "$session_env" >/dev/null
pod_ips=$(sed -n 's/^pod_ip=//p' "$session_env" | sort -u)

new=0
for csv in "$tmp"/*.csv; do
  [[ -e $csv ]] || continue
  run=$(basename "$csv" .csv)
  [[ -e results/$run.csv || -e results/$run.csv.gz ]] && continue
  # The run's replicas (ip:port) must be in this session's vLLM pod; otherwise the
  # env record would describe the wrong machines.
  run_ips=$(python3 -c 'import json, sys; print("\n".join(r.rsplit(":", 1)[0] for r in json.load(open(sys.argv[1]))["replicas"]))' \
    "$tmp/$run.metrics.json" | sort -u)
  if [[ -n $(comm -23 <(echo "$run_ips") <(echo "$pod_ips")) ]]; then
    echo "skipping $run: its replicas ($run_ips) are not this session's pods" >&2
    continue
  fi
  cp "$tmp/$run".{csv,metrics.json,log} results/
  gzip -n "results/$run.csv" # one row per request; results/analyze.py reads .csv.gz
  cp "$session_env" "results/$run.env.txt"
  echo "saved results/$run.{csv.gz,metrics.json,log,env.txt}"
  if [[ -e $tmp/$run.prom.gz ]]; then # /metrics readings, for monitoring/backfill.sh
    mkdir -p results/metrics
    cp "$tmp/$run.prom.gz" results/metrics/
  fi
  new=$((new + 1))
done
cp "$tmp/sweep.log" "results/sweep-$(date -u +%Y%m%dT%H%M%SZ).log" 2>/dev/null || true
echo "$new new runs. Sweep log:"
tail -n 5 "$tmp/sweep.log" 2>/dev/null || true
rm -rf "$tmp" "$session_env"

if [[ -z ${KEEP:-} ]]; then
  # Only this experiment's objects, by name.
  kubectl delete job vllm sweep --ignore-not-found
  kubectl delete -f gpu/routers.yaml --ignore-not-found
  echo "deleted the session (the results volume is kept for the next one)"
fi
