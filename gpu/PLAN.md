# GPU re-run plan (NRP Nautilus)

**Status.** GPU use approved by advisor on 2026-12-08. Nothing has been applied to the cluster yet.

The CPU experiment showed that cache-aware routing raises the prefix cache hit rate over round-robin once the working set outgrows one replica's cache. This plan repeats that experiment on GPUs with a 7B model, keeping the router, load generator, policies, and workload the same, so the two sets of results can sit side by side.

## What the namespace allows (checked 2026-12-08, read-only)

These come from `kubectl get resourcequota,limitrange` in the namespace and `kubectl get nodes -L nvidia.com/gpu.product`.

- **A100, H100, H200 and GH200 are not available by default.** The namespace has quotas of 0 for `nvidia.com/a100`, `nvidia.com/h100`, `nvidia.com/h200` and `nvidia.com/gh200`. The only exception is pods in the `opportunistic` priority classes, which can be preempted and are a poor fit for a timed benchmark. Using an A100 would mean asking the Nautilus admins for an exception.
- **Other GPUs (`nvidia.com/gpu`) have no namespace quota.** 6 of the 17 L40 nodes (`rci-tide-gpu-01` to `-06`, 4 GPUs each) are open to general users. The other 11 carry a `nautilus.io/reservation` taint.
- **A100 access can be requested** with the A100 access request form. An L40 has enough memory for this experiment, so the plan doesn't depend on it.
- **Containers without explicit resources get 100m CPU and 1Gi memory** (the namespace LimitRange). Every pod here sets its own requests and limits, including the load generator (`LOADGEN_CPU`).
- **Shared storage.** `rook-cephfs` (CephFS, US West, the region of the L40 nodes) supports ReadWriteMany, so all replicas can share one copy of the model weights.

Cluster policies that shape the manifests, from the [cluster policies](https://nrp.ai/documentation/userdocs/start/policies/) and [GPU pods](https://nrp.ai/documentation/userdocs/running/gpu-pods/) pages (read 2026-12-08).

- **Deployments may not request GPUs.** The vLLM replicas therefore run as a Job (`gpu/vllm-job.yaml`) that is created at the start of a session and deleted at the end. It also has a 6-hour deadline as a safety net. The router has no GPU, so it stays a Deployment.
- **Usage must match requests.** A user may have at most 4 pods using under 40% of their requested GPU, or CPU outside 20–200% or memory outside 20–150% of requested. Namespaces that keep under-using their requests risk a ban. Limits must be within 20% of requests, so all pods here set requests equal to limits. Pods asking for at most 1 CPU and 2GB are exempt, and the router, load generator and model download stay at that size. vLLM's CPU and memory requests (4 CPU, 16Gi) are a first guess, to be checked against the namespace dashboard during G0.
- **GPU utilization.** GPUs should be above 40% utilized. Running at a load just below the latency knee keeps them busy during a run. The 60s pauses between runs are idle, and so is any gap between blocks, so a session should run blocks back to back and delete the Job right after.
- **CephFS.** Several pods should not write the same files at once, so a one-off Job (`gpu/download-model-job.yaml`) fills the volume before any vLLM pod starts, and the vLLM pods mount it read-only.

GPU nodes seen in the cluster that fit a 7B model in bf16 (about 15GB of weights).

| GPU | Memory | Nodes | GPUs per node | Driver |
|---|---|---|---|---|
| NVIDIA L40 | 46GB | 17 | 4 | 615.71 |
| NVIDIA A10 | 23GB | 35 | 7–8 | 595.91 to 615.71 |
| NVIDIA RTX 3090 | 24GB | 51 | 1–8 | 595.71 to 615.71 |
| NVIDIA RTX A6000 | 48GB | 7 | 6–8 | 595.91 to 615.71 |

All of these drivers are new enough for the CUDA 13.0 build of vLLM v0.31.0.

## Proposed configuration

| | CPU run (done) | GPU run (proposed) |
|---|---|---|
| Hardware | Apple Silicon Mac, 4 CPU cores per replica | 1 NVIDIA L40 per replica, 4 CPU cores, 16Gi (fallback NVIDIA A10) |
| Cluster | kind, single node | NRP Nautilus |
| vLLM | `vllm/vllm-openai-cpu:v0.31.0-arm64` | `vllm/vllm-openai:v0.31.0` (CUDA) |
| Model | Qwen2.5-0.5B-Instruct, fp16 | Qwen2.5-7B-Instruct, bf16 |
| KV cache per replica | 512MB = 43,690 tokens | capped to the same ~43.7k tokens (G1, G2) |
| Replicas | 2 | 2 (G1), then 4 (G2) |
| Router, policies, load generator | as in the repo | unchanged |

**Why L40.** It has room for the 7B weights plus an uncapped cache if an extra experiment wants one, it has 4 GPUs per node so 4 replicas can share a node, and all L40 nodes run the same driver. An A10 also fits the capped configuration. Every replica in a run should be the same GPU model, which the node affinity in `vllm-job.yaml` enforces.

**Why the same model family.** Qwen2.5-7B-Instruct uses the same tokenizer and chat template as the 0.5B model, so the same workload produces the same token counts and the two runs stay comparable.

**Why cap the KV cache.** Uncapped, an L40 would hold roughly 400k+ tokens of cache, and even 128 system prompts (about 54k tokens) would fit on every replica. All policies would then tie, which says nothing about routing. Capping each replica at the CPU run's capacity in tokens keeps the same cache-pressure regime, so the GPU run tests whether the CPU result holds when prefill is fast. The cap is 43,680 tokens × 57,344 bytes per token = 2,504,785,920 bytes (`--kv-cache-memory-bytes`). Confirm the token count vLLM reports in its startup log.

## Experiments

All runs use the CPU workload. `N_SYSTEM_PROMPTS` in 4, 16, 64, 128, `TURNS=3`, `THINK_TIME=2`, `MAX_TOKENS=8`, `DURATION=120`, `SYSTEM_PROMPT_CHARS=3000`, `SEED` = repeat number, 3 repeats, policy order rotated between blocks, 60s pause after each run.

1. **G0. Smoke test and calibration** (round-robin only, 2 replicas). Check one request per replica, `/metrics` counters, and the startup KV size. Then sweep `SESSION_RATE` (for example 1, 2, 4, 8, 16) with `N_SYSTEM_PROMPTS=4` to find where latency starts climbing, as `calib8-*` did on CPU. Pick the rate for G1 and G2 at the same relative position (just below the knee). Prefix `gpucalib`.
2. **G1. Two replicas, capped cache.** 4 prompt counts × 3 policies × 3 repeats = 36 runs. Prefix `gpu2r`. This is the direct counterpart to the CPU `final` dataset.
3. **G2. Four replicas, capped cache.** Same 36 runs with `replicas: 4`. Prefix `gpu4r`. Round-robin duplicates each prompt 4 ways instead of 2, so this tests the untested "more than 2 replicas" case.
4. **Optional G3.** If time allows, `MAX_TOKENS=128` at N=64 and 128 for realism, since GPU decoding is fast enough that long replies don't swamp prefill.

**Budget.** About 4–5 minutes per run including warmup and the pause, so about 3 hours per 36-run block. G1 is about 6 GPU-hours (2 GPUs), G2 about 12 (4 GPUs), calibration about 2. Roughly 20–25 GPU-hours in total. Delete the vLLM Job at the end of every session so GPUs are never held idle.

## Decision needed before G1

The router's `CHUNKS_PER_BACKEND=1300` was sized assuming about 4 characters per token, so 1300 × 128 characters ≈ 43k tokens. This workload measures about 7.3 characters of message text per prompt token (from the `final` CSVs and token counters), so the table actually remembers roughly 23k tokens' worth per replica, about half the vLLM cache. The proposal is to keep 1300 for G1 and G2 so the router is identical to the CPU run, and to treat a recalculated value (about 2,500) as a separate, labeled experiment if wanted.

## Steps (after approval)

```bash
# Switch to the Nautilus context and namespace. The CPU runs used kind-vllm.
kubectl config use-context nautilus

# Images. Nautilus nodes are x86_64, so build for linux/amd64. The registry and
# whether the packages are public are your call.
docker buildx build --platform linux/amd64 -t ghcr.io/akshitha-nagaraj/vllm-router:d4fc61f --push router/
docker buildx build --platform linux/amd64 -t ghcr.io/akshitha-nagaraj/vllm-loadgen:b978c18 --push loadgen/

# Once. Then wait for the download Job to complete (~15GB).
kubectl apply -f gpu/hf-cache-pvc.yaml
kubectl create -f gpu/download-model-job.yaml
kubectl wait --for=condition=complete job/download-model --timeout=2h

# Each session
kubectl apply -f vllm-service.yaml -f gpu/router-deployment.yaml
kubectl create -f gpu/vllm-job.yaml
kubectl wait --for=condition=Ready pod -l app=vllm --timeout=30m
./gpu/record-env.sh results/gpu2r-env.txt

export LOADGEN_IMAGE=ghcr.io/akshitha-nagaraj/vllm-loadgen:b978c18 LOADGEN_PULL_POLICY=Always LOADGEN_CPU=1
./run-experiment.sh round_robin gpu2r-n64-rep1 \
  MODEL=Qwen/Qwen2.5-7B-Instruct VLLM_HOST=vllm SEED=1 N_SYSTEM_PROMPTS=64 \
  SESSION_RATE=<from G0> DURATION=120 TURNS=3 THINK_TIME=2 MAX_TOKENS=8

# When a session ends, free the GPUs
kubectl delete job vllm
```

`python results/analyze.py gpu2r` then writes `results/gpu2r-summary.md` and `results/figures/gpu2r-*.png`.

## Reporting

GPU results go in a new README section, "Results on GPU", placed after the CPU results, which stay as they are. That section states the GPU model, driver, vLLM version and flags, model, replica count, KV cap, session rate, and number of runs, all taken from `results/gpu*-env.txt` and the run files. Notes on each run go in `results/NOTES.md` as before.
