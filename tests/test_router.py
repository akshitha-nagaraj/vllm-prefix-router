"""Unit tests for the routing logic in router/router.py.

These exercise the policies directly (no network, no vLLM): prefix hashing,
longest-prefix matching, the least-busy fallback, LRU forgetting, and the
hybrid policy's overload check.
"""

import json

import pytest

import router

A, B, C = "10.0.0.1", "10.0.0.2", "10.0.0.3"
CHUNK = router.CHUNK_CHARS


def chat(*contents: str) -> bytes:
    """A chat request body whose messages alternate system/user/assistant."""
    roles = ["system"] + ["user", "assistant"] * len(contents)
    messages = [{"role": r, "content": c} for r, c in zip(roles, contents)]
    return json.dumps({"model": "m", "messages": messages}).encode()


def completion(prompt: str) -> bytes:
    return json.dumps({"model": "m", "prompt": prompt}).encode()


def text(seed: str, chunks: int) -> str:
    """Text exactly `chunks` chunks long, distinct for each seed."""
    return (seed * CHUNK * chunks)[: CHUNK * chunks]


# --- prompt_text and chunk_hashes ---------------------------------------------


def test_prompt_text_completion_request():
    assert router.prompt_text(completion("hello")) == "hello"


def test_prompt_text_chat_keeps_message_order():
    body = chat("sys prompt", "question")
    assert router.prompt_text(body) == "system:sys prompt\nuser:question\n"


def test_prompt_text_later_turn_extends_earlier_turn():
    first = router.prompt_text(chat("sys", "q1"))
    second = router.prompt_text(chat("sys", "q1", "a1", "q2"))
    assert second.startswith(first)


def test_prompt_text_invalid_json_is_empty():
    assert router.prompt_text(b"not json") == ""


def test_chunk_hashes_skips_trailing_partial_chunk():
    assert len(router.chunk_hashes("x" * (CHUNK - 1))) == 0
    assert len(router.chunk_hashes("x" * CHUNK)) == 1
    assert len(router.chunk_hashes("x" * (3 * CHUNK + 5))) == 3


def test_chunk_hashes_shared_prefix_shares_leading_hashes():
    prefix = text("p", 2)
    h1 = router.chunk_hashes(prefix + text("a", 2))
    h2 = router.chunk_hashes(prefix + text("b", 2))
    assert h1[:2] == h2[:2]
    assert h1[2] != h2[2]


def test_chunk_hashes_are_chained():
    """Identical later chunks after a different first chunk must not match:
    a hash covers the whole prefix, not just its own chunk."""
    tail = text("t", 2)
    h1 = router.chunk_hashes(text("a", 1) + tail)
    h2 = router.chunk_hashes(text("b", 1) + tail)
    assert not set(h1) & set(h2)


# --- least_busy and round-robin -----------------------------------------------


def test_least_busy_picks_fewest_in_flight():
    counter = iter(range(100))
    assert router.least_busy([A, B, C], {A: 3, B: 1, C: 2}, counter) == B


def test_least_busy_rotates_ties():
    counter = iter(range(100))
    picks = [router.least_busy([A, B], {}, counter) for _ in range(4)]
    assert picks == [A, B, A, B]


def test_round_robin_cycles_and_ignores_content():
    policy = router.RoundRobin()
    body = completion(text("same", 4))
    picks = [policy.choose([A, B, C], body, {}) for _ in range(6)]
    assert picks == [A, B, C, A, B, C]


# --- cache-aware --------------------------------------------------------------


def test_cache_aware_unknown_prefix_falls_back_to_least_busy():
    policy = router.CacheAware()
    assert policy.choose([A, B], completion(text("new", 3)), {A: 5, B: 0}) == B


def test_cache_aware_follow_up_turn_sticks_to_same_replica():
    policy = router.CacheAware()
    system = text("s", 3)
    first = policy.choose([A, B], chat(system, "q1"), {A: 0, B: 0})
    other = A if first == B else B
    # Even when the first replica is now busier, the follow-up goes back to it.
    in_flight = {first: 3, other: 0}
    assert policy.choose([A, B], chat(system, "q1", "a1", "q2"), in_flight) == first


def test_cache_aware_shared_system_prompt_reuses_replica():
    policy = router.CacheAware()
    system = text("s", 4)
    first = policy.choose([A, B], chat(system, "user one"), {})
    assert policy.choose([A, B], chat(system, "a different user"), {first: 2}) == first


def test_cache_aware_deepest_match_wins():
    """A served a long prompt, then B served just its first two chunks, so the
    shared chunks now point at B. A request extending the long prompt still goes
    to A, the only replica holding the whole prefix."""
    policy = router.CacheAware()
    short, long = text("x", 2), text("x", 2) + text("y", 3)
    policy._record(router.chunk_hashes(long), A, 2)
    policy._record(router.chunk_hashes(short), B, 2)
    assert policy.choose([A, B], completion(long + text("z", 1)), {A: 9, B: 0}) == A


def test_cache_aware_ignores_owner_that_left():
    policy = router.CacheAware()
    prompt = completion(text("p", 3))
    assert policy.choose([A, B], prompt, {A: 0, B: 1}) == A
    # A is gone (e.g. pod restarted with a new IP): fall back instead of routing to it.
    assert policy.choose([B, C], prompt, {B: 4, C: 0}) == C


def test_cache_aware_forget_drops_removed_replica():
    policy = router.CacheAware()
    policy.choose([A, B], completion(text("p", 3)), {A: 0, B: 1})
    assert set(policy.table.values()) == {A}
    policy.forget({A})
    assert policy.table == {}


def test_cache_aware_table_is_lru_bounded(monkeypatch):
    monkeypatch.setattr(router, "CHUNKS_PER_BACKEND", 3)
    policy = router.CacheAware()
    old = completion(text("o", 3))
    policy.choose([A, B], old, {A: 0, B: 1})  # 3 chunks -> A
    for seed in "pqr":  # 9 newer chunks push the table past 3 x 2 entries
        policy.choose([A, B], completion(text(seed, 3)), {A: 1, B: 0})
    assert len(policy.table) == 6
    # The oldest prompt was evicted, so it is treated as unknown -> least busy.
    assert policy.choose([A, B], old, {A: 5, B: 0}) == B


def test_cache_aware_lookup_refreshes_recency(monkeypatch):
    monkeypatch.setattr(router, "CHUNKS_PER_BACKEND", 3)
    policy = router.CacheAware()
    hot = completion(text("h", 3))
    policy.choose([A, B], hot, {A: 0, B: 1})  # hot -> A
    policy.choose([A, B], completion(text("c", 3)), {A: 1, B: 0})  # cold -> B
    policy.choose([A, B], hot, {A: 0, B: 0})  # touch hot again
    policy.choose([A, B], completion(text("n", 3)), {A: 1, B: 0})  # evicts cold, not hot
    assert policy.choose([A, B], hot, {A: 9, B: 0}) == A


# --- hybrid -------------------------------------------------------------------


@pytest.fixture
def hybrid_on_a():
    """A hybrid policy whose table says prompt P is cached on replica A."""
    policy = router.Hybrid()
    prompt = completion(text("p", 3))
    assert policy.choose([A, B], prompt, {A: 0, B: 1}) == A
    return policy, prompt


@pytest.mark.parametrize("load_a, load_b", [(3, 0), (4, 3), (10, 7)])
def test_hybrid_stays_when_imbalance_is_small(hybrid_on_a, load_a, load_b):
    """Stays on the cached replica unless BOTH the gap and the ratio are exceeded:
    (3, 0) fails the gap (3 < 4); (4, 3) and (10, 7) fail the ratio (< 1.5x)."""
    policy, prompt = hybrid_on_a
    assert policy.choose([A, B], prompt, {A: load_a, B: load_b}) == A


@pytest.mark.parametrize("load_a, load_b", [(4, 0), (6, 2), (12, 8)])
def test_hybrid_spills_when_cached_replica_overloaded(hybrid_on_a, load_a, load_b):
    policy, prompt = hybrid_on_a
    assert policy.choose([A, B], prompt, {A: load_a, B: load_b}) == B


def test_hybrid_spill_moves_ownership(hybrid_on_a):
    """After a spill, the replica that ran the request owns the prefix."""
    policy, prompt = hybrid_on_a
    assert policy.choose([A, B], prompt, {A: 8, B: 0}) == B
    assert policy.choose([A, B], prompt, {A: 0, B: 2}) == B


def test_hybrid_unknown_prefix_goes_to_least_busy():
    policy = router.Hybrid()
    assert policy.choose([A, B], completion(text("u", 2)), {A: 2, B: 1}) == B


def test_hybrid_thresholds_are_configurable(hybrid_on_a, monkeypatch):
    policy, prompt = hybrid_on_a
    monkeypatch.setattr(router, "MIN_GAP", 1)
    monkeypatch.setattr(router, "MIN_RATIO", 1.0)
    assert policy.choose([A, B], prompt, {A: 1, B: 0}) == B


def test_reset_empties_the_routing_table(monkeypatch):
    import asyncio

    monkeypatch.setattr(router, "POLICY", "cache_aware")
    monkeypatch.setattr(router, "policy", router.CacheAware())
    router.policy.choose([A, B], chat("x" * (4 * CHUNK)), {})
    assert router.policy.table
    reply = asyncio.run(router.reset())
    assert reply["policy"] == "CacheAware"
    assert isinstance(router.policy, router.CacheAware) and not router.policy.table


# --- replica addresses ----------------------------------------------------------


def test_one_port_gives_one_replica_per_pod(monkeypatch):
    monkeypatch.setattr(router, "BACKEND_PORTS", [8000])
    assert router.replica_addresses([B, A]) == [f"{A}:8000", f"{B}:8000"]


def test_several_ports_give_one_replica_per_port(monkeypatch):
    # One GPU pod running a vLLM server per GPU: each port is its own replica.
    monkeypatch.setattr(router, "BACKEND_PORTS", [8000, 8001])
    assert router.replica_addresses([A]) == [f"{A}:8000", f"{A}:8001"]


def test_replicas_in_one_pod_keep_separate_caches(monkeypatch):
    monkeypatch.setattr(router, "BACKEND_PORTS", [8000, 8001])
    r0, r1 = router.replica_addresses([A])
    policy = router.CacheAware()
    first = policy.choose([r0, r1], chat(text("p", 4)), {})
    other = policy.choose([r0, r1], chat(text("q", 4)), {first: 1})
    assert {first, other} == {r0, r1}
    assert policy.choose([r0, r1], chat(text("p", 4), "follow-up"), {first: 5}) == first


# --- metrics labels -------------------------------------------------------------


def test_decision_records_why_a_replica_was_chosen(hybrid_on_a):
    policy, prompt = hybrid_on_a
    assert policy.last_decision == "no_match" and policy.last_match_chunks == 0
    policy.choose([A, B], prompt, {A: 0, B: 0})
    assert policy.last_decision == "prefix_match" and policy.last_match_chunks == 3
    policy.choose([A, B], prompt, {A: 4, B: 0})
    assert policy.last_decision == "overload_diverted"


def test_round_robin_reports_no_prefix_match():
    policy = router.RoundRobin()
    policy.choose([A, B], completion("x"), {})
    assert policy.last_decision == "round_robin" and policy.last_match_chunks is None


def test_metrics_endpoint_serves_prometheus_text():
    import asyncio

    router.REQUESTS.labels(A, "prefix_match").inc()
    body = asyncio.run(router.metrics()).body.decode()
    assert f'router_requests_total{{backend="{A}",decision="prefix_match"}}' in body
    assert "router_time_to_first_byte_seconds" in body


# --- robustness ------------------------------------------------------------------


@pytest.mark.parametrize("body", [b"[1, 2]", b'"hi"', b'{"messages": null}', b'{"messages": ["hi"]}'])
def test_prompt_text_of_an_unexpected_body_is_empty(body):
    # Forwarded unchanged, so vLLM answers with its own 400 instead of the router a 500.
    assert router.prompt_text(body) == ""


def test_full_table_drops_the_end_of_a_prompt_first(monkeypatch):
    """What stays in the table must still be reachable by the walk from chunk 0."""
    monkeypatch.setattr(router, "CHUNKS_PER_BACKEND", 5)
    policy = router.CacheAware()
    long_prompt = completion(text("p", 10))
    assert policy.choose([A, B], long_prompt, {A: 0, B: 1}) == A  # fills the 10 entries
    policy.choose([A, B], completion(text("q", 1)), {A: 1, B: 0})  # one more evicts one
    assert policy.choose([A, B], long_prompt, {A: 5, B: 0}) == A
    assert (policy.last_decision, policy.last_match_chunks) == ("prefix_match", 9)


def test_hybrid_ties_rotate_when_new_prompts_and_follow_ups_alternate():
    policy, follow_up = router.Hybrid(), completion(text("f", 2))
    policy.choose([A, B], follow_up, {})
    placed = []
    for seed in "abcdef":
        placed.append(policy.choose([A, B], completion(text(seed, 2)), {}))
        policy.choose([A, B], follow_up, {})  # a prefix match in between
    assert placed == [B, A, B, A, B, A]


class FakeDNS:
    """getaddrinfo that answers from a script: a list of IPs, or an exception.
    The last entry repeats."""

    def __init__(self, *script):
        self.script, self.calls = list(script), 0

    async def __call__(self, host, port, **kwargs):
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return [(None, None, None, "", (ip, port)) for ip in step]


def refresh_with(monkeypatch, dns: FakeDNS, steps: int, during=None):
    """Run the discovery loop for about `steps` lookups against `dns`."""
    import asyncio

    monkeypatch.setattr(router, "REFRESH_SECONDS", 0.01)
    monkeypatch.setattr(router, "BACKEND_PORTS", [8000])
    monkeypatch.setattr(router, "backends", [])

    async def go():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        task = asyncio.create_task(router.refresh_backends())
        while dns.calls < steps and not task.done():
            await asyncio.sleep(0.005)
            if during:
                during(dns.calls)
        alive = not task.done()
        task.cancel()
        return alive

    return asyncio.run(go())


def test_a_temporary_dns_error_keeps_the_backends_and_the_table(monkeypatch):
    import socket

    monkeypatch.setattr(router, "policy", router.CacheAware())
    blip = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
    dns = FakeDNS([A, B], blip, blip, [A, B])
    prompt = completion(text("p", 3))
    seen = set()

    def during(calls):
        if calls == 1 and not router.policy.table:
            router.policy.choose(router.backends, prompt, {})
        if calls in (2, 3):
            seen.add(tuple(router.backends))

    assert refresh_with(monkeypatch, dns, steps=5, during=during)
    assert seen == {(f"{A}:8000", f"{B}:8000")}
    assert router.policy.table


def test_a_name_with_no_addresses_means_no_backends(monkeypatch):
    import socket

    monkeypatch.setattr(router, "policy", router.CacheAware())
    dns = FakeDNS([A], socket.gaierror(socket.EAI_NONAME, "Name or service not known"))
    assert refresh_with(monkeypatch, dns, steps=3)
    assert router.backends == []


def test_discovery_keeps_running_after_a_system_error(monkeypatch):
    monkeypatch.setattr(router, "policy", router.CacheAware())
    dns = FakeDNS([A], OSError(24, "Too many open files"), [A, C])
    assert refresh_with(monkeypatch, dns, steps=4)
    assert router.backends == [f"{A}:8000", f"{C}:8000"]


def gauge(backend: str):
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value("router_in_flight_requests", {"backend": backend})


def test_in_flight_gauge_stays_true_when_a_replica_leaves_mid_request(monkeypatch):
    """A request is in flight on D when D drops out of DNS, then finishes."""
    d = "10.0.0.4"
    monkeypatch.setattr(router, "policy", router.CacheAware())
    monkeypatch.setattr(router, "in_flight", {})
    dns = FakeDNS([d], [], [d])
    started = []

    def during(calls):
        if calls == 1 and not started:
            router.track(f"{d}:8000", +1)
            started.append(True)
        if calls == 2 and len(started) == 1:
            router.track(f"{d}:8000", -1)  # finishes after D was removed
            started.append(True)

    assert refresh_with(monkeypatch, dns, steps=4, during=during)
    assert router.in_flight[f"{d}:8000"] == 0
    assert gauge(f"{d}:8000") in (None, 0.0)
