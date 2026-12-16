# GPU re-run plan (NRP Nautilus)

**Status.** GPU use approved by advisor on 2026-12-08. Smoke test done on 2026-12-08 (`results/gpu-smoke-*`). The first calibration attempt on 2026-12-08 produced no data: it was driven from a laptop that went to sleep mid-run, and the two A10s sat idle for about 1 hour 50 minutes until the Job's deadline removed them. Sessions now run entirely in the cluster (see "How a session runs"). The second attempt, on 2026-12-09, also produced no data. Each replica was its own pod, and the two A10s came free about 2 hours apart. The first replica stopped itself after 30 minutes alone, as designed, but the Job counted its clean exit as done and never replaced it. About 1 GPU-hour sat idle in total. Since then one pod holds all the replicas of a session, one GPU each, so they start together or not at all. The first calibration with that setup ran on 2026-12-10 (`results/gpucalib-*`, notes in `results/NOTES.md`). It found no knee up to 16 sessions/s, so higher rates are next (`gpu/runs/gpucalib2.txt`). That needs 2 free A10s on one node, which never happened in three attempts between 2026-12-10 and 2026-12-13 (about 40 hours of waiting, no GPU held). So sessions are back to one pod per replica, now with a pairing timeout. A replica that is ready alone for 15 minutes gives its GPU back and the Job retries it, at most 4 times (about 80 GPU-minutes in the worst case). Tested on kind with a happy path, a lone replica and a crash. The first attempt with it, on 2026-12-14, used all 4 lone waits. A10s came free one at a time, with replicas ready at 19:38, 20:27, 23:03 and 23:47 UTC, so 15 minutes never caught two. The window is now 60 minutes with at most 3 lone waits (about 3.5 GPU-hours in the worst case), which would have paired the first two that night.

The CPU experiment showed that cache-aware routing raises the prefix cache hit rate over round-robin once the working set outgrows one replica's cache. This plan repeats that experiment on GPUs with a 7B model, keeping the router, load generator, policies, and workload the same, so the two sets of results can sit side by side.

## Experimental setup that differs from the CPU run

These choices are part of the setup. If GPU and CPU numbers differ, they are the first things to check.

- **Placement.** The vLLM replicas run in one pod each, possibly on different nodes, and the routers and the load generator run in the same zone, `unl` (University of Nebraska–Lincoln, region `us-central`), and every replica is an NVIDIA A10. Region alone was too coarse, since `us-central` spans several states and the router first landed in South Dakota. In the smoke test, replicas landed in Nebraska and Massachusetts with the router in California. With a median time to first token around 0.1s, a cross-country round trip is a large and replica-dependent share of the measurement. The CPU run had all pods on one machine. If `unl` can't be scheduled, the fallback is an A10 zone in `us-east`. If one zone proves impossible, the fallback is to measure the router-to-replica round-trip time separately and report time to first token with and without it. Cross-country and same-region replicas are never mixed in one result. Every run records each pod's node, zone and region in `results/<name>-<policy>.env.txt`.
- **Router table size.** `CHUNKS_PER_BACKEND=1300` is kept from the CPU run so the router is identical. It was sized assuming about 4 characters per token (1300 × 128 characters ≈ 43k tokens), but this workload measures about 7.3 characters of message text per prompt token (from the `final` CSVs and token counters), so the table remembers roughly 23k tokens' worth per replica, about half the vLLM cache. This applies equally to the CPU and GPU runs. A recalculated value (about 2,500) would be a separate, labeled experiment.
- **Model and hardware.** Qwen2.5-7B-Instruct in bf16 on one A10 per replica, instead of Qwen2.5-0.5B-Instruct on 4 CPU cores. Same tokenizer and chat template, so the same workload produces the same token counts.
- **KV cache.** Capped to the CPU run's capacity in tokens (see below).
- **Images.** vLLM, router and load generator are all pinned by digest. Each run's env file records the digest every pod actually ran.

## What the namespace allows (checked 2026-12-08)

From `kubectl get resourcequota,limitrange` in the namespace and `kubectl get nodes`.

- **A100, H100, H200 and GH200 are not available by default.** The namespace has quotas of 0 for each, except for pods in the preemptible `opportunistic` priority classes, which are a poor fit for timed runs. A100 access can be requested with Nautilus's A100 access request form. An A10 fits this experiment, so the plan doesn't depend on it.
- **Other GPUs (`nvidia.com/gpu`) have no namespace quota**, but the cluster is busy. On 2026-12-08 every unreserved L40 (6 nodes in us-west) and most A10s were in use.
- **Unreserved A10 capacity.** `us-central` has 143 A10s on 18 nodes, all in zone `unl`, and `us-east` has 120 on 15 nodes.
- **Containers without explicit resources get 100m CPU and 1Gi memory** (the namespace LimitRange). Every pod here sets its own.

## Cluster policies that shape the manifests

Quoted from the [cluster policies page](https://nrp.ai/documentation/userdocs/start/policies/), fetched on 2026-12-08 and checked again the same day.

> Your resource limits must be within 20% of the resource requests.

> A user can not submit more than 4 pods, violating the following conditions: GPU utilization is more than 40% of the requested GPUs. CPU usage is within 20-200% of the requested CPUs. Memory (RAM) usage is within 20-150% of the requested memory. These restrictions do not apply to pods requesting 1 CPU core and 2GB memory.

And from the [GPU pods](https://nrp.ai/documentation/userdocs/running/gpu-pods/) and [long idle pods](https://nrp.ai/documentation/userdocs/running/long-idle/) pages, a Deployment "can not request a GPU".

What this means here.

- **vLLM runs as a Job** (`gpu/vllm-job.yaml`) with one pod per replica, 1 GPU each. A replica ready alone for 60 minutes exits with code 42 and the Job replaces it (at most 3 lone waits). Any other failure fails the whole Job. The replicas stop themselves after 10 minutes without a request anywhere in the session, so the Job ends on its own when the sweep is over. A 24-hour deadline is the backstop. The routers have no GPU, so they stay Deployments.
- **Requests equal limits** for every pod. The three routers and the sweep pod stay at 1 CPU or less and under 2GB, the exempt size. So at most 2 pods (4 in G2) are subject to the usage rule. G2 should not overlap with other non-exempt pods of the same user, or the total could pass 4.
- **vLLM's CPU and memory requests come from measurement.** Each replica logs its CPU, memory and GPU use every 30 seconds, and `gpu/record-env.sh` writes the peak and median into the env file. Requests are then set to the measured peak plus headroom, not lower. Throttling or an OOM kill mid-run would corrupt the latency numbers, which matters more than shaving requests. First guess before measurement was 4 CPU and 16Gi per replica. An idle replica then used 16.3GB of its 16Gi, page cache from reading the weights included, so it became 4 CPU and 20Gi per replica. The first calibration then measured, for 2 replicas at up to 16 sessions/s, a peak of 2.8 CPUs and 21.7Gi, only 5.4Gi of it not reclaimable (`anon_mib`). Requests are now 3 CPU and 16Gi per replica, which fits more nodes. The usage lines show whether the higher calibration rates need more CPU.
- **GPU utilization above 40%.** Runs at a load just below the latency knee keep the GPUs busy. Pauses between runs are idle, so a session runs its blocks back to back, and the replicas stop 10 minutes after the last run.
- **Weights are downloaded per pod.** An init container downloads the weights from Hugging Face into the pod's own disk (about 2 minutes). A shared CephFS volume in US West stalled for over 10 minutes on nodes in other regions, and per-pod copies also avoid several pods sharing files on CephFS.

## Configuration

| | CPU run (done) | GPU run |
|---|---|---|
| Hardware | Apple Silicon Mac, 4 CPU cores per replica | 1 NVIDIA A10 (24GB) per replica, zone unl (us-central) |
| Cluster | kind, single node | NRP Nautilus |
| vLLM | `vllm/vllm-openai-cpu:v0.31.0-arm64` | `vllm/vllm-openai:v0.31.0`, digest `sha256:c1c9f6fd…` |
| Model | Qwen2.5-0.5B-Instruct, fp16 | Qwen2.5-7B-Instruct, bf16 |
| KV cache per replica | 512MB = 43,690 tokens | 2,504,785,920 bytes, reported by vLLM as 43,680 tokens |
| Replicas | 2 | 2 (G1), then 4 (G2) |
| Router, policies, load generator | as in the repo | same code, images pinned by digest |

**Why cap the KV cache.** Uncapped, a GPU would hold hundreds of thousands of tokens, and even 128 system prompts (about 54k tokens) would fit on every replica. All policies would then tie, which says nothing about routing. Capping each replica at the CPU run's capacity in tokens keeps the same cache-pressure regime, so the GPU run tests whether the CPU result holds when prefill is fast. The cap is 43,680 tokens × 57,344 bytes per token (28 layers × 4 KV heads × 128 dims × 2 for K and V × 2 bytes).

## Experiments

All runs use the CPU workload. `N_SYSTEM_PROMPTS` in 4, 16, 64, 128, `TURNS=3`, `THINK_TIME=2`, `MAX_TOKENS=8`, `DURATION=120`, `SYSTEM_PROMPT_CHARS=3000`, `SEED` = repeat number, 3 repeats, policy order rotated between blocks, 60s pause after each run.

1. **G0. Smoke test and calibration** (round-robin only, 2 replicas). Smoke test done (`gpu-smoke`). Calibration sweeps `SESSION_RATE` with `N_SYSTEM_PROMPTS=4` to find where latency starts climbing, as `calib8-*` did on CPU. The rate for G1 and G2 sits at the same relative position (just below the knee). Prefix `gpucalib`.
2. **G1. Two replicas, capped cache.** 4 prompt counts × 3 policies × 3 repeats = 36 runs. Prefix `gpu2r`. This is the direct counterpart to the CPU `final` dataset.
3. **G2. Four replicas, capped cache.** Same 36 runs with 4 replicas (4 pods with 1 GPU each). Prefix `gpu4r`. Round-robin duplicates each prompt 4 ways instead of 2, so this tests the untested "more than 2 replicas" case.
4. **G4. Router table sized to the cache.** `CHUNKS_PER_BACKEND=2500` instead of 1300, so the router remembers about as many tokens as each vLLM cache holds (see "Router table size" above). 2 replicas, N=64 and 128 (where the table runs out first), 3 policies × 3 repeats = 18 runs, in one session of its own. Prefix `gpu2r-t2500`. Round-robin doesn't use the table, so its runs here also show how much results vary between sessions, compared with G1. Reported as a separate, labeled experiment, next to G1, never merged with it. Decided on 2026-12-09, before any GPU results.
5. **Optional G3. Longer replies.** If time allows, `MAX_TOKENS=128` at N=128, 3 policies × 2 repeats = 6 runs, prefix `gpu2r-tok128`, as a realism check on the 8-token replies everywhere else. Decided on 2026-12-09, before any GPU results.

**Budget.** About 4–5 minutes per run including warmup and the pause, so about 3 hours per 36-run block. G1 is about 6 GPU-hours (2 GPUs), G2 about 12 (4 GPUs), G4 about 3, G3 about 1, calibration about 1. Roughly 25 GPU-hours in total. Getting GPUs scheduled took 10–20 minutes per session on 2026-12-08.

## How a session runs

Everything runs in the cluster, so the laptop only starts a session and later fetches its results. It can sleep or disconnect in between.

- **Three routers** (`gpu/routers.yaml`), one per policy, each with its own Service. The sweep switches policy by switching address, and calls the router's `POST /reset` before every run, so every run starts with an empty routing table, as after the restart `run-experiment.sh` does on kind.
- **The sweep Job** (`gpu/sweep-job.yaml`) runs `gpu/scripts/sweep.sh` in the load generator image. It waits for all replicas, runs each line of a runs file (`gpu/runs/*.txt`, one `<policy> <name> VAR=value ...` per line) with a 60-second pause between runs, and writes each run's CSV, cache counters and log to the `vllm-results` volume. It stops if a replica disappears mid-sweep, and a restarted sweep skips runs already on the volume.
- **The vLLM replicas** run one per pod through `gpu/scripts/vllm-run.sh`, each on port 8000 with its own GPU, KV cache and process as before. The routers and the load generator address a replica as IP and port. The script logs the node, GPUs and versions, stops every replica after 10 minutes without a request (30 minutes if no request ever comes), and if one replica exits on its own it stops the others and fails the pod.
- **Fetching.** `gpu/fetch-results.sh` copies new runs into `results/`, writes `results/<name>-<policy>.env.txt` for each (after checking the run's replicas belong to the recorded vLLM pod), and deletes the session. Finished pods and their logs are kept 3 days, so this can run long after the session.

Tested end to end on kind on 2026-12-09 with a fake vLLM server: sweep over all three policies, resets, resume, idle stop, fetch and env records.

## Steps

```bash
kubectl config use-context nautilus   # the CPU runs use kind-vllm

./gpu/start-session.sh gpu/runs/gpucalib.txt 2   # runs file, replicas
kubectl logs -f job/sweep                        # optional; waits for GPUs first
./gpu/fetch-results.sh                           # any time after it finishes
```

Both images were built with `docker buildx build --platform linux/amd64` at `b9472c9`. From G1 on, the routers use `c8550a3`, the same router plus `GET /metrics`, so the sweep can record metrics (see Monitoring in the README). Calibration runs used `b9472c9`. The load generator is the CPU runs' code (`b978c18`) plus IP and port replica addresses, with the workload unchanged. The router is the CPU runs' router plus the `/reset` endpoint and IP and port replica addresses, with routing logic unchanged. Both are public packages on ghcr.io, pinned by digest.

`python results/analyze.py gpu2r` then writes `results/gpu2r-summary.md` and `results/figures/gpu2r-*.png`.

## Reporting

GPU results go in a new README section, "Results on GPU", placed after the CPU results, which stay as they are. That section states the GPU model, driver, region, vLLM version and flags, model, replica count, KV cap, router table size, session rate, and number of runs, all taken from the `results/gpu*.env.txt` files and the run files. Notes on each run go in `results/NOTES.md` as before.
