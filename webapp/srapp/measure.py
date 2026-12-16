"""Can the numbers of a finished test be trusted? Looks for known ways a load test measures wrong and says so in words.

Runs when a test ends, with what the app already has: the statistics of JMeter's HTML report (every request, the numbers
to trust), the series in InfluxDB and the health of the generators. It never changes a result or the verdict.
Each alert is {k, level: warn | info, text}; the texts are in English and translated when shown.
"""
from statistics import median

MIN_SAMPLES = 200      # a p95 leaves out 5 %: with fewer than these it hangs on less than 10 requests
MIN_TX = 100


def _names(tx, most=3):
    names = [t["name"] for t in tx]
    return ", ".join(names[:most]) + (f" (+{len(names) - most})" if len(names) > most else "")


def slowdown(live):
    """(times slower, share of the throughput kept) between the first and the last third of the steady load, or None
    when the load was not steady long enough."""
    users, hps, avg = (dict(live.get(k) or []) for k in ("vusers", "hps", "avg"))
    top = max(users.values(), default=0)
    steady = [t for t in sorted(users) if users[t] >= top * 0.9 and hps.get(t) and avg.get(t)]
    if top <= 0 or len(steady) < 12:
        return None
    n = len(steady) // 3
    first, last = steady[:n], steady[-n - 1:-1]    # the last point is usually a piece of an interval
    a, b = (median(avg[t] for t in part) for part in (first, last))
    x, y = (median(hps[t] for t in part) for part in (first, last))
    return (b / a, y / x) if a and x else None


def check(totals, transactions=(), live=None, health=None):
    out = []

    def add(k, level, text):
        out.append({"k": k, "level": level, "text": text})
    samples = (totals or {}).get("samples") or 0
    for role, h in (health or {}).items():
        worst = max((h.get("problems") or {}).values(), default=0)
        if worst >= 10:
            add("generator", "warn", f"{role} was short of resources in {worst} % of the readings (CPU up to "
                                     f"{h.get('cpu', 0):.0f} %): part of the times may be the generator's, not the system's.")
    if samples:
        if samples < MIN_SAMPLES:
            add("few", "warn", f"Only {samples:,} requests: the percentiles depend on a handful of them. Run it longer "
                               "before comparing.")
        else:
            few = [t for t in transactions if 0 < t["samples"] < MIN_TX]
            if few:
                add("few-tx", "info", f"{_names(few)}: fewer than {MIN_TX} requests, their percentiles say little.")
        if (totals.get("error_pct") or 0) >= 5:
            add("errors", "warn", f"{totals['error_pct']:g} % of the requests failed and their times are in the averages "
                                  "and percentiles: do not read them as the speed of the system.")
    if live and samples:
        req = (live.get("totals") or {}).get("req") or 0
        ratio = req / samples
        if ratio > 1.1:
            add("double", "warn", f"The live charts counted {ratio:.1f} times the real requests ({req:,} against {samples:,}): "
                                  "usually the listener also counts the transaction controllers; it can also be two listeners "
                                  "in the script or another test with the same application name. For requests and "
                                  "throughput use the HTML report.")
        elif 0 < ratio < 0.9:
            add("lost", "warn", f"InfluxDB received {ratio * 100:.0f} % of the requests: the live charts of this test are "
                                "incomplete. The HTML report has them all.")
        p_live, p_all = (live.get("totals") or {}).get("p95"), totals.get("p95")
        if p_live and p_all and p_live > p_all * 1.3:
            add("p95", "info", f"The p95 of the live charts ({p_live:,.0f} ms) is that of the worst moment; the p95 of the "
                               f"whole test is {p_all:,.0f} ms.")
        slow = slowdown(live)
        if slow and slow[0] >= 1.5 and slow[1] <= 0.8:
            add("omission", "warn", f"With the same users the system became {slow[0]:.1f} times slower and JMeter sent "
                                    f"{(1 - slow[1]) * 100:.0f} % fewer requests: it waits for each answer, so real users "
                                    "would have waited more than these percentiles say.")
    return sorted(out, key=lambda a: a["level"] != "warn")


def of_run(meta):
    """Alerts of a finished run of this computer; None when there is no report to look at."""
    from . import influx, projects, report
    rd = meta.get("result_dir")
    raw = report._raw_stats(meta["project"], rd) if rd else {}
    if not raw:
        return None
    live = None
    try:
        targets = influx.listener_targets(projects.project_dir(meta["project"]) / meta["script"], influx.meta_props(meta))
        t = next((x for x in targets if influx.NAME_RE.match(x["db"] or "") and influx.NAME_RE.match(x["application"] or "")),
                 None)
        if t:
            live = influx.dashboard(t["db"], t["application"], int(meta["started"] * 1000) - 5000,
                                    int(meta["ended"] * 1000) + 15000, t["measurement"])
    except (influx.InfluxError, projects.ProjectError, KeyError, TypeError):
        pass     # without InfluxDB the rest is still worth looking at
    return check(report._totals(raw), report._transactions(raw), live, meta.get("health"))
