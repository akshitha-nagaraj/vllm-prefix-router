"""Tests for monitoring/backfill.py: recorded /metrics readings to OpenMetrics."""

import gzip
import io

import backfill

READING = """### {ts} app="router",pod="router-hybrid",run="g1",policy="hybrid"
# HELP router_requests_total Requests
# TYPE router_requests_total counter
router_requests_total{{backend="10.0.0.1:8000",decision="prefix_match"}} {v}
router_requests_created{{backend="10.0.0.1:8000",decision="prefix_match"}} 1.7e9
router_in_flight_requests {v}
"""


def record(path, readings, cut_short=False):
    for ts, v in readings:
        with gzip.open(path, "at") as f:
            f.write(READING.format(ts=ts, v=v))
    if cut_short:
        with open(path, "ab") as f:
            f.write(gzip.compress(READING.format(ts=999, v=9).encode())[:-12])


def test_readings_keep_their_time_and_labels(tmp_path):
    p = tmp_path / "run.prom.gz"
    record(p, [(100.0, 1), (105.0, 3)])
    out = io.StringIO()
    assert backfill.convert([p], out) == (100.0, 105.0)
    text = out.getvalue()
    assert ('router_requests_total{app="router",pod="router-hybrid",run="g1",policy="hybrid",'
            'backend="10.0.0.1:8000",decision="prefix_match"} 3 105.000') in text
    assert 'router_in_flight_requests{app="router",pod="router-hybrid",run="g1",policy="hybrid"} 1 100.000' in text
    assert "_created" not in text
    assert text.endswith("# EOF\n")
    # each metric's samples are together, in time order
    lines = [ln for ln in text.splitlines() if ln.startswith("router_in_flight")]
    assert [ln.split()[-1] for ln in lines] == ["100.000", "105.000"]


def test_a_file_cut_short_keeps_its_complete_readings(tmp_path):
    p = tmp_path / "run.prom.gz"
    record(p, [(100.0, 1), (105.0, 3)], cut_short=True)
    assert backfill.convert([p], io.StringIO()) == (100.0, 105.0)


def test_a_file_cut_inside_a_gzip_header_keeps_every_complete_reading(tmp_path):
    p = tmp_path / "run.prom.gz"
    record(p, [(100.0, 1), (105.0, 3)])
    with open(p, "ab") as f:
        f.write(gzip.compress(READING.format(ts=999, v=9).encode())[:5])
    assert backfill.convert([p], io.StringIO()) == (100.0, 105.0)


def test_backfill_script_shows_why_it_failed(tmp_path):
    import pathlib
    import subprocess

    bad = tmp_path / "bad.prom.gz"
    bad.write_bytes(b"not gzip")
    script = pathlib.Path(__file__).parent.parent / "monitoring" / "backfill.sh"
    result = subprocess.run(["bash", str(script), str(bad)], capture_output=True, text=True)
    assert result.returncode != 0
    assert "no readings found" in result.stderr
