"""Stop vLLM once it has been idle too long, so an idle replica frees its GPU.

    python3 idle_exit.py <vllm pid>

Polls vLLM's /metrics. Activity means a finished request since the last poll,
or a request running or waiting. vLLM is stopped (SIGTERM) when:
  - it has served no request at all for FIRST_REQUEST_TIMEOUT seconds after
    becoming ready (the sweep never came, or the other replica never got a GPU), or
  - it has served requests before, then seen none for IDLE_TIMEOUT seconds
    (the sweep finished or died).
Before stopping, it writes the reason to /tmp/idle-exit for vllm-run.sh.

It also prints a "=== usage" line about every USAGE_SECONDS with the container's
CPU and memory (from cgroup v2) and the GPU's utilization and memory, so requests
can be sized from measurements without anyone running kubectl top.
"""

import os
import re
import signal
import subprocess
import sys
import time
import urllib.request

PID = int(sys.argv[1])
URL = os.environ.get("IDLE_METRICS_URL", "http://localhost:8000/metrics")
POLL = float(os.environ.get("IDLE_POLL_SECONDS", "15"))
IDLE_TIMEOUT = float(os.environ.get("IDLE_TIMEOUT", "600"))
FIRST_REQUEST_TIMEOUT = float(os.environ.get("FIRST_REQUEST_TIMEOUT", "1800"))
MARKER = os.environ.get("IDLE_MARKER", "/tmp/idle-exit")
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
    except OSError:
        mem = "?"
    try:
        gpu = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip().replace(", ", " gpu_mem_mib=")
    except (OSError, subprocess.SubprocessError):
        gpu = "? gpu_mem_mib=?"
    cpu = "?" if cpu_m is None else f"{cpu_m:.0f}"
    return f"=== usage cpu_millicores={cpu} memory_mib={mem} gpu_util_pct={gpu}"


def stop(reason: str):
    with open(MARKER, "w") as f:
        f.write(reason + "\n")
    print(f"idle_exit: {reason}; stopping vLLM", flush=True)
    os.kill(PID, signal.SIGTERM)
    sys.exit(0)


def main():
    ready_at = None  # when /metrics first answered
    last_active = None  # last poll that saw activity
    served = None  # finished requests at the previous poll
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
            os.kill(PID, 0)
        except ProcessLookupError:
            return  # vLLM already exited on its own
        try:
            text = urllib.request.urlopen(URL, timeout=10).read().decode()
        except OSError:
            continue  # still loading the model
        now = time.monotonic()
        ready_at = ready_at or now
        done = metric(text, "request_success_total")
        busy = metric(text, "num_requests_running") + metric(text, "num_requests_waiting")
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
