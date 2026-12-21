"""Unit tests for the load generator in loadgen/loadgen.py.

Every number in the results comes from the load generator, so these check the
parts the results depend on: the hit-rate arithmetic, how time to first token is
measured, that each turn resends the whole conversation, that warmup traffic is
left out, that each run gets fresh system prompts, and that sessions arrive on
schedule however slow the replicas are. A fake vLLM cluster stands in for the
network (httpx.MockTransport), so no router or model is needed.
"""

import asyncio
import json
import random
import re
import time

import httpx
import pytest

import loadgen

IPS = ["10.0.0.1:8000", "10.0.0.2:8000"]
REAL_CLIENT = httpx.AsyncClient


def sse(*events) -> list[bytes]:
    """Streamed chat chunks in the OpenAI server-sent-events format."""
    lines = [f"data: {json.dumps(e)}\n\n".encode() for e in events]
    return lines + [b"data: [DONE]\n\n"]


def delta(**fields) -> dict:
    return {"choices": [{"delta": fields}]}


class FakeCluster:
    """Replicas that count prompt tokens like vLLM (1 token per character here),
    and a router in front of them that alternates between replicas."""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.counters = {ip: dict.fromkeys(loadgen.COUNTERS, 0.0) for ip in IPS}
        self.warmups: list[str] = []
        self.chats: list[list[dict]] = []
        self.chat_tokens = 0
        self.turn = 0

    def charge(self, ip: str, tokens: int):
        c = self.counters[ip]
        c["prefix_cache_queries_total"] += tokens
        c["prefix_cache_hits_total"] += tokens // 2
        c["prompt_tokens_total"] += tokens

    def metrics(self, ip: str) -> str:
        c = self.counters[ip]
        # Split each counter over two label sets, as vLLM can, plus a lookalike
        # metric that must not be counted.
        return "\n".join([
            "# HELP vllm:prefix_cache_queries_total Prefix cache queries.",
            *(f'vllm:{name}{{model_name="m",engine="{e}"}} {c[name] / 2}'
              for name in loadgen.COUNTERS for e in "01"),
            f"vllm:prefix_cache_queries_created {1e9}",
        ])

    async def handle(self, request: httpx.Request) -> httpx.Response:
        host = f"{request.url.host}:{request.url.port}"
        if request.url.path == "/metrics":
            return httpx.Response(200, text=self.metrics(host))
        body = json.loads(request.content)
        if request.url.path == "/v1/completions":
            self.warmups.append(host)
            self.charge(host, len(body["prompt"]))
            return httpx.Response(200, json={"choices": [{"text": "ok"}]})
        # A chat request through the router.
        ip = IPS[self.turn % len(IPS)]
        self.turn += 1
        self.chats.append(body["messages"])
        tokens = sum(len(m["content"]) for m in body["messages"])
        self.chat_tokens += tokens
        self.charge(ip, tokens)
        if self.delay:
            await asyncio.sleep(self.delay)
        chunks = sse(delta(role="assistant"), delta(content="Sure"), delta(content=", done."))
        return httpx.Response(200, headers={"x-routed-to": ip}, content=b"".join(chunks))

    def client(self, **kwargs) -> httpx.AsyncClient:
        return REAL_CLIENT(transport=httpx.MockTransport(self.handle), **kwargs)


def run(coro):
    return asyncio.run(coro)


# --- text and counters ------------------------------------------------------------


def test_text_is_at_least_the_requested_length_and_seeded():
    a = loadgen.text(random.Random(1), 300)
    assert len(a) >= 300
    assert a == loadgen.text(random.Random(1), 300)
    assert a != loadgen.text(random.Random(2), 300)


def test_read_counters_sums_label_sets_and_ignores_other_metrics():
    cluster = FakeCluster()
    cluster.charge(IPS[0], 100)

    async def go():
        async with cluster.client() as client:
            return await loadgen.read_counters(client, IPS)

    counters = run(go())
    assert counters[IPS[0]] == {
        "prefix_cache_queries_total": 100,
        "prefix_cache_hits_total": 50,
        "prompt_tokens_total": 100,
    }
    assert counters[IPS[1]]["prefix_cache_queries_total"] == 0


def test_hit_rate_is_hits_over_queries_from_the_run_only():
    before = {IPS[0]: {"prefix_cache_queries_total": 1000, "prefix_cache_hits_total": 900,
                       "prompt_tokens_total": 1000},
              IPS[1]: dict.fromkeys(loadgen.COUNTERS, 0)}
    after = {IPS[0]: {"prefix_cache_queries_total": 1400, "prefix_cache_hits_total": 1200,
                      "prompt_tokens_total": 1400},
             IPS[1]: {"prefix_cache_queries_total": 600, "prefix_cache_hits_total": 200,
                      "prompt_tokens_total": 600}}
    cache = loadgen.counter_deltas(before, after)
    # Only the run's own tokens count: 400 queries and 300 hits on the first replica.
    assert cache["replicas"][IPS[0]]["hit_rate"] == pytest.approx(300 / 400)
    assert cache["replicas"][IPS[1]]["hit_rate"] == pytest.approx(200 / 600)
    # The total is pooled over tokens, not an average of the replicas' rates.
    assert cache["total"]["hit_rate"] == pytest.approx(500 / 1000)


def test_idle_replica_has_no_hit_rate_and_vanished_replica_is_skipped():
    zero = dict.fromkeys(loadgen.COUNTERS, 0)
    cache = loadgen.counter_deltas({IPS[0]: zero, IPS[1]: zero}, {IPS[0]: zero})
    assert cache["replicas"] == {IPS[0]: {**zero, "hit_rate": None}}
    assert cache["total"]["hit_rate"] is None


# --- one request ------------------------------------------------------------------


def stream(chunks, pause: float = 0.0, status: int = 200):
    """A router that streams the given chunks, pausing before the first content."""
    async def body():
        for chunk in chunks:
            if b'"content"' in chunk:
                await asyncio.sleep(pause)
            yield chunk

    def handle(request):
        return httpx.Response(status, headers={"x-routed-to": IPS[1]}, content=body())
    return handle


def send(handler):
    async def go():
        async with REAL_CLIENT(transport=httpx.MockTransport(handler)) as client:
            return await loadgen.send(client, [{"role": "user", "content": "hi"}])
    return run(go())


def test_send_times_first_token_at_the_first_chunk_with_text():
    # The role-only chunk arrives at once; the text only after a pause. TTFT
    # must wait for the text.
    chunks = sse(delta(role="assistant"), delta(content="Hello"), delta(content=" there"))
    result = send(stream(chunks, pause=0.2))
    assert result["ttft"] >= 0.2
    assert result["ttft"] <= result["total"]
    assert result["reply"] == "Hello there"
    assert result["output_chunks"] == 2  # the role-only chunk is not output
    assert (result["status"], result["routed_to"]) == (200, IPS[1])


def test_send_records_a_failed_request_instead_of_raising():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)
    result = send(refuse)
    assert (result["status"], result["ttft"], result["reply"]) == (0, None, "")


def test_send_keeps_the_status_of_an_error_response():
    result = send(stream([], status=502))
    assert (result["status"], result["ttft"]) == (502, None)


# --- one session ------------------------------------------------------------------


def test_each_turn_resends_the_whole_conversation(monkeypatch):
    monkeypatch.setattr(loadgen, "TURNS", 3)
    monkeypatch.setattr(loadgen, "THINK_TIME", 0.001)
    cluster = FakeCluster()
    rows = []

    async def go():
        async with cluster.client() as client:
            t0 = time.perf_counter()
            await loadgen.session(client, random.Random(0), 7, ["SYS0", "SYS1"], t0, rows)

    run(go())
    first, second, third = cluster.chats
    assert first[0]["role"] == "system" and first[0]["content"] in ("SYS0", "SYS1")
    # Each turn is the previous one plus the reply it got and a new user message.
    assert second[: len(first)] == first
    assert second[len(first)] == {"role": "assistant", "content": "Sure, done."}
    assert third[: len(second)] == second
    assert [m["role"] for m in third] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert [r["turn"] for r in rows] == [0, 1, 2]
    assert {r["session"] for r in rows} == {7}
    assert rows[0]["prompt_chars"] < rows[1]["prompt_chars"] < rows[2]["prompt_chars"]
    assert rows[2]["prompt_chars"] == sum(len(m["content"]) for m in third)


# --- a whole run ------------------------------------------------------------------


@pytest.fixture
def configure(monkeypatch):
    """Point main() at a fake cluster and shorten the run."""
    def apply(cluster, **settings):
        async def addresses():
            return IPS
        monkeypatch.setattr(loadgen, "replica_addresses", addresses)
        monkeypatch.setattr(loadgen.httpx, "AsyncClient", cluster.client)
        defaults = dict(SESSION_RATE=40, DURATION=1.0, TURNS=2, THINK_TIME=0.001,
                        N_SYSTEM_PROMPTS=4, SYSTEM_PROMPT_CHARS=200, USER_MSG_CHARS=20, SEED=1)
        for name, value in {**defaults, **settings}.items():
            monkeypatch.setattr(loadgen, name, value)
    return apply


def main_output(capsys):
    run(loadgen.main())
    out = capsys.readouterr().out
    metrics, csv_text = out.split("---METRICS---\n")[1].split("---CSV---\n")
    header, *lines = csv_text.strip().splitlines()
    rows = [dict(zip(header.split(","), line.split(","))) for line in lines]
    return json.loads(metrics), rows


def test_warmup_reaches_every_replica_and_is_not_measured(configure, capsys):
    cluster = FakeCluster()
    configure(cluster)
    metrics, rows = main_output(capsys)
    assert sorted(cluster.warmups) == IPS
    # Rows are the measured chat requests only.
    assert len(rows) == len(cluster.chats)
    # The counters were read after warmup, so its tokens are not in the run's totals.
    assert metrics["total"]["prefix_cache_queries_total"] == cluster.chat_tokens
    assert metrics["total"]["hit_rate"] == pytest.approx(0.5, abs=0.01)


def test_run_writes_one_row_per_request_in_send_order(configure, capsys):
    cluster = FakeCluster()
    configure(cluster, TURNS=3)
    _, rows = main_output(capsys)
    sessions = {r["session"] for r in rows}
    assert len(rows) == 3 * len(sessions)
    assert all(r["status"] == "200" and r["routed_to"] in IPS for r in rows)
    sent = [float(r["sent_at"]) for r in rows]
    assert sent == sorted(sent)


def test_each_run_gets_fresh_system_prompts(configure, capsys):
    # Two runs with the same seed: same prompt text, but a different run tag in
    # front, so the second run can't hit prefixes cached by the first.
    prompts = []
    for _ in range(2):
        cluster = FakeCluster()
        configure(cluster)
        main_output(capsys)
        prompts.append({m[0]["content"] for m in cluster.chats})
    tag = re.compile(r"^\[run ([0-9a-f]{8}) prompt (\d+)\] ")
    tags = [{tag.match(p)[1] for p in run_prompts} for run_prompts in prompts]
    assert len(tags[0]) == len(tags[1]) == 1 and tags[0] != tags[1]
    untagged = [{tag.sub("", p) for p in run_prompts} for run_prompts in prompts]
    assert untagged[0] == untagged[1]


def test_sessions_use_the_configured_number_of_system_prompts(configure, capsys):
    cluster = FakeCluster()
    configure(cluster, N_SYSTEM_PROMPTS=3, SESSION_RATE=60)
    _, rows = main_output(capsys)
    assert {r["system_prompt"] for r in rows} == {"0", "1", "2"}
    assert len({m[0]["content"] for m in cluster.chats}) == 3


def test_sessions_arrive_at_the_configured_rate(configure, capsys):
    cluster = FakeCluster()
    configure(cluster, SESSION_RATE=50, DURATION=2.0, TURNS=1)
    _, rows = main_output(capsys)
    # Poisson arrivals at 50 per second for 2 seconds: about 100 sessions.
    # Fixed seed, so this is not flaky; the bounds are about 3 standard deviations.
    assert 70 <= len(rows) <= 130
    # No session starts after the arrival window (allowing for timer jitter).
    assert max(float(r["sent_at"]) for r in rows) < 2.1


def test_slow_replicas_do_not_slow_down_arrivals(configure, capsys):
    # Open-loop load: a new session starts on schedule even while earlier
    # requests are still waiting, so overload shows up as latency, not as less load.
    fast = FakeCluster()
    configure(fast, TURNS=1)
    _, fast_rows = main_output(capsys)
    slow = FakeCluster(delay=0.5)
    configure(slow, TURNS=1)
    _, slow_rows = main_output(capsys)
    assert len(slow_rows) == len(fast_rows)
    fast_sent = [float(r["sent_at"]) for r in fast_rows]
    slow_sent = [float(r["sent_at"]) for r in slow_rows]
    assert slow_sent == pytest.approx(fast_sent, abs=0.1)
    assert min(float(r["total"]) for r in slow_rows) >= 0.5


# --- failures ---------------------------------------------------------------------


def test_send_marks_a_stream_that_breaks_after_it_started_as_failed():
    async def body():
        yield f"data: {json.dumps(delta(content='Hel'))}\n\n".encode()
        raise httpx.RemoteProtocolError("peer closed connection")

    result = send(lambda request: httpx.Response(200, content=body()))
    assert result["status"] == 0


def test_send_reads_a_token_containing_a_line_separator():
    # vLLM writes non-ASCII characters raw, and U+2028 is a line break to str.splitlines.
    event = json.dumps(delta(content="a\u2028b"), ensure_ascii=False)
    raw = f"data: {event}\n\n".encode()
    result = send(stream([raw, *sse(delta(content="c"))]))
    assert (result["status"], result["reply"]) == (200, "a\u2028bc")


def test_replica_that_restarted_with_the_same_ip_is_left_out():
    before = {ip: dict.fromkeys(loadgen.COUNTERS, 1000.0) for ip in IPS}
    after = {IPS[0]: dict.fromkeys(loadgen.COUNTERS, 1100.0), IPS[1]: dict.fromkeys(loadgen.COUNTERS, 50.0)}
    cache = loadgen.counter_deltas(before, after)
    assert list(cache["replicas"]) == [IPS[0]]
    assert cache["total"]["prefix_cache_queries_total"] == 100.0


def test_run_still_writes_its_rows_when_a_replica_is_gone_at_the_end(configure, capsys):
    class GoneAtEnd(FakeCluster):
        async def handle(self, request):
            host = f"{request.url.host}:{request.url.port}"
            if request.url.path == "/metrics" and self.chats and host == IPS[1]:
                raise httpx.ConnectError("refused", request=request)
            return await super().handle(request)

    cluster = GoneAtEnd()
    configure(cluster)
    metrics, rows = main_output(capsys)
    assert len(rows) == len(cluster.chats) > 0
    assert list(metrics["replicas"]) == [IPS[0]]


def test_run_still_writes_its_rows_when_every_request_fails(configure, capsys):
    class AllFail(FakeCluster):
        async def handle(self, request):
            if request.url.path == "/v1/chat/completions":
                self.chats.append([])
                return httpx.Response(503, json={"error": "no ready backends"})
            return await super().handle(request)

    cluster = AllFail()
    configure(cluster)
    metrics, rows = main_output(capsys)
    assert len(rows) == len(cluster.chats) > 0
    assert {r["status"] for r in rows} == {"503"}
    assert metrics["total"]["hit_rate"] is None
