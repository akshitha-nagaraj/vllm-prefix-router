"""Stop the vLLM replicas once they have been idle too long, so they free their GPUs.

    python3 idle_exit.py <pid of replica 0> <pid of replica 1> ...

Replica i listens on port 8000+i (see vllm-run.sh). With SESSION_REPLICAS set,
the session's other replicas run in other pods, found through the headless
Service PEERS_HOST. Once this pod's replicas are ready, it waits up to
PAIR_TIMEOUT seconds for SESSION_REPLICAS replicas in all. If they don't come,
it stops its replicas and writes the reason to /tmp/pair-timeout (vllm-run.sh
then exits 42 and the Job retries the pod), so a lone replica doesn't hold a GPU.

Once all are ready it polls /metrics of every replica in the session. Activity
means a finished request since the last poll, or a request running or waiting,
on any replica. This pod's replicas are stopped (SIGTERM) when:
  - none has served a request FIRST_REQUEST_TIMEOUT seconds after all became
    ready (the sweep never came), or
  - they have served requests before, then seen none for IDLE_TIMEOUT seconds
    (the sweep finished or died).
Before stopping, it writes the reason to /tmp/idle-exit for vllm-run.sh.

It also prints a "=== usage" line about every USAGE_SECONDS with the container's
CPU and memory (from cgroup v2) and each GPU's utilization and memory, so requests
can be sized from measurements without anyone running kubectl top. memory_mib
includes page cache (the weights read from disk), which the kernel can reclaim;
anon_mib is the part it cannot.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request

PIDS = [int(p) for p in sys.argv[1:]]
URLS = [f"http://localhost:{8000 + i}/metrics" for i in range(len(PIDS))]
POLL = float(os.environ.get("IDLE_POLL_SECONDS", "15"))
IDLE_TIMEOUT = float(os.environ.get("IDLE_TIMEOUT", "600"))
FIRST_REQUEST_TIMEOUT = float(os.environ.get("FIRST_REQUEST_TIMEOUT", "1800"))
MARKER = os.environ.get("IDLE_MARKER", "/tmp/idle-exit")
PAIR_MARKER = os.environ.get("PAIR_MARKER", "/tmp/pair-timeout")
SESSION_REPLICAS = int(os.environ.get("SESSION_REPLICAS", "0")) or len(PIDS)
PEERS_HOST = os.environ.get("PEERS_HOST", "vllm")
PAIR_TIMEOUT = float(os.environ.get("PAIR_TIMEOUT", "900"))
OWN_IP = os.environ.get("POD_IP", "")
USAGE_SECONDS = float(os.environ.get("USAGE_SECONDS", "30"))
CGROUP = "/sys/fs/cgroup"


def metric(text: str, name: str) -> float:
    """Sum of a metric over all its label sets."""
    return sum(float(v) for v in re.findall(rf"^vllm:{name}(?:{{[^}}]*}})? (\S+)$", text, re.M))


def cpu_usec() -> float | None:
    try:
        with open(f"{CGROUP}/cpu.stat") as f:
            return float(re.search(r"^usage_usec (\d+)", f.read(), re.M).group(1))
    except (OSError, AttributeError):
        return None


def usage_line(cpu_m: float | None) -> str:
    try:
        with open(f"{CGROUP}/memory.current") as f:
            mem = f"{int(f.read()) / 2**20:.0f}"
        with open(f"{CGROUP}/memory.stat") as f:
            anon_bytes = int(re.search(r"^anon (\d+)", f.read(), re.M).group(1))
        anon = f"{anon_bytes / 2**20:.0f}"
    except (OSError, AttributeError):
        mem = anon = "?"
    try:
        rows = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.split("\n")
        gpus = [r.split(", ") for r in rows if r.strip()]
        gpu = " ".join(f"gpu{i}_util_pct={u} gpu{i}_mem_mib={m}" for i, (u, m) in enumerate(gpus))
    except (OSError, subprocess.SubprocessError, ValueError):
        gpu = "gpu=?"
    cpu = "?" if cpu_m is None else f"{cpu_m:.0f}"
    return f"=== usage cpu_millicores={cpu} memory_mib={mem} anon_mib={anon} {gpu}"


def peer_urls() -> list[str] | None:
    """/metrics of the session's replicas in other pods, or None if the Service
    doesn't list SESSION_REPLICAS ready pods yet. Its DNS name resolves to ready
    pods only, and each pod here runs len(PIDS) replicas."""
    if SESSION_REPLICAS <= len(PIDS):
        return []
    try:
        ips = {i[4][0] for i in socket.getaddrinfo(PEERS_HOST, 8000, type=socket.SOCK_STREAM)}
    except socket.gaierror:
        return None
    if len(ips) * len(PIDS) < SESSION_REPLICAS:
        return None
    return [f"http://{ip}:{8000 + i}/metrics" for ip in sorted(ips - {OWN_IP}) for i in range(len(PIDS))]


def stop(reason: str, marker: str = MARKER):
    with open(marker, "w") as f:
        f.write(reason + "\n")
    print(f"idle_exit: {reason}; stopping all replicas", flush=True)
    for pid in PIDS:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    sys.exit(0)


def main():
    own_ready_at = None  # when this pod's replicas first answered
    peers = None  # the other pods' replica URLs, once all replicas are ready
    ready_at = None  # when every replica in the session was ready
    last_active = None  # last poll that saw activity
    served = None  # finished requests (all replicas) at the previous poll
    last_usage, last_cpu = time.monotonic(), cpu_usec()
    while True:
        time.sleep(POLL)
        now = time.monotonic()
        if now - last_usage >= USAGE_SECONDS:
            cpu = cpu_usec()
            cpu_m = (cpu - last_cpu) / 1e3 / (now - last_usage) if None not in (cpu, last_cpu) else None
            print(usage_line(cpu_m), flush=True)
            last_usage, last_cpu = now, cpu
        try:
            for pid in PIDS:
                os.kill(pid, 0)
        except ProcessLookupError:
            return  # a replica exited on its own; vllm-run.sh stops the rest
        try:
            texts = [urllib.request.urlopen(url, timeout=10).read().decode() for url in URLS]
        except OSError:
            continue  # still loading the model
        now = time.monotonic()
        own_ready_at = own_ready_at or now
        if peers is None:
            peers = peer_urls()
            if peers is None:
                if now - own_ready_at > PAIR_TIMEOUT:
                    stop(f"the other replicas were not ready {PAIR_TIMEOUT:.0f}s after this one",
                         PAIR_MARKER)
                continue
            print(f"=== all {SESSION_REPLICAS} replicas ready", flush=True)
        for url in peers:
            try:  # a peer that stopped answering is the sweep's problem, not ours
                texts.append(urllib.request.urlopen(url, timeout=10).read().decode())
            except OSError:
                pass
        ready_at = ready_at or now
        done = sum(metric(t, "request_success_total") for t in texts)
        busy = sum(metric(t, "num_requests_running") + metric(t, "num_requests_waiting") for t in texts)
        if busy > 0 or done > (served if served is not None else 0):
            last_active = now
        served = done
        if last_active is None:
            if now - ready_at > FIRST_REQUEST_TIMEOUT:
                stop(f"no request in {FIRST_REQUEST_TIMEOUT:.0f}s after becoming ready")
        elif now - last_active > IDLE_TIMEOUT:
            stop(f"no request in the last {IDLE_TIMEOUT:.0f}s")


if __name__ == "__main__":
    main()
