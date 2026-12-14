"""Record Prometheus metrics during one sweep run, for loading into a local Prometheus later.

Runs next to the load generator in the sweep pod (gpu/scripts/sweep.sh), so no Prometheus
has to run on the cluster. Every INTERVAL seconds it reads /metrics from the run's router
and from every vLLM replica, and appends each reading to a gzip file as

    ### <unix time> <labels to add>
    <the /metrics text, unchanged>

monitoring/backfill.py turns these files into Prometheus blocks. It stops cleanly on SIGTERM.

    python3 scrape_metrics.py OUT.prom.gz ROUTER_URL VLLM_HOST VLLM_PORTS RUN POLICY
"""
import gzip
import signal
import socket
import sys
import time

import httpx

INTERVAL = 5.0

out, router, vllm_host, vllm_ports, run, policy = sys.argv[1:7]
common = f'run="{run}",policy="{policy}"'
targets = [(f"{router}/metrics", f'app="router",pod="router-{policy.replace("_", "-")}",{common}')]
ips = sorted({i[4][0] for i in socket.getaddrinfo(vllm_host, 8000, type=socket.SOCK_STREAM)})
for i, addr in enumerate(f"{ip}:{port}" for ip in ips for port in vllm_ports.split(",")):
    # Label replicas vllm-0, vllm-1, ... (sorted by address), so runs line up on the dashboard.
    targets.append((f"http://{addr}/metrics", f'app="vllm",pod="vllm-{i}",{common}'))

stop = False


def on_term(*_):
    global stop
    stop = True


signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGINT, on_term)

with httpx.Client(timeout=4.0) as client:
    next_at = time.monotonic()
    while not stop:
        chunks = []
        for url, labels in targets:
            try:
                r = client.get(url)
                r.raise_for_status()
            except httpx.HTTPError:
                continue  # a missed reading is a gap in the graph, not a failed run
            chunks.append(f"### {time.time():.3f} {labels}\n{r.text}")
        if chunks:
            # One gzip member per reading, so a file cut short still decompresses up to it.
            with gzip.open(out, "at") as f:
                f.write("".join(chunks))
        next_at += INTERVAL
        while not stop and time.monotonic() < next_at:
            time.sleep(0.2)
