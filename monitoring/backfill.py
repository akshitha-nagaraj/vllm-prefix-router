"""Turn metrics recorded during GPU runs (gpu/scripts/scrape_metrics.py) into the OpenMetrics
text that `promtool tsdb create-blocks-from openmetrics` loads into Prometheus.

    python3 monitoring/backfill.py results/metrics/*.prom.gz > runs.om

Each reading keeps the time it was taken, and gets the labels the recorder added (app, pod,
run, policy), so the dashboard's queries work on it as on live data. Every series is written
as type unknown: PromQL does not need the type, and it keeps the output valid for counters,
gauges and histogram series alike. The time range covered is printed to stderr.
"""
import re
import sys
import zlib
from collections import defaultdict

SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+\S+)?$")


def complete_members(data):
    """Text of each complete gzip member in data. The recorder writes one member per
    reading, so stopping at the first incomplete member drops exactly the reading
    that was being written when the pod stopped, and nothing before it."""
    while data:
        member = zlib.decompressobj(wbits=31)  # 31: gzip format
        try:
            text = member.decompress(data)
        except zlib.error:
            return
        if not member.eof:
            return  # cut short mid-write
        yield text.decode()
        data = member.unused_data


def readings(path):
    """Yield (time, extra labels, metrics text) for each reading in one recorded file."""
    with open(path, "rb") as f:
        data = f.read()
    blocks = "".join(complete_members(data)).split("### ")[1:]
    for block in blocks:
        header, _, body = block.partition("\n")
        ts, _, labels = header.partition(" ")
        yield float(ts), labels.strip(), body


def convert(paths, out):
    series = defaultdict(list)  # metric name -> [(labels, time, value)]
    for path in paths:
        for ts, extra, body in readings(path):
            for line in body.splitlines():
                if not line or line.startswith("#"):
                    continue
                m = SAMPLE.match(line)
                if not m:
                    continue
                name, inner, value = m.groups()
                if name.endswith("_created"):
                    continue  # creation times, not measurements
                labels = ",".join(p for p in (extra, inner) if p)
                series[name].append((labels, ts, value))
    lo = hi = None
    for name in sorted(series):
        out.write(f"# TYPE {name} unknown\n")
        for labels, ts, value in sorted(series[name]):
            out.write(f"{name}{{{labels}}} {value} {ts:.3f}\n")
            lo = ts if lo is None else min(lo, ts)
            hi = ts if hi is None else max(hi, ts)
    out.write("# EOF\n")
    return lo, hi


if __name__ == "__main__":
    import datetime

    lo, hi = convert(sys.argv[1:], sys.stdout)
    if lo is None:
        sys.exit("no readings found")
    fmt = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")  # noqa: E731
    print(f"readings from {fmt(lo)} to {fmt(hi)}", file=sys.stderr)
