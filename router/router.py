"""Request router for multiple vLLM replicas.

Finds replicas through the headless Service's DNS name, picks one per request
using a routing policy, and streams the replica's response back to the client.
All routing state lives in this one process, so run exactly one worker.
"""

import asyncio
import itertools
import json
import logging
import os
import socket
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

BACKEND_HOST = os.environ.get("BACKEND_HOST", "vllm.default.svc.cluster.local")
# Ports vLLM listens on in each pod. One per replica: on the GPU cluster one pod
# runs a vLLM server per GPU, on ports 8000, 8001, ... (see gpu/vllm-job.yaml).
BACKEND_PORTS = [int(p) for p in os.environ.get("BACKEND_PORTS", "8000").split(",") if p.strip()]
REFRESH_SECONDS = float(os.environ.get("REFRESH_SECONDS", "2"))
POLICY = os.environ.get("POLICY", "round_robin")
# Prompts are matched in chunks of this many characters. vLLM caches in blocks of
# 16 tokens (~64 chars), so matching much finer than that gains nothing.
CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "128"))
# Table size, per replica: the table holds this many chunks times the number of
# replicas, shared between them. 1300 x 128 chars ~ 43k tokens, about one replica's
# KV cache, so with traffic spread evenly the table forgets at roughly the rate vLLM
# evicts. A replica that gets more than its share of traffic can own more entries.
CHUNKS_PER_BACKEND = int(os.environ.get("CHUNKS_PER_BACKEND", "1300"))
# Hybrid policy: leave the cached replica only if it has at least MIN_GAP more
# in-flight requests than the least-busy one AND at least MIN_RATIO times as many.
# The gap check ignores small-count noise (1 vs 0); the ratio check scales with load.
MIN_GAP = int(os.environ.get("MIN_GAP", "4"))
MIN_RATIO = float(os.environ.get("MIN_RATIO", "1.5"))

# Prometheus metrics, served at GET /metrics. They only observe: nothing here
# feeds back into routing. Cache hit rates come from each vLLM replica's own
# /metrics (vllm:prefix_cache_hits_total and vllm:prefix_cache_queries_total).
REQUESTS = Counter(
    "router_requests", "Requests routed, by replica and by why that replica was chosen",
    ["backend", "decision"])
TIME_TO_FIRST_BYTE = Histogram(
    "router_time_to_first_byte_seconds",
    "From forwarding a request to receiving the first byte of the replica's response",
    ["backend"], buckets=[0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120])
IN_FLIGHT = Gauge("router_in_flight_requests", "Requests sent to a replica and not yet finished", ["backend"])
MATCHED_PREFIX = Histogram(
    "router_matched_prefix_chunks",
    "Chunks of each prompt the cache-aware table had seen before (0 = no match)",
    buckets=[0, 1, 2, 5, 10, 20, 30, 40, 60, 100])
BACKENDS = Gauge("router_backends", "Replicas the router currently sees")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("router")


def prompt_text(body: bytes) -> str:
    """The prompt text in the order vLLM will see it. For chat requests the messages
    are concatenated, so each new turn's text starts with the previous turn's."""
    try:
        request = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(request, dict):
        return ""  # not a request we can read; forward it and let vLLM reject it
    if isinstance(request.get("prompt"), str):
        return request["prompt"]
    messages = request.get("messages")
    if not isinstance(messages, list):
        return ""
    return "".join(f"{m.get('role')}:{m.get('content')}\n" for m in messages if isinstance(m, dict))


def chunk_hashes(text: str) -> list[int]:
    """Chained hashes of each full chunk: hash i covers all the text up to the end
    of chunk i, so two prompts share hash i only if they share that whole prefix.
    A trailing partial chunk is skipped, like vLLM skips partial blocks."""
    hashes, h = [], 0
    for start in range(0, len(text) - CHUNK_CHARS + 1, CHUNK_CHARS):
        h = hash((h, text[start : start + CHUNK_CHARS]))
        hashes.append(h)
    return hashes


def least_busy(backends: list[str], in_flight: dict[str, int], counter) -> str:
    """Replica with the fewest in-flight requests. Ties rotate, so idle replicas
    share new work instead of the first one in the list getting all of it."""
    start = next(counter) % len(backends)
    rotated = backends[start:] + backends[:start]
    return min(rotated, key=lambda b: in_flight.get(b, 0))


class RoundRobin:
    """Baseline: take turns through the replicas, ignoring the request."""

    def __init__(self):
        self._counter = itertools.count()
        # Why the last choose() picked its replica, for the metrics only.
        self.last_decision, self.last_match_chunks = "round_robin", None

    def choose(self, backends: list[str], body: bytes, in_flight: dict[str, int]) -> str:
        return backends[next(self._counter) % len(backends)]

    def forget(self, removed: set[str]):
        pass


class CacheAware:
    """Send each request to the replica that most recently served its longest
    known prefix. Requests with no known prefix go to the least-busy replica."""

    def __init__(self):
        self._counter = itertools.count()
        self.table: OrderedDict[int, str] = OrderedDict()  # chunk hash -> replica, oldest first
        # Why the last choose() picked its replica, for the metrics only.
        self.last_decision, self.last_match_chunks = "no_match", 0

    def choose(self, backends: list[str], body: bytes, in_flight: dict[str, int]) -> str:
        hashes = chunk_hashes(prompt_text(body))
        backend = self._longest_match(hashes, backends)
        self.last_decision = "prefix_match" if backend else "no_match"
        if backend is None:
            backend = least_busy(backends, in_flight, self._counter)
        self._record(hashes, backend, len(backends))
        return backend

    def _longest_match(self, hashes: list[int], backends: list[str]) -> str | None:
        """Walk the chain until the first unknown chunk. The deepest match wins: that
        replica processed the entire prefix up to that point."""
        backend, self.last_match_chunks = None, 0
        for h in hashes:
            owner = self.table.get(h)
            if owner is None or owner not in backends:
                break
            backend = owner
            self.last_match_chunks += 1
        return backend

    def _record(self, hashes: list[int], backend: str, n_backends: int):
        """The chosen replica will now cache this whole prompt, so point every chunk
        at it, marking them recently used, then drop the least recently used.
        Chunks are marked last to first, so a prompt's later chunks are dropped
        before its earlier ones: what stays is always a prefix the walk can reach."""
        for h in reversed(hashes):
            self.table[h] = backend
            self.table.move_to_end(h)
        while len(self.table) > CHUNKS_PER_BACKEND * n_backends:
            self.table.popitem(last=False)

    def forget(self, removed: set[str]):
        """A replica that disappeared (and any replacement) starts with an empty cache."""
        self.table = OrderedDict((h, b) for h, b in self.table.items() if b not in removed)


class Hybrid(CacheAware):
    """Cache-aware, but abandon the cached replica when it is clearly overloaded
    compared with the least-busy one (see MIN_GAP and MIN_RATIO)."""

    def choose(self, backends: list[str], body: bytes, in_flight: dict[str, int]) -> str:
        hashes = chunk_hashes(prompt_text(body))
        backend = self._longest_match(hashes, backends)
        self.last_decision = "prefix_match" if backend else "no_match"
        if backend is None:
            backend = least_busy(backends, in_flight, self._counter)
        else:
            # least_busy is called only when its answer is used, so its tie-break
            # rotation advances once per placed request, as in CacheAware.
            load, idle_load = in_flight.get(backend, 0), min(in_flight.get(b, 0) for b in backends)
            if load - idle_load >= MIN_GAP and load >= MIN_RATIO * idle_load:
                backend = least_busy(backends, in_flight, self._counter)
                self.last_decision = "overload_diverted"
        # Whichever replica runs the request will cache its prefix, so record that one.
        self._record(hashes, backend, len(backends))
        return backend


POLICIES = {"round_robin": RoundRobin, "cache_aware": CacheAware, "hybrid": Hybrid}
policy = POLICIES[POLICY]()
backends: list[str] = []  # "ip:port" of each vLLM replica, in a stable order
in_flight: dict[str, int] = {}  # requests sent to each backend and not yet finished


def track(backend: str, change: int):
    """Count a request starting (+1) or finishing (-1) on a replica. The gauge is set
    from the count rather than moved by it, so it can't drift from the real number
    if its series was removed while the replica still had requests in flight."""
    in_flight[backend] = in_flight.get(backend, 0) + change
    IN_FLIGHT.labels(backend).set(in_flight[backend])


# Resolver errors that mean the name has no addresses: no pod is ready. Any other
# error (a timeout, "try again", a system error) says nothing about the pods.
NO_ADDRESSES = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}


def replica_addresses(ips: list[str]) -> list[str]:
    """Every replica as "ip:port": each pod IP with each port, IPs in sorted order."""
    return [f"{ip}:{port}" for ip in sorted(ips) for port in BACKEND_PORTS]


async def refresh_backends():
    """Re-resolve the Service name every few seconds so restarted or added pods
    (which come back with new IPs) are picked up and dead ones are dropped."""
    global backends
    loop = asyncio.get_running_loop()
    while True:
        try:
            infos = await loop.getaddrinfo(BACKEND_HOST, BACKEND_PORTS[0], type=socket.SOCK_STREAM)
            found = replica_addresses(list({info[4][0] for info in infos}))
        except socket.gaierror as e:
            if e.errno not in NO_ADDRESSES:
                log.warning("DNS lookup failed, keeping the current backends: %r", e)
                await asyncio.sleep(REFRESH_SECONDS)
                continue
            found = []  # no ready pods: the name doesn't resolve at all
        except OSError as e:
            log.warning("DNS lookup failed, keeping the current backends: %r", e)
            await asyncio.sleep(REFRESH_SECONDS)
            continue
        if found != backends:
            log.info("backends changed: %s -> %s", backends, found)
            policy.forget(set(backends) - set(found))
            for gone in set(backends) - set(found):
                if not in_flight.get(gone):
                    try:
                        IN_FLIGHT.remove(gone)  # a removed replica's series ends
                    except KeyError:
                        pass  # never received a request
            backends = found
            BACKENDS.set(len(found))
        await asyncio.sleep(REFRESH_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    # No timeout: a long prompt on CPU can take well over a minute.
    client = httpx.AsyncClient(timeout=None, limits=httpx.Limits(max_connections=1000))
    task = asyncio.create_task(refresh_backends())
    yield
    task.cancel()
    await client.aclose()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/stats")
async def stats():
    return {
        "policy": type(policy).__name__,
        "backends": backends,
        "in_flight": in_flight,
        "table_chunks": len(getattr(policy, "table", {})),
    }


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/reset")
async def reset():
    """Start over with an empty routing table, as a freshly started router would.
    The in-cluster sweep calls this before every run, in place of a restart."""
    global policy
    policy = POLICIES[POLICY]()
    log.info("routing table reset")
    return {"ok": True, "policy": type(policy).__name__}


@app.post("/v1/{path:path}")
async def proxy(path: str, request: Request):
    body = await request.body()
    if not backends:
        return JSONResponse({"error": "no ready backends"}, status_code=503)

    backend = policy.choose(backends, body, in_flight)
    REQUESTS.labels(backend, policy.last_decision).inc()
    if policy.last_match_chunks is not None:
        MATCHED_PREFIX.observe(policy.last_match_chunks)
    upstream = client.build_request(
        "POST",
        f"http://{backend}/v1/{path}",
        content=body,
        headers={"content-type": request.headers.get("content-type", "application/json")},
    )

    track(backend, +1)
    sent_at = time.perf_counter()
    try:
        response = await client.send(upstream, stream=True)
    except httpx.HTTPError as e:
        track(backend, -1)
        return JSONResponse({"error": f"backend {backend} unreachable: {e}"}, status_code=502)

    async def relay():
        # Pass each chunk through as soon as it arrives, so streamed tokens reach
        # the client immediately and time-to-first-token is measured honestly.
        first = True
        try:
            async for chunk in response.aiter_raw():
                if first:
                    TIME_TO_FIRST_BYTE.labels(backend).observe(time.perf_counter() - sent_at)
                    first = False
                yield chunk
        finally:
            await response.aclose()
            track(backend, -1)

    return StreamingResponse(
        relay(),
        status_code=response.status_code,
        media_type=response.headers.get("content-type"),
        headers={"x-routed-to": backend},  # lets the load generator see where each request went
    )
