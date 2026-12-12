"""Turn metrics recorded during GPU runs (gpu/scripts/scrape_metrics.py) into the OpenMetrics
text that `promtool tsdb create-blocks-from openmetrics` loads into Prometheus.

    python3 monitoring/backfill.py results/metrics/*.prom.gz > runs.om

Each reading keeps the time it was taken, and gets the labels the recorder added (app, pod,
run, policy), so the dashboard's queries work on it as on live data. Every series is written
as type unknown: PromQL does not need the type, and it keeps the output valid for counters,
gauges and histogram series alike. The time range covered is printed to stderr.
"""
import gzip
import re
import sys
from collections import defaultdict

SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+\S+)?$")


def readings(path):
    """Yield (time, extra labels, metrics text) for each reading in one recorded file."""
    lines, cut_short = [], False
    with gzip.open(path, "rt") as f:
        try:
            for line in f:
                lines.append(line)
        except (EOFError, gzip.BadGzipFile):
            cut_short = True  # the pod stopped mid-write
    blocks = "".join(lines).split("### ")[1:]
    if cut_short and blocks:
        blocks.pop()  # the last reading may be incomplete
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
