"""Summarize the bridge's usage.jsonl: requests and estimated tokens by day and model.

    python usage_report.py          # last 7 days
    python usage_report.py 30       # last 30 days

Counts may use upstream metadata, local tokenizers, or character estimates.
Historical entries use character estimates. See USAGE.md.
"""
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

LOG = Path(__file__).parent / "usage.jsonl"


def summarize(days=7, path=LOG):
    """{"days": {day: {model: totals}}, "totals": {model: totals}, "all": totals}"""
    since = time.time() - days * 86400
    new = lambda: {"calls": 0, "ok": 0, "blocked": 0, "errors": 0, "in": 0, "out": 0, "thinking": 0, "secs": 0.0}
    by_day = defaultdict(lambda: defaultdict(new))
    by_model, overall = defaultdict(new), new()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("ts", 0) < since:
                continue
            day = time.strftime("%Y-%m-%d", time.localtime(r["ts"]))
            for t in (by_day[day][r["model"]], by_model[r["model"]], overall):
                t["calls"] += 1
                o = r.get("outcome", "")
                t["ok" if o == "ok" else "blocked" if o == "blocked" else "errors"] += 1
                for k in ("in", "out", "thinking"):
                    t[k] += r.get(k, 0)
                t["secs"] += r.get("secs", 0)
    return {"days": {d: dict(m) for d, m in sorted(by_day.items())}, "totals": dict(by_model), "all": overall}


def fmt(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e3 else str(n)


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    s = summarize(days)
    if not s["all"]["calls"]:
        print(f"No usage logged in the last {days} days ({LOG}).")
        return
    row = "{:<12} {:<24} {:>6} {:>7} {:>8} {:>8} {:>9} {:>8}"
    print(f"Usage, last {days} days (mixed sources; unknown costs excluded; see USAGE.md)\n")
    print(row.format("day", "model", "calls", "blocked", "in", "out", "thinking", "avg s"))
    for day, models in s["days"].items():
        for model, t in sorted(models.items()):
            print(row.format(day, model, t["calls"], t["blocked"], fmt(t["in"]), fmt(t["out"]),
                             fmt(t["thinking"]), f"{t['secs'] / t['calls']:.1f}"))
    print()
    for model, t in sorted(s["totals"].items(), key=lambda kv: -kv[1]["in"]):
        print(row.format("total", model, t["calls"], t["blocked"], fmt(t["in"]), fmt(t["out"]),
                         fmt(t["thinking"]), f"{t['secs'] / t['calls']:.1f}"))
    a = s["all"]
    print(f"\nAll models: {a['calls']} upstream calls ({a['blocked']} blocked, {a['errors']} errors), "
          f"~{fmt(a['in'] + a['out'] + a['thinking'])} tokens")


if __name__ == "__main__":
    main()
