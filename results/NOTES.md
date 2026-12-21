# Results notes

One CSV per run, named `<experiment>-<policy>.csv`, with one row per request. See the README for the columns. GPU runs are gzipped (`.csv.gz`) because they have many more requests, and `results/analyze.py` reads either.

## Calibration (`calib-*`, `calib8-*`)

Round-robin only. These runs locate the load level where latency starts climbing, using 4 system prompts, 3 turns, and 2s think time.

- `calib-*`: 32-token replies. Total latency jumps between 0.4 and 0.8 sessions/s.
- `calib8-*`: 8-token replies, the setting used for the experiments. The jump moves to between 0.8 and 1.6 sessions/s.

Even at low load, round-robin got about 75% prefix-cache hits with 4 system prompts, because each replica caches all four after a few requests.

## Experiment 1: load sweep (`exp1-*`)

Sweeps `SESSION_RATE` over 0.4, 0.8, 1.2, and 1.6, with `N_SYSTEM_PROMPTS=4`, `TURNS=3`, `THINK_TIME=2`, `MAX_TOKENS=8`, and `DURATION=120`. There are 2 repeats, with `SEED` set to the repeat number. Policies within a repeat share the seed, so they see the same arrival pattern.

**Known problems:**

- `exp1-rate0.8-rep2-cache_aware` and `exp1-rate0.8-rep2-hybrid` are **contaminated**. The host Mac idle-slept and a Time Machine backup started during these runs. Exclude them.
- **Run order was fixed:** round-robin, then cache-aware, then hybrid, at every rate. Any drift over a block therefore lands on hybrid. `ordercheck-*` re-runs rate 1.2 in reverse order to test this.

**Observations:**

- Affinity works as intended: cache-aware and hybrid send 94–100% of follow-up turns to the same replica as the previous turn, against about 50% for round-robin.
- At 4 system prompts, the time-to-first-token differences are mostly within run-to-run noise. Round-robin already hits on the system prompt everywhere, so routing can only save the conversation-history part of each prompt (about 100–200 tokens).

## Run-order check (`ordercheck-*`)

This re-runs rate 1.2 with the repeat-1 seed in reverse order: hybrid, then cache-aware, then round-robin.

| Policy | Original order (TTFT p50 / p95) | Reversed order (TTFT p50 / p95) |
|---|---|---|
| round-robin | 4.43 / 7.65 s (ran 1st) | 5.61 / 9.59 s (ran 3rd) |
| cache-aware | 4.28 / 8.20 s (ran 2nd) | 4.04 / 7.63 s (ran 2nd) |
| hybrid | 7.20 / 17.08 s (ran 3rd) | 4.49 / 9.24 s (ran 1st) |

**Position in the block matters more than the policy.** Whichever policy ran last was slowest. Hybrid's apparent weakness at high load in `exp1` is mostly a run-order artifact, so the `exp1` comparisons at 1.2 and 1.6 are not reliable. The cause of the drift is not yet known; host thermal throttling under sustained load is one candidate. Later experiments rotate the policy order between blocks and pause between runs.

## Experiment 2: prompt-diversity sweep (`exp2-*`)

Sweeps `N_SYSTEM_PROMPTS` over 4, 16, 64, and 128 at `SESSION_RATE=0.8`. Everything else matches exp1: `TURNS=3`, `THINK_TIME=2`, `MAX_TOKENS=8`, `DURATION=120`, and 2 repeats. The policy order rotates between blocks, and each run is followed by a 60s pause. The host did not sleep, and no pod restarted.

| N | Policy | TTFT p50 rep1 / rep2 (s) | TTFT p95 rep1 / rep2 (s) | Mean TTFT, turn 0 / turns 1–2 (s) |
|---|---|---|---|---|
| 4 | round-robin | 2.46 / 1.58 | 14.59 / 2.70 | 2.21 / 3.51 |
| 4 | cache-aware | 10.78 / 1.85 | 24.34 / 3.54 | 4.99 / 7.59 |
| 4 | hybrid | 1.88 / 1.77 | 3.42 / 3.51 | 1.88 / 1.97 |
| 16 | round-robin | 2.71 / 2.14 | 4.88 / 4.90 | 2.71 / 2.63 |
| 16 | cache-aware | 2.59 / 2.99 | 4.54 / 5.18 | 2.87 / 2.96 |
| 16 | hybrid | 2.96 / 2.58 | 5.97 / 4.79 | 2.85 / 3.03 |
| 64 | round-robin | 4.56 / 3.98 | 7.97 / 8.93 | 4.89 / 4.31 |
| 64 | cache-aware | 2.66 / 3.00 | 5.09 / 6.26 | 3.19 / 2.96 |
| 64 | hybrid | 4.64 / 3.12 | 9.34 / 6.15 | 4.15 / 4.21 |
| 128 | round-robin | 5.40 / 5.08 | 12.70 / 12.01 | 6.30 / 5.90 |
| 128 | cache-aware | 4.94 / 3.89 | 10.84 / 8.21 | 5.39 / 4.71 |
| 128 | hybrid | 4.98 / 3.87 | 9.95 / 8.80 | 5.28 / 4.76 |

**Anomaly:** the `exp2-n4-rep1` round-robin and cache-aware runs were the first two runs of the sweep, after about 30 minutes idle. Their tail latency is several times that of every other N=4 run, including rep 2 of the same policies. The cause is unknown. Treat N=4 as rep 2 only.

**Observations:**

- **N=4 and N=16:** no meaningful difference between policies. All system prompts fit in each replica's cache, so round-robin hits on them too.
- **N=64:** cache-aware is clearly better, and consistently so in both repeats. p50 TTFT is 2.7–3.0s against 4.0–4.6s for round-robin, and p95 is 5.1–6.3s against 8.0–8.9s.
- **N=128:** cache-aware and hybrid both beat round-robin, but by less. p50 is about 15–25% lower and p95 about 15–30% lower.
- **Mechanism (hypothesis):** the gap opening at N=64 and narrowing at N=128 suggests cache duplication. Round-robin copies every system prompt onto both replicas, while cache-aware routing splits them. This was inferred from latency only, because per-run cache hits were not recorded in exp2. An earlier estimate of ~750 tokens per system prompt was too high: measured, it is about 420 tokens. So 64 prompts are ~27k tokens, plus conversation histories, against a ~43k-token cache per replica. That is tighter than first claimed. `exp3-*` measures the hit rates directly.
- **Hybrid** matched cache-aware in rep 2 at N=64 but matched round-robin in rep 1. With `MIN_GAP=4` it may be spilling often enough to break the partitioning. This is unconfirmed.

## Experiment 3: measured cache hit rates (`exp3-*`)

Same settings as exp2 (`SESSION_RATE=0.8`, `SEED=1`), round-robin vs cache-aware only, one repeat. The load generator now reads each replica's vLLM prefix-cache counters before and after the run (`*.metrics.json`). Hit rate is the fraction of prompt tokens served from cache.

| N | Round-robin hit rate | Cache-aware hit rate | Round-robin TTFT p50 / p95 (s) | Cache-aware TTFT p50 / p95 (s) |
|---|---|---|---|---|
| 16 | 71.7% | 76.5% | 5.04 / 9.24 | 2.45 / 5.55 |
| 64 | 53.9% | 66.0% | 6.80 / 12.85 | 5.55 / 11.56 |
| 128 | 41.6% | 59.2% | 9.39 / 17.90 | 6.67 / 13.54 |

**Observations:**

- **Cache-aware routing has the higher hit rate at every N,** and the gap grows with prompt diversity: +5 points at 16, +12 at 64, and +18 at 128. This confirms that the latency advantage comes with more cache reuse.
- **This contradicts part of the exp2 hypothesis.** Exp2's latency gap narrowed at N=128, but the hit-rate gap keeps widening. Round-robin keeps losing cache to duplication even when neither policy fits the full working set.
- **Absolute latencies were 1.5–2x higher than in exp2** for the same settings. The host was on AC power, with no sleeps and no thermal warnings recorded; the cause is unknown, possibly other activity on the host during the day. Within-run comparisons still hold. Hit rate does not depend on host speed, which makes it the more robust metric of the two.
- The `N=16` latency gap (5.04s vs 2.45s p50) is much larger than the hit-rate gap suggests, and much larger than in exp2. Treat it as noise until it is repeated.

## Final dataset (`final-*`)

This is the dataset behind the README results. It sweeps `N_SYSTEM_PROMPTS` over 4, 16, 64, and 128 for all three policies, with 3 repeats (`SEED` = repeat number), giving 36 runs.

- **Settings:** `SESSION_RATE=0.8`, `DURATION=120`, `TURNS=3`, `THINK_TIME=2`, `MAX_TOKENS=8`.
- **Run order:** rotates between blocks, with a 60s pause after each run.
- **Cache counters:** recorded for every run.
- **Health:** no pod restarted during the sweep. One request failed out of all runs, in `final-n16-rep2-cache_aware`.

`results/analyze.py final` produces `final-summary.md` (mean and min–max per configuration) and the charts in `figures/`.

**Possible contamination:** chart-rendering tests ran in Docker on the host during `final-n4-rep1-round_robin`. Its latencies are the highest of the three N=4 round-robin repeats (p50 3.58s, against 2.30s and 1.74s). Its hit rate (78%) matches the other two. N=4 is not a configuration the conclusions depend on, so the run is kept but should be read with this in mind.

**Observations:**

- **Hit rate replicates exp3 closely.** The gap between cache-aware and round-robin is +1.3 points at N=4, +4.3 at 16, +12.6 at 64, and +16.3 at 128.
- **Latency:** at N=64 and N=128, no cache-aware run was slower than any round-robin run at p50.
- **Hybrid** was slower than cache-aware at p50 in every repeat at N=16 and N=64, with a similar hit rate. One untested explanation: spills to the other replica pay for a full prefill, and on CPU a full prefill is expensive enough to outweigh the queueing they avoid.

## GPU smoke test (`gpu-smoke-*`)

A pipeline check on NRP Nautilus, not a result. Round-robin, 2 replicas of Qwen2.5-7B-Instruct on NVIDIA A10s, `N_SYSTEM_PROMPTS=4`, `SESSION_RATE=1`, `DURATION=60`.

- **Placement was cross-country.** One replica ran in us-central (Nebraska), the other in us-east (Massachusetts), and the router in us-west. This is why later GPU runs pin every pod to one zone. Its latencies are not comparable to anything and should not be reported.
- **What it confirmed.** vLLM reported a KV cache of 43,680 tokens per replica, matching the CPU run's capacity. All 156 requests succeeded, split 78/78. The cache counters work, and queries equal prompt tokens, so hit rate means the same thing as on CPU.
- **The env file was recorded before the per-run format.** The namespace was redacted from it afterwards.

## GPU calibration (`gpucalib-*`)

Round-robin, 2 replicas of Qwen2.5-7B-Instruct, one pod with 2 NVIDIA A10s on one node in zone unl, routers and load generator in the same zone. Same workload as `calib8-*` (4 system prompts, 3 turns, 2s think time, 8-token replies), 120 seconds per run, on 2026-12-10.

| Sessions/s | Requests | TTFT p50 | TTFT p95 | Total p50 | Total p95 | Hit rate |
|---|---|---|---|---|---|---|
| 1 | 345 | 0.055s | 0.135s | 0.286s | 0.371s | 86.1% |
| 2 | 702 | 0.063s | 0.128s | 0.299s | 0.366s | 87.0% |
| 4 | 1,473 | 0.103s | 0.126s | 0.340s | 0.369s | 87.6% |
| 8 | 2,958 | 0.112s | 0.141s | 0.360s | 0.404s | 87.7% |
| 16 | 5,748 | 0.132s | 0.184s | 0.415s | 0.504s | 87.9% |

- **No knee yet.** Latency rises slowly up to 16 sessions/s, 10 to 20 times the CPU knee (between 0.8 and 1.6 sessions/s), with no jump like the one on CPU. Every request succeeded and the two replicas split the load evenly. Finding the knee needs higher rates (`gpu/runs/gpucalib2.txt`).
- **The load generator may limit the higher rates.** It is one Python process on 1 CPU, and at 16 sessions/s it already sends about 48 requests per second. Its CPU use was not measured. If it saturates, latency would rise because of the client, not the replicas.
- **Hit rate is higher than on CPU** (about 87% against about 75% for `calib8-*`). Most likely the cache block size, see `gpu2r-*` below.
- **Usage over the session.** CPU peaked at 2.8 of the 8 cores requested (median 0.3). Memory stayed near 21.7GB of 40Gi, of which only 5.4GB could not be reclaimed. Both GPUs reached 100% utilization during runs.

### Higher rates (`gpucalib-rate32/64/128-*`)

Same workload and policy, on 2026-12-16. Each replica was its own pod with 1 A10, 3 CPUs and 16Gi, on two different unl nodes. The second replica was ready 20 minutes after the first. The routers ran image `c8550a3` (the same routing plus `/metrics`), and the sweep recorded router and vLLM metrics every 5 seconds (`results/metrics/`).

| Sessions/s | Requests | Succeeded | TTFT p50 | TTFT p95 | Total p50 | Total p95 | Hit rate |
|---|---|---|---|---|---|---|---|
| 32 | 11,490 | 11,478 | 4.37s | 15.11s | 12.85s | 21.90s | 86.6% |
| 64 | 22,974 | 22,153 | 8.49s | 18.27s | 15.94s | 27.84s | 85.8% |
| 128 | 45,738 | 44,481 | 8.75s | 17.95s | 15.94s | 26.99s | 86.0% |

- **The knee is between 16 and 32 sessions/s.** Median total latency goes from 0.42s at 16 to 12.85s at 32. The pair completes about 50 requests per second at 32, 64 and 128 alike, so that is its capacity with 4 system prompts. At 16 sessions/s it already handled about 44 per second.
- **The replicas are the bottleneck.** Each vLLM replica had up to about 190 requests waiting at 32 sessions/s and about 300 at 64 and 128, with about 220 running. Runs meant to last 120 seconds took 229, 442 and 885 seconds to drain.
- **The load generator was also at its limit.** It used about 1 CPU (median 1,005 millicores at every rate, of 2 requested), which is all one Python process can use. With the replicas queueing hundreds of requests this does not change where the knee is, but rates above 16 sessions/s say little beyond that.
- **Failures above the knee.** 12 at 32, 821 at 64 and 1,257 at 128, mostly client timeouts (status 0) plus a few 502s from the router.
- **Usage per replica pod.** CPU peaked at 1.4 of 3 cores (median about 0.2, including the wait for the other replica). Memory sat near the 16Gi limit, but only about 2.8GB could not be reclaimed. GPU utilization reached 100% during runs.

## GPU G1, two replicas (`gpu2r-*`)

The GPU counterpart to `final-*`. Same workload, the same 4 prompt counts and 3 policies with 3 repeats, 36 runs, at `SESSION_RATE=16` (just below the 16 to 32 knee in `gpucalib-*`, as 0.8 was on CPU). Each replica was its own pod with 1 A10 and its KV cache capped at the CPU run's 43,680 tokens. Routers on image `c8550a3`, `CHUNKS_PER_BACKEND=1300` as on CPU. Run on 2026-12-16, from 05:56 to 07:52 UTC. The second replica was ready 10 minutes after the first. Policy order rotated between blocks, with a 60s pause after each run. `results/analyze.py gpu2r` produces `gpu2r-summary.md` and the charts in `figures/`.

- **Health.** 2 of 207,144 requests failed. No pod restarted. The load generator used a median of 0.17 to 0.22 CPU per run, far from its limit. GPU utilization was at 100% for most of each run, and vLLM CPU peaked under 0.5 cores.
- **Hit rate gap matches CPU.** Cache-aware over round-robin is +3.5 points at N=4, +3.7 at 16, +5.5 at 64 and +16.6 at 128. On CPU it was +1.3, +4.3, +12.6 and +16.3.
- **The latency gain is only large at N=128.** There round-robin has a TTFT p50 of 0.45s against 0.14s for cache-aware, and p95 1.85s against 0.33s. From N=4 to N=64 every policy is between 0.11s and 0.13s at p50. On CPU cache-aware was faster at N=64 as well (4.20s against 7.20s). A likely reason is that prefill on a GPU is cheap enough that the extra misses at N=64 do not add a queue, while at N=128 round-robin's hit rate drops to 67% and the replicas start to back up.
- **Round-robin at N=128 varies a lot between repeats** (p95 from 0.75s to 3.79s). Cache-aware's runs at N=128 sit within 0.02s of each other.
- **Hybrid is again behind cache-aware** at N=64 and N=128, in hit rate and latency, as on CPU. At N=128 it is 77.6% and 0.21s p50, against 83.4% and 0.14s.
- **Hit rates are higher than on CPU in every configuration**, as in calibration (for example 87.8% against 78.0% for round-robin at N=4). Most likely the cache block size. Neither setup sets `--block-size`, and in vLLM v0.31.0 the CPU backend defaults to 128 tokens (`vllm/platforms/cpu.py`) while the GPU uses the general default of 16 (`vllm/config/cache.py`). vLLM only reuses whole blocks, so each prompt loses on average about half a block. With about 477 tokens per prompt (prompt tokens over requests, the same on both) that is about 13.4 points at 128 and 1.7 at 16, a predicted gap of about 11.7 points against 9.8 measured at N=4. The block size was not confirmed from the GPU pods' logs, which were not saved.
- **The hit-rate gain at N=64 is smaller than on CPU** (+5.5 against +12.6), while at N=128 it is about the same. Possibly the same cause. With 16-token blocks less of the 43,680-token cache goes to partly filled blocks, so round-robin's duplication starts to hurt at a larger prompt count. Not tested. `results/analyze.py compare final gpu2r` draws both gains side by side.

## GPU G4, router table sized to the cache (`gpu2r-t2500-*`)

Same as `gpu2r-*` except the routers ran with `CHUNKS_PER_BACKEND=2500` instead of 1300 (recorded in each run's `env.txt`), so the router remembers about as many tokens as each vLLM cache holds. N=64 and 128 only, 3 policies, 3 repeats, 18 runs, on 2026-12-17 from 02:38 to 03:36 UTC. A separate experiment, compared with G1 but not merged with it. `results/analyze.py gpu2r-t2500` produces `gpu2r-t2500-summary.md`.

- **Health.** All 104,130 requests succeeded. One replica waited alone for the full 60 minutes on 2026-12-16 (ready at 21:59, gave its GPU back at 23:00) before the pair that ran was ready 1.5 minutes apart.
- **The larger table helps cache-aware at N=128.** Hit rate goes from 83.4% in G1 to 88.4%, TTFT p50 from 0.14s to 0.11s and p95 from 0.33s to 0.21s, with all three repeats within 0.3 points of each other. So in G1 the router's table was running out before the vLLM caches did at N=128.
- **Little change at N=64** (cache-aware 90.1% in G1, 90.4% here), where the smaller table was already enough.
- **Hybrid gains less** (77.6% to 80.6% at N=128) and still trails cache-aware.
- **Round-robin, which ignores the table, matches G1 in hit rate** (66.8% in G1, 66.9% here at N=128; 84.6% and 84.7% at N=64). Its N=128 p95 again varies a lot between repeats (0.72s to 5.03s, against 0.75s to 3.79s in G1), so tail latency for round-robin at N=128 is noisy across sessions while hit rate is not.

## GPU capacity sweep (`gpucap-*`)

Round-robin against cache-aware at N=128 on the same 2 replicas, at 8, 12, 16, 20 and 24 new sessions per second, 2 repeats (`SEED` = repeat), policy order alternating every block, otherwise as `gpu2r-*` (cache capped at 43,680 tokens, `CHUNKS_PER_BACKEND=1300`). Run on 2026-12-18 from 07:23 to 08:37 UTC, after about 5.5 hours waiting for A10s. No replica waited alone. `results/analyze.py capacity gpucap` draws `figures/gpucap-capacity.png`.

| Sessions/s | Policy | Hit rate | TTFT p50 | TTFT p95 | Failed | Completed per second |
|---|---|---|---|---|---|---|
| 8 | Round-robin | 68.8% | 0.13–0.14s | 0.30–0.31s | 0 | 20.0–21.5 |
| 8 | Cache-aware | 83.8–84.0% | 0.11s | 0.20s | 0 | 20.0–21.5 |
| 12 | Round-robin | 69.0–69.5% | 0.20–0.21s | 0.43–0.44s | 0 | 32.2–32.6 |
| 12 | Cache-aware | 84.2–84.5% | 0.12s | 0.25s | 0 | 32.4–32.7 |
| 16 | Round-robin | 62.0–67.3% | 0.37–1.56s | 4.05–7.70s | 0 | 38.9–40.1 |
| 16 | Cache-aware | 83.4–83.6% | 0.14–0.15s | 0.33–0.35s | 1 | 44.3–44.9 |
| 20 | Round-robin | 57.8–58.9% | 5.42–7.41s | 23.95–25.12s | 388–605 | 28.3–33.2 |
| 20 | Cache-aware | 82.0–82.5% | 0.21–0.22s | 0.51–0.52s | 0 | 54.9–55.4 |
| 24 | Round-robin | 56.6–57.1% | 10.78–10.97s | 29.25–29.33s | 516–779 | 30.8–31.4 |
| 24 | Cache-aware | 70.7–73.8% | 4.52–12.83s | 32.05–34.70s | 8–11 | 38.2–41.9 |

Ranges are across the 2 repeats. "Completed per second" is successful requests divided by the time until the last one finished, so it falls once a run has to drain a queue after the 120 seconds of arrivals.

- **Cache-aware holds up to a higher rate.** Round-robin's p95 time to first token jumps between 12 and 16 sessions/s (0.44s to 4 to 8s). Cache-aware's stays under 0.6s through 20 and jumps between 20 and 24. The highest tested rate with p95 under 1s and no failures is 12 for round-robin and 20 for cache-aware. The rates are 4 apart, so the knees are only located to within that.
- **Peak completed requests per second is about 40% higher with cache-aware.** 55.1 per second at 20 sessions/s (mean of 2 repeats), against round-robin's best of 39.5 at 16.
- **The queues are on the replicas.** At 16 sessions/s each round-robin replica had up to 87 requests waiting and at 20 up to 233 (vLLM's `num_requests_waiting`, from `results/metrics/`). Cache-aware had none waiting at either rate.
- **The load generator reached its 1 CPU only in already overloaded runs** (round-robin at 16 repeat 2, round-robin at 20 and 24, cache-aware at 24). Its median CPU was 0.3 or less in every run where the replicas kept up, so it does not explain the knees. Numbers from those overloaded runs say little beyond that they were overloaded.
- **Consistent with G1.** At 16 sessions/s round-robin's p50 was 0.37s and 1.56s here against 0.35s to 0.54s in `gpu2r-n128-*`, and cache-aware's was 0.14s to 0.15s against 0.13s to 0.15s. 16 sessions/s is already past round-robin's knee at N=128, which is why its tail latency varied so much in G1.

## Fixes made after the runs

Every result above was produced before a later review of the code, which found and fixed several failure-handling bugs. Each fix has a test. Two of the fixes change routing slightly.

- **Table eviction order.** A full table used to drop a prompt's first chunk first, which left the rest of that prompt unreachable. It now drops the last chunks first. A replay of the G1 workload in a simulation changed the share of requests matching their whole system prompt by 0.1 points at 128 prompts and not at all at 64.
- **Hybrid tie-break.** The hybrid policy's rotation between equally busy replicas advanced on every request, so with some arrival patterns new prompts all went to the same replica. It now rotates as cache-aware does. This only affects new prompts while the replicas are equally busy.

The other bugs would have shown up as missing or wrong results. A reply that broke off partway was recorded as a success, a run could crash before writing its CSV, and a replica restarting with the same IP gave a wrong hit rate. None of them affected the committed results. Every logged request failure matches a status 0 row, and no hit rate is outside 0 to 1.
