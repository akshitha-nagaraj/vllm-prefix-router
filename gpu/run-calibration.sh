#!/usr/bin/env bash
# G0 calibration on the GPU cluster: round-robin only, 4 system prompts, sweeping
# the session rate to find where latency starts climbing (as calib8-* did on CPU),
# while gpu/sample-usage.sh records CPU, memory and GPU use for sizing requests.
#
#   ./gpu/run-calibration.sh [RATE ...]      (default 1 2 4 8 16)
set -euo pipefail
cd "$(dirname "$0")/.."
rates=${*:-1 2 4 8 16}

export LOADGEN_IMAGE=ghcr.io/akshitha-nagaraj/vllm-loadgen:b978c18@sha256:5b36b181f77f0bf1fa6543c4e09eab745d57080db1b21cb4e43036b900ddaaa5
export LOADGEN_PULL_POLICY=IfNotPresent LOADGEN_CPU=1 LOADGEN_ZONE=unl RECORD_ENV=1

./gpu/sample-usage.sh results/gpucalib-usage.csv 10 &
sampler=$!
trap 'kill $sampler 2>/dev/null' EXIT

for rate in $rates; do
  ./run-experiment.sh round_robin "gpucalib-rate$rate" \
    MODEL=Qwen/Qwen2.5-7B-Instruct VLLM_HOST=vllm SEED=1 N_SYSTEM_PROMPTS=4 \
    SESSION_RATE="$rate" DURATION=120 TURNS=3 THINK_TIME=2 MAX_TOKENS=8
  sleep 30
done
