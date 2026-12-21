# vllm-prefix-router

Prefix-cache-aware request routing for multi-replica vLLM on Kubernetes.

[![CI](https://github.com/akshitha-nagaraj/vllm-prefix-router/actions/workflows/ci.yml/badge.svg)](https://github.com/akshitha-nagaraj/vllm-prefix-router/actions/workflows/ci.yml)

A router that sends each request to the vLLM replica most likely to have its prompt prefix cached, compared against round-robin and a load-aware hybrid. With 128 distinct system prompts, cache-aware routing served 60.2% of prompt tokens from cache against 43.9% for round-robin (+16.3 percentage points) and cut median time to first token from 9.14s to 6.12s (33% lower). With 64 prompts the gain was +12.6 percentage points of cache hit rate and a 42% lower median time to first token. [Details below.](#results)

**Scope.** 2 vLLM replicas, CPU only, on an Apple Silicon Mac under kind (single-node Kubernetes in Docker), serving Qwen2.5-0.5B-Instruct with vLLM v0.31.0. Each configuration was run 3 times, and every result in this README can be recomputed from the files in [`results/`](results/). A re-run on 2 NVIDIA A10 GPUs with Qwen2.5-7B-Instruct is reported separately in [Results on GPU](#results-on-gpu).

## The problem

vLLM caches the KV state of prompt prefixes it has already processed (automatic prefix caching). When a new request shares a prefix with an earlier one, such as the same system prompt or an earlier turn of the same conversation, vLLM skips recomputing it. On a single replica this is a large win, especially on CPU where prefill is slow.

With several replicas behind a standard load balancer, that benefit mostly disappears.

- **Repeated misses.** A prefix misses once on *every* replica instead of once overall.
- **Duplicated cache.** Each replica caches the same popular prefixes, so the cluster's effective cache capacity is divided by the number of replicas, and prefixes get evicted sooner.

Routing every request to the replica that holds its prefix fixes this, but it creates hotspots. If one prefix is very popular, a pure cache-affinity router sends all of it to one replica while the others sit idle.

I chose this problem because getting vLLM running on Kubernetes is mostly configuration work. Deciding where each request should go is a real systems tradeoff between cache reuse and load balance, and it can be measured.

## Approach

A router sits in front of the vLLM replicas and compares three policies.

| Policy | Behavior |
|---|---|
| Round-robin | Baseline. Ignores the request content. |
| Cache-aware | Sends each request to the replica with the longest matching prefix. |
| Hybrid | Cache-aware, but falls back to the least-loaded replica when the preferred one's in-flight request count exceeds the least-loaded one's by both a fixed gap and a ratio. |

I used round-robin as the baseline because it is what a standard Kubernetes Service effectively does. All three policies run inside the same router, so measured differences come from the policy rather than from the network path. The experiments measure how much cache hit rate and time-to-first-token improve over round-robin as the number of distinct system prompts, and so the cache pressure, grows.

```mermaid
flowchart LR
    LG["Load generator<br/>(Kubernetes Job)<br/>multi-turn chat sessions"]
    subgraph R["Router (1 pod)"]
        K["Routing key<br/>chained hashes of 128-char<br/>prompt chunks"]
        P{"Policy<br/>round-robin<br/>cache-aware<br/>hybrid"}
        T[("Prefix table<br/>chunk hash to replica<br/>LRU, plus in-flight<br/>count per replica")]
        K --> P
        T <--> P
    end
    DNS["Headless Service<br/>DNS lists ready pod IPs"]
    V1["vLLM replica 1<br/>prefix cache ~43k tokens"]
    V2["vLLM replica 2<br/>prefix cache ~43k tokens"]
    LG -- "POST /v1/chat/completions" --> K
    DNS -. "refreshed every 2s" .-> P
    P -- "proxied, streamed" --> V1
    P --> V2
    LG -. "cache counters from /metrics<br/>before and after each run" .-> V1
    LG -.-> V2
```

The router extracts the prompt text (for chat requests, the messages concatenated in order), splits it into 128-character chunks, and hashes each chunk together with the hash of everything before it. Two prompts share the hash of chunk i only if they share the whole prefix up to chunk i. The cache-aware policy walks these hashes through a table that maps each hash to the replica that last served it, picks the replica with the deepest match, and falls back to the replica with the fewest in-flight requests when nothing matches. The hybrid policy also leaves the matched replica when its in-flight count exceeds the least-busy replica's by at least 4 and by at least 1.5x. The routing logic is covered by unit tests in [`tests/`](tests/).

I did not test more than 2 replicas, tuning the hybrid thresholds, and workloads dominated by one very popular prompt (the hotspot case the hybrid policy is designed for).

## Results

**With 64 or 128 distinct system prompts, cache-aware routing served 13–16 percentage points more prompt tokens from cache than round-robin (+12.6 at 64, +16.3 at 128) and had a 33–42% lower median time to first token (42% lower at 64, 33% lower at 128).** With 4 or 16 prompts the hit-rate gain was small (+1.3 and +4.3 percentage points). Median time to first token was 17% lower at 4 prompts and 11% lower at 16, but at both sizes the per-run ranges of the two policies overlap, so those latency gains are within run-to-run noise.

All results are from 2 replicas on CPU (Apple Silicon, kind), Qwen2.5-0.5B-Instruct, 3 runs per configuration.

The workload is multi-turn chat on 2 replicas, with about 0.8 new sessions per second for 2 minutes, 3 turns per session, and a ~420-token system prompt drawn from N distinct prompts. Each configuration was run 3 times. Lines show the mean, and the faint dots show the individual runs.

I held think time and reply length fixed and varied the number of distinct system prompts, because that controls cache pressure directly. I capped replies at 8 tokens because CPU decoding is slow enough to swamp the prefill time that routing affects. I report hit rate as well as latency because it measures the mechanism directly, and it doesn't drift with host speed the way latency did between sessions.

**How hit rate is measured.** Before and after each run, the load generator reads vLLM's `prefix_cache_queries_total` and `prefix_cache_hits_total` counters from every replica. Both count tokens. The run's hit rate is total hits divided by total queries, summed over both replicas. In every run of the final dataset the query count equals vLLM's `prompt_tokens_total`, so "cache hit rate" and "fraction of prompt tokens served from cache" are the same number. The table shows the mean of the 3 runs' hit rates, and percentage-point gains are differences between those means.

![Prefix cache hit rate](results/figures/final-hit-rate.png)

![Median time to first token](results/figures/final-ttft-p50.png)

| System prompts | Policy | Cache hit rate (% of prompt tokens) | TTFT p50 | TTFT p95 |
|---|---|---|---|---|
| 4 | Round-robin | 78.0% | 2.54s | 5.07s |
| 4 | Cache-aware | 79.3% | 2.11s | 4.05s |
| 4 | Hybrid | 78.0% | 2.40s | 4.96s |
| 16 | Round-robin | 72.0% | 3.29s | 6.96s |
| 16 | Cache-aware | 76.3% | 2.94s | 5.68s |
| 16 | Hybrid | 74.0% | 4.72s | 11.12s |
| 64 | Round-robin | 53.9% | 7.20s | 14.80s |
| 64 | Cache-aware | **66.5%** | **4.20s** | **8.74s** |
| 64 | Hybrid | 64.9% | 5.67s | 12.66s |
| 128 | Round-robin | 43.9% | 9.14s | 21.65s |
| 128 | Cache-aware | **60.2%** | **6.12s** | 14.11s |
| 128 | Hybrid | 59.8% | 7.02s | **13.26s** |

These are means of 3 runs. The per-run ranges are in [`results/final-summary.md`](results/final-summary.md), and the tail-latency chart is [`results/figures/final-ttft-p95.png`](results/figures/final-ttft-p95.png).

**What the results show**

- **The benefit comes from not duplicating the cache.** Round-robin eventually stores every system prompt on both replicas, so together they hold no more distinct prompts than one replica does. Cache-aware routing splits the prompts between the replicas, which roughly doubles the effective cache size. With 4 or 16 prompts (about 2k–7k tokens of system prompt), every prompt fits in each replica's ~43k-token cache, and the hit-rate gap is small (+1.3 and +4.3 percentage points). At 64 prompts the system prompts alone are about 27k tokens, and together with the active conversation histories they put the cache under pressure. The hit-rate gap opens to +12.6 percentage points at 64 and +16.3 at 128.
- **Small prompt sets gain little.** At 4 prompts both replicas already cache every system prompt under round-robin, so routing can only save the conversation-history part of each prompt. The 17% lower median latency there comes with overlapping per-run ranges, cache-aware was faster in 2 of the 3 paired runs, and the slowest round-robin run is one flagged as possibly disturbed by other work on the host ([`results/NOTES.md`](results/NOTES.md)).
- **Hit rate is the most stable measurement.** Repeated runs agree within 1–5 percentage points, and an earlier single-repeat experiment (`exp3`) gave nearly the same values. Latency moved by up to 1.5–2x between sessions on the same host, so compare latencies within this table, not across experiments.
- **The hybrid policy did not pay off here.** Its hit rate is close to cache-aware's, but its median latency was higher at 16 and 64 prompts in every run. The likely cause is that it sends a request away from its cached replica when there is a momentary load imbalance, and so pays for a full prefill. This has not been confirmed. The workload has no single dominant prompt, which is the hotspot case the hybrid policy is designed for, so this setup does not test where it should help.

**Caveats.** These runs used a CPU only, a 0.5B model, 2 replicas, and 3 runs per configuration. On a CPU, prefill is slow, so a cache miss costs more than it would on a GPU and the latency gaps are likely wider. The GPU re-run is in the next section. Two setup choices there are deliberate and could explain differences from these numbers. The router table size (`CHUNKS_PER_BACKEND`) is kept identical to the CPU run, and all GPU replicas, the router and the load generator are placed in one zone so network distance stays small and equal across replicas.

**A lesson from the benchmarking.** My first experiment made the hybrid policy look much worse under heavy load. When I re-ran it with the policy order reversed, whichever policy ran last in a block was slowest, regardless of which policy it was. After that, I rotated the order and paused between runs. The full experiment log is in [`results/NOTES.md`](results/NOTES.md).

## Results on GPU

**On GPU the hit-rate gain held, but the latency gain only showed up at 128 prompts.** With 128 distinct system prompts, cache-aware routing served 83.4% of prompt tokens from cache against 66.8% for round-robin (+16.6 percentage points, against +16.3 on CPU), and its median time to first token was 69% lower (0.14s against 0.45s). From 4 to 64 prompts every policy had a median time to first token between 0.11s and 0.13s.

The setup follows the CPU run as closely as it can on different hardware. 2 replicas of Qwen2.5-7B-Instruct, one NVIDIA A10 each, on the NRP Nautilus cluster, with the router and load generator in the same zone. Each replica's KV cache is capped at the CPU run's 43,680 tokens, so the cache comes under pressure at the same prompt counts. The workload is the same apart from the session rate. A calibration sweep found median latency jumping between 16 and 32 new sessions per second, so the runs use 16, just below that jump, as 0.8 was on CPU. Each configuration was run 3 times with the policy order rotated, as on CPU. Setup and decisions are in [`gpu/PLAN.md`](gpu/PLAN.md) and the run notes in [`results/NOTES.md`](results/NOTES.md).

![Prefix cache hit rate on GPU](results/figures/gpu2r-hit-rate.png)

![Median time to first token on GPU](results/figures/gpu2r-ttft-p50.png)

| System prompts | Policy | Cache hit rate (% of prompt tokens) | TTFT p50 | TTFT p95 |
|---|---|---|---|---|
| 4 | Round-robin | 87.8% | 0.12s | 0.17s |
| 4 | Cache-aware | 91.3% | 0.11s | 0.15s |
| 4 | Hybrid | 90.6% | 0.12s | 0.17s |
| 16 | Round-robin | 87.5% | 0.12s | 0.18s |
| 16 | Cache-aware | 91.2% | 0.11s | 0.15s |
| 16 | Hybrid | 90.3% | 0.11s | 0.16s |
| 64 | Round-robin | 84.6% | 0.13s | 0.24s |
| 64 | Cache-aware | **90.1%** | **0.11s** | **0.18s** |
| 64 | Hybrid | 87.3% | 0.12s | 0.25s |
| 128 | Round-robin | 66.8% | 0.45s | 1.85s |
| 128 | Cache-aware | **83.4%** | **0.14s** | **0.33s** |
| 128 | Hybrid | 77.6% | 0.21s | 0.52s |

These are means of 3 runs. The per-run ranges are in [`results/gpu2r-summary.md`](results/gpu2r-summary.md). 2 of 207,144 requests failed.

**What the GPU results show**

- **The cache mechanism carries over, but cache pressure starts later.** Cache-aware's hit-rate lead grows with the number of prompts on GPU as it did on CPU, and at 128 prompts it is almost the same size (+16.6 against +16.3 percentage points). At 64 prompts it is much smaller (+5.5 against +12.6). A likely reason is the block size below. With 16-token blocks less of each replica's cache is lost to partly filled blocks, so the same 43,680 tokens hold more prompts and round-robin's duplication only starts to hurt at 128. This has not been tested directly.
- **A cache miss is cheap on GPU until the replicas start to queue.** At 64 prompts round-robin misses 5.5 points more of the prompt tokens, but prefill on an A10 is fast enough that this barely shows in latency. At 128 prompts round-robin's hit rate falls to 67% and its median and tail latency rise sharply, while cache-aware stays close to its 4-prompt latency. On CPU, where a miss is expensive, the latency gap was already large at 64 prompts.
- **Round-robin's tail latency at 128 prompts is noisy.** Its three runs had a p95 between 0.75s and 3.79s. Cache-aware's three runs were within 0.02s of each other.
- **Hybrid again trails cache-aware** at 64 and 128 prompts, in both hit rate and latency.
- **Hit rates are higher than on CPU in every configuration, most likely because of vLLM's cache block size.** vLLM only reuses whole blocks of cached tokens. Neither setup sets the block size, so the CPU backend used its default of 128 tokens and the GPU used 16 (vLLM v0.31.0 source). The uncached tail of each prompt averages about half a block, which is about 13.4 percentage points of a 477-token prompt with 128-token blocks and 1.7 with 16-token blocks. That predicts a gap of about 11.7 points, and the measured gap at 4 prompts, where the cache is not under pressure, is 9.8 (87.8% against 78.0% for round-robin). So compare policies within a table rather than hit rates across the two tables.

The chart below puts the two runs side by side as cache-aware relative to round-robin, so the 50 times difference in absolute latency drops out. The dashed line marks no difference.

![Cache-aware against round-robin, CPU and GPU](results/figures/compare-final-gpu2r.png)

**A router table sized to the cache.** The router's table holds a fixed number of prompt chunks per replica, shared between the replicas (`CHUNKS_PER_BACKEND=1300`, the same as on CPU), which holds fewer tokens than each vLLM cache. In a separate session with the table raised to 2,500, cache-aware at 128 prompts reached an 88.4% hit rate (against 83.4%) and a p95 time to first token of 0.21s (against 0.33s), with little change at 64 prompts. Round-robin, which does not use the table, gave the same hit rates as in the main run, a check that results are consistent across sessions. Details are in [`results/gpu2r-t2500-summary.md`](results/gpu2r-t2500-summary.md) and [`results/NOTES.md`](results/NOTES.md).

**Capacity.** The latency gain above comes from one load level, so a separate sweep at 128 prompts raised the rate from 8 to 24 new sessions per second, 2 runs per point. Round-robin's p95 time to first token jumps between 12 and 16 sessions per second (from 0.44s to 4 to 8s). Cache-aware's stays under 0.6s with no failed requests up to 20 and jumps between 20 and 24. At its best cache-aware completed 55 requests per second against round-robin's 40, about 40% more from the same 2 GPUs. The recorded vLLM metrics put the queues on the replicas. At 20 sessions per second each round-robin replica had up to 233 requests waiting and each cache-aware replica none. The rates are 4 apart, so each jump is only located to within that range. Full numbers are in [`results/NOTES.md`](results/NOTES.md).

![Requests completed and tail latency against session rate](results/figures/gpucap-capacity.png)

**GPU caveats.** One model, 2 replicas and 3 runs per configuration, on a shared cluster where other users' work runs on the same nodes. The two replicas ran on different nodes in the same zone. A 4-replica run is planned.

## Setup

Runs locally on [kind](https://kind.sigs.k8s.io/) on an Apple Silicon Mac (CPU only), with Docker Desktop given ~12GB of memory.

I ran this on a laptop rather than on rented GPUs to keep the cost at zero and to make every experiment easy to rerun. The routing question doesn't depend on the hardware, since duplicated prefixes waste cache whether that cache lives in CPU or GPU memory, and hit rate measures that directly. On a CPU, prefill is slow, so a cache miss costs more and the latency gaps are probably wider than they would be on a GPU. The hit-rate results should carry over more closely than the absolute latencies.

| Component | Choice |
|---|---|
| Cluster | kind, single node |
| Inference server | `vllm/vllm-openai-cpu:v0.31.0-arm64` |
| Model | Qwen2.5-0.5B-Instruct |
| Replicas | 2 |

```bash
mkdir -p hf-cache
kind create cluster --config kind-config.yaml
kind load docker-image vllm/vllm-openai-cpu:v0.31.0-arm64 --name vllm
kubectl apply -f vllm-deployment.yaml -f vllm-service.yaml
kubectl rollout status deployment/vllm

# Router
docker build -t vllm-router:dev router/
kind load docker-image vllm-router:dev --name vllm
kubectl apply -f router-deployment.yaml
kubectl port-forward svc/router 8080:8080   # then send OpenAI-style requests to localhost:8080
```

The routing policy is set with the `POLICY` environment variable in `router-deployment.yaml` (`round_robin`, `cache_aware`, or `hybrid`). The cache-aware policy matches prompts in chained-hash chunks of `CHUNK_CHARS` characters (default 128) and keeps a table of `CHUNKS_PER_BACKEND` chunks per replica, shared between the replicas, which is about one replica's KV cache each when traffic is spread evenly. The hybrid policy leaves the cached replica only when its in-flight count exceeds the least-busy replica's by at least `MIN_GAP` requests (default 4) and by at least a factor of `MIN_RATIO` (default 1.5).

The router adds an `x-routed-to` response header naming the replica that served each request, and `GET /stats` shows the current replicas, in-flight counts, and routing table size.

### Running experiments

The load generator (`loadgen/`) simulates chat users and runs inside the cluster as a Kubernetes Job. I ran it in the cluster because `kubectl port-forward` hung under concurrent load. New sessions arrive at a fixed average rate (a Poisson process), regardless of how fast the system responds, so overload shows up as rising latency rather than as reduced load. Within a session, each turn waits for the previous reply and resends the whole conversation, which produces the multi-turn prefix reuse the router targets. Each run warms up every replica first, and it puts a fresh run ID into its system prompts so that prefixes cached by earlier runs can't produce hits.

```bash
docker build -t vllm-loadgen:dev loadgen/
kind load docker-image vllm-loadgen:dev --name vllm

# ./run-experiment.sh <policy> <name> [VAR=value ...]
./run-experiment.sh cache_aware shared-4 SESSION_RATE=0.3 N_SYSTEM_PROMPTS=4 TURNS=3
```

The script restarts the router with the chosen policy, so every run starts with an empty routing table, and writes one CSV row per request to `results/<name>-<policy>.csv`. Each row records the session, turn, prompt length, the replica that served it, time-to-first-token, and total latency. The workload is controlled by `SESSION_RATE`, `DURATION`, `N_SYSTEM_PROMPTS`, `SYSTEM_PROMPT_CHARS`, `TURNS`, `USER_MSG_CHARS`, `THINK_TIME`, and `MAX_TOKENS`.

### Monitoring

The router exports Prometheus metrics at `/metrics`. They cover requests per replica, labelled by why that replica was chosen (prefix match, no match, or the hybrid policy leaving an overloaded replica), plus the router's time to first byte and in-flight requests. vLLM exports its own prefix cache counters. `monitoring/` holds a minimal Prometheus (one pod, scraping every 5 seconds) and a Grafana with a four-panel dashboard showing cache hit rate, time to first byte, requests per replica, and routing decisions.

```bash
kubectl apply -f monitoring/prometheus.yaml
kubectl create configmap grafana-dashboard --from-file=monitoring/dashboard.json
kubectl apply -f monitoring/grafana.yaml
kubectl port-forward svc/grafana 3000   # then open http://localhost:3000
```

The two pods need about 1GB of memory between them. The benchmark numbers in this README come from the load generator, not from the dashboard.

GPU runs on the shared cluster don't run Prometheus there. Instead, during each run the sweep pod reads `/metrics` from the router and every vLLM replica every 5 seconds and saves the readings with the run's results (`gpu/scripts/scrape_metrics.py`). `gpu/fetch-results.sh` copies them to `results/metrics/`, and `monitoring/backfill.sh` loads them into the local Prometheus, so the same dashboard shows a GPU run after the fact. Set the dashboard's time range to the one the script prints.

```bash
./monitoring/backfill.sh results/metrics/*.prom.gz
```

### Tests

The routing logic and the load generator have unit tests that run without a cluster or a model. The load generator's tests use a fake vLLM cluster and check the parts every result depends on. Hit rate is computed from the run's own token counts, time to first token waits for the first generated text, each turn resends the whole conversation, warmup traffic is left out, each run gets fresh system prompts, and sessions arrive on schedule however slow the replicas are. Other tests cover failures, such as a temporary DNS error, a reply that breaks off partway, and a replica that restarts or disappears during a run. CI runs the tests and `ruff` on every push and pull request.

```bash
pip install -r requirements-dev.txt
ruff check . && pytest
```

### Notes on running vLLM on CPU in Kubernetes

These settings were needed to fit two replicas in ~12GB. Each is explained in `vllm-deployment.yaml`.

- **Image version.** `v0.32.0-arm64` crashes on the first request on arm64 CPU, so the image is pinned to `v0.31.0`.
- **Shared memory.** vLLM needs more than the container default of 64MB of `/dev/shm`, so a memory-backed `emptyDir` is mounted there.
- **Thread count.** `OMP_NUM_THREADS` must match the CPU limit. Otherwise vLLM sizes its thread pool to the host's cores and gets throttled by the cgroup CPU quota.
- **No compilation.** `--enforce-eager` skips torch.compile, whose startup memory peak exceeds the per-pod limit.
- **Single process.** `--distributed-executor-backend=uni` runs the model in the engine process rather than a separate worker process, which saves ~1.5GB per pod.
- **Small KV cache.** `--kv-cache-memory-bytes` is set to 512MB (about 43k tokens).
- **Recreate strategy.** A rolling update would briefly need a third pod, which doesn't fit.

Measured memory is ~4.6GiB per pod.
