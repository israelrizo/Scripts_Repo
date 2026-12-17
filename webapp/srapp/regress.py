"""Did this test come out worse than before? Compares each transaction of a finished test with the project's baseline or,
without one, with the median of the last tests that asked for the same load, and says so in words.

Two tests of the same system never give the same numbers, so a difference counts only when it is over the percentage of
the project AND over FLOOR ms AND, with several tests to compare with, worse than all of them. Only like with like: same
script, users, ramp-up, duration, number of Slaves and other properties. It never changes the verdict.
"""
import json
import math
from pathlib import Path
from statistics import median

from . import projects, report, runner
from .measure import MIN_TX

PCT = 15                 # default of "worse than before" (%)
FLOOR = 30               # ms: less than this is noise whatever the percentage
ERR = 1.0                # points of error rate
LAST, NEED = 5, 3        # earlier tests used, and how many are needed without a baseline
MAX_TX = 50              # transactions shared with the team per test
UNFIT = {"generator", "few"}         # alerts of measure.py that make the times useless for comparing


def limit(project):
    """Percentage of the project; 0 = do not compare."""
    raw = str(report.load_defaults(project).get("reg_pct", "")).strip()
    try:
        return max(0.0, float(raw)) if raw else float(PCT)
    except ValueError:
        return float(PCT)


# --------------------------------------------------------------------------- data of each test
def compact(project, rd, most=None):
    """{transaction: [samples, avg, p95, error %, tps]} of a result of this computer; only the `most` busiest (to share
    it with the team) when given."""
    try:
        s = projects.result_stats(project, rd)
    except projects.ProjectError:
        return {}
    top = sorted((n for n in s if n != "Total"), key=lambda n: -(s[n]["samples"] or 0))[:most]
    return {n: [s[n]["samples"] or 0, s[n]["avg"], s[n]["p95"], s[n]["error_pct"], s[n]["tps"]]
            for n in (["Total"] if "Total" in s else []) + top}


def _signature(run):
    load = run.get("load")
    if not isinstance(load, dict) or not load.get("groups"):
        return None
    slaves = run["slaves"] if isinstance(run.get("slaves"), int) else len(run.get("remote_hosts") or [])
    return json.dumps([load["groups"], load.get("other"), slaves])


def _numbers(run):
    rd = run.get("result_dir") or run.get("result_remote_only")
    tx = compact(run["project"], rd) if rd else {}
    if not tx and isinstance(run.get("tx"), dict):     # shared by a teammate: no need to download the report
        tx = {str(n): v for n, v in run["tx"].items()
              if isinstance(v, list) and len(v) == 5 and all(isinstance(x, (int, float)) for x in v)}
    return tx


def _runs(project):
    """Tests of the project known here, mine and of the team, newest first."""
    from . import team
    found = {r["id"]: r for r in team.cached_history().values() if r.get("project") == project and not r.get("legacy")}
    for m in runner.list_runs(project=project, limit=500):
        if m.get("kind") == "test":
            found[m["id"]] = {**found.get(m["id"], {}), **m, "slaves": len(m.get("remote_hosts") or [])}
    return sorted(found.values(), key=lambda r: r.get("started") or 0, reverse=True)


def _usable(run):
    """Fit to be what the others are compared with. One that already came out worse is not: the next test with the same
    problem would look normal. If that is the new normal, somebody says so by making it the baseline."""
    reg = run.get("regression") or {}
    if reg.get("judged") and reg.get("worse"):
        return False
    bad = {a.get("k") for a in run.get("measure") or [] if a.get("level") == "warn"}
    return run.get("status") == "finished" and not run.get("auto_stop") and not bad & (UNFIT | {"errors"})


# --------------------------------------------------------------------------- comparison
def compare(now, before, pct):
    """(worse, better, gone) between one test and the earlier ones: lists of {name, what, was, now, pct}."""
    worse, better = [], []
    single = len(before) == 1

    def judge(name, what, i, sign, least, relative=True):
        old = [b[name][i] for b in before if name in b and b[name][0] >= MIN_TX]
        if len(old) < (1 if single else NEED) or now[name][0] < MIN_TX:
            return
        was, new = median(old), now[name][i]
        diff = (new - was) * sign                            # positive = worse
        need = max(least, was * pct / 100) if relative else least
        row = {"name": name, "what": what, "was": was, "now": new,
               "pct": round(abs(new - was) * 100 / was) if was else None}
        if diff > need and all((new - o) * sign > 0 for o in old):
            worse.append(row)
        elif -diff > need and all((new - o) * sign < 0 for o in old):
            better.append(row)
    for name in now:
        judge(name, "p95", 2, 1, FLOOR)
        judge(name, "err", 3, 1, ERR, relative=False)
    if "Total" in now:
        judge("Total", "tps", 4, -1, 0.5)
    for rows in (worse, better):                             # the whole test first, then the biggest difference
        rows.sort(key=lambda r: (r["name"] != "Total", -(r["pct"] or 0)))
    gone = [n for n in before[0] if all(n in b for b in before) and n not in now]
    return worse, better, gone


def baseline_to_bring(project, script):
    """The baseline of a script when its numbers are not here nor in the team's records, or ''."""
    from . import compare as baselines
    base = baselines.baselines(project).get(Path(script or "").stem)
    if not base or not limit(project) or _here(project, base):
        return ""
    return "" if any(base in (r.get("result_dir"), r.get("result_remote_only")) and _numbers(r) for r in _runs(project)) else base


def _here(project, rd):
    try:
        return bool(projects.result_dir(project, rd))
    except projects.ProjectError:
        return False


def clean(reg):
    """The comparison in the record of another computer, only with what the pages can show; None when it is not one."""
    if not isinstance(reg, dict):
        return None

    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

    def texts(k):
        v = reg.get(k)
        return [x[:500] for x in v if isinstance(x, str)][:20] if isinstance(v, list) else []

    def rows(k):
        v = reg.get(k)
        return [{"name": str(r.get("name"))[:300], "what": r["what"], "was": r["was"], "now": r["now"], "pct": r["pct"] if num(r.get("pct")) else None}
                for r in (v if isinstance(v, list) else [])
                if isinstance(r, dict) and r.get("what") in ("p95", "err", "tps") and num(r.get("was")) and num(r.get("now"))]
    return {"judged": reg.get("judged") is True, "ref": reg.get("ref") if reg.get("ref") in ("baseline", "history") else "",
            "against": texts("against"), "pct": reg["pct"] if num(reg.get("pct")) else PCT, "worse": rows("worse"), "better": rows("better"),
            "notes": texts("notes")}


def of_run(meta):
    """What to say about a finished test: {judged, ref, against, worse, better, notes}; None when there is nothing to
    compare (no report, stopped before its end, or turned off). It only looks at what is already here: the end of a test
    does not wait for a download (see baseline_to_bring)."""
    from . import compare as baselines
    project, rd = meta["project"], meta.get("result_dir")
    pct = limit(project)
    if not pct or not rd or meta.get("status") != "finished" or meta.get("auto_stop"):
        return None
    now = compact(project, rd)
    if not now:
        return None
    out = {"judged": False, "ref": "", "against": [], "pct": pct, "worse": [], "better": [], "notes": []}
    unfit = [a for a in meta.get("measure") or [] if a.get("level") == "warn" and a.get("k") in UNFIT]
    if unfit:
        out["notes"].append("Not compared: its own measurement is doubtful.")
        return out
    sign, runs = _signature(meta), [r for r in _runs(project) if r["id"] != meta["id"] and r.get("script") == meta.get("script")
                                    and (r.get("started") or 0) < (meta.get("started") or 0)]
    same = [r for r in runs if sign and _usable(r) and _signature(r) == sign]
    before = [(r, n) for r, n in ((r, _numbers(r)) for r in same[:LAST * 2]) if n][:LAST]

    base, sure = baselines.baselines(project).get(report._script_name(rd)), True
    if base and base != rd:
        rec = next((r for r in runs if base in (r.get("result_dir"), r.get("result_remote_only"))),
                   {"project": project, "result_dir": base})
        theirs = _signature(rec)
        if theirs and sign and theirs != sign:
            out["notes"].append("The baseline had another load, so it is not compared with it.")
        else:
            sure = bool(theirs and sign)
            nums = _numbers(rec)
            if not nums:
                out["notes"].append("The report of the baseline on this computer has no statistics, so it is not compared with it: "
                                    "download it again from Reports, or choose another baseline." if _here(project, base) else
                                    "The report of the baseline is not on this computer: bring it in Reports → Fetch from Master.")
            elif sure or len(before) < NEED:
                out["ref"], before = "baseline", [(rec, nums)]
    if not out["ref"]:
        if len(before) < NEED:
            out["notes"].append(f"Nothing to compare with yet: it needs a baseline (Reports → ☆ Base) or {NEED} earlier "
                                f"tests with the same load, and there are {len(before)}."
                                if sign else "Nothing to compare with: the load of this test is not known.")
            return out
        out["ref"], sure = "history", True
    out["against"] = [r.get("result_dir") or r.get("result_remote_only") for r, _ in before]
    out["worse"], out["better"], gone = compare(now, [n for _, n in before], pct)
    out["judged"] = sure
    last = next((r.get("regression") or {} for r in runs if sign and _signature(r) == sign), {})
    if out["ref"] == "history" and last.get("judged") and last.get("worse"):
        out["notes"].append("The test before this one also came out worse and is not used to compare. If this is the new normal, "
                            "make it the baseline (Reports → ☆ Base).")
    if not sure:
        out["notes"].append("The load of the baseline is not known (it is from before this version): check that both tests asked "
                            "for the same before trusting the comparison.")
    if gone:
        out["notes"].append(f"No longer in the test: {', '.join(gone[:3])}" + (f" (+{len(gone) - 3})" if len(gone) > 3 else ""))
    mine = (meta.get("load") or {}).get("script")
    if mine and any((r.get("load") or {}).get("script") not in (None, mine) for r, _ in before):
        out["notes"].append("The script changed between these tests.")
    return out


def line(r):
    """One difference in words."""
    name = "The whole test" if r["name"] == "Total" else r["name"]
    if r["what"] == "err":
        return f"{name}: {r['now']:g} % of errors, before {r['was']:g} %"
    if r["what"] == "tps":
        return f"{name}: {r['now']:,.1f} requests per second, before {r['was']:,.1f}"
    return f"{name}: p95 {r['now']:,.0f} ms, before {r['was']:,.0f} ms" + (f" ({'+' if r['now'] > r['was'] else '-'}{r['pct']} %)" if r["pct"] is not None else "")


def lines(reg, most=6):
    """The differences for the worse, for e-mail, Chat and Jira; [] when there are none or they are not sure."""
    if not reg or not reg.get("judged"):
        return []
    rows = [line(r) for r in reg.get("worse") or []]
    return rows[:most] + ([f"{len(rows) - most} more"] if len(rows) > most else [])
