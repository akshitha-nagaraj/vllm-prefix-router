# gpu2r-t2500: summary

Mean across repeats, with the min–max range across repeats in brackets.

| System prompts | Policy | Runs | Cache hit rate (%) | TTFT p50 (s) | TTFT p95 (s) |
|---|---|---|---|---|---|
| 64 | Round-robin | 3 | 84.7 [84.7–84.8] | 0.12 [0.12–0.12] | 0.22 [0.22–0.23] |
| 64 | Cache-aware | 3 | 90.4 [90.4–90.4] | 0.11 [0.11–0.11] | 0.16 [0.15–0.16] |
| 64 | Hybrid | 3 | 87.5 [87.3–87.6] | 0.12 [0.12–0.12] | 0.23 [0.23–0.23] |
| 128 | Round-robin | 3 | 66.9 [64.9–69.0] | 0.39 [0.32–0.44] | 2.29 [0.72–5.03] |
| 128 | Cache-aware | 3 | 88.4 [88.3–88.6] | 0.11 [0.11–0.12] | 0.21 [0.20–0.21] |
| 128 | Hybrid | 3 | 80.6 [79.3–81.4] | 0.16 [0.15–0.18] | 0.41 [0.34–0.49] |
