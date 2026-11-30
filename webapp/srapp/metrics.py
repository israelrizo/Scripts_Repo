"""Team metrics for the Dashboard page and the weekly report.

Sources: the team history shared on the Master (every engineer, AWS mode) plus the runs of this computer that are
not in it yet. Weeks go from Monday 00:00 to Sunday 23:59 in the scheduler's time zone; a project is *active* in a
week when it has at least one execution in it.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from . import projects, runner, scheduler, settings

MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre")
DAYS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
TEST_STATUSES = ("finished", "failed", "stopped", "interrupted", "running", "starting", "stopping")


def week_start(ref=None):
    """Monday 00:00 (aware, scheduler time zone) of the week that contains `ref` (a date or datetime)."""
    tz = scheduler.tz() or scheduler.now().tzinfo
    if ref is None:
        ref = scheduler.now()
    if not isinstance(ref, datetime):
        ref = datetime(ref.year, ref.month, ref.day, tzinfo=tz)
    ref = ref.astimezone(tz)
    monday = ref - timedelta(days=ref.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def period_label(start, days=7):
    end = start + timedelta(days=days - 1)
    if start.month == end.month:
        return f"{start.day} al {end.day} de {MONTHS[end.month - 1].capitalize()} de {end.year}"
    if start.year == end.year:
        return f"{start.day} de {MONTHS[start.month - 1]} al {end.day} de {MONTHS[end.month - 1]} de {end.year}"
    return f"{start.day}/{start.month}/{start.year} al {end.day}/{end.month}/{end.year}"


def short_period(start, days=7):
    """Header label like the template: '23 - 29 Noviembre' or '30 Nov - 6 Dic'."""
    end = start + timedelta(days=days - 1)
    if start.month == end.month:
        return f"{start.day} - {end.day} {MONTHS[end.month - 1].capitalize()}"
    return f"{start.day} {MONTHS[start.month - 1][:3].capitalize()} - {end.day} {MONTHS[end.month - 1][:3].capitalize()}"


def short_project(name):
    return (name or "").replace(projects.Config.PROJECT_SUFFIX, "")


def _who(r):
    return r.get("email") or r.get("user") or "unknown"


def all_runs():
    """Every known test execution: [{id, project, tag, who, started, ended, status, verdict, error_pct, p95,
    slaves, jira, jira_bug}] (epoch seconds), newest first."""
    rows = {}
    if settings.aws_mode():
        from . import team
        for r in team.history(limit=100000):
            if not r.get("id") or r.get("legacy"):
                continue
            rows[r["id"]] = r
    for m in runner.list_runs(limit=5000):
        if m.get("kind") != "test" or m["id"] in rows:
            continue
        rows[m["id"]] = dict(m, slaves=len(m.get("remote_hosts") or []))
    out = []
    for r in rows.values():
        t = r.get("totals") or {}
        out.append({"id": r["id"], "project": r.get("project") or "", "tag": r.get("tag") or "", "who": _who(r),
                    "started": r.get("started") or r.get("created") or 0, "ended": r.get("ended"),
                    "status": r.get("status") or "", "verdict": r.get("verdict") or "",
                    "error_pct": t.get("error_pct"), "p95": t.get("p95"), "slaves": r.get("slaves") or 0,
                    "jira": r.get("jira") or "", "jira_bug": (r.get("jira_bug") or {}).get("key", ""),
                    "notes": r.get("notes") or ""})
    out.sort(key=lambda r: r["started"], reverse=True)
    return out


def _hours(r):
    if not r["started"] or not r["ended"] or r["ended"] < r["started"]:
        return 0.0
    return (r["ended"] - r["started"]) / 3600


def _summary(runs):
    tests = [r for r in runs if r["status"] in TEST_STATUSES]
    return {"runs": len(tests), "engineers": len({r["who"] for r in tests}),
            "projects": len({r["project"] for r in tests}),
            "hours": round(sum(_hours(r) for r in tests), 1),
            "satisfactory": sum(1 for r in tests if r["verdict"] == "SATISFACTORIA"),
            "unsatisfactory": sum(1 for r in tests if r["verdict"] == "INSATISFACTORIA"),
            "failed": sum(1 for r in tests if r["status"] in ("failed", "interrupted")),
            "distributed": sum(1 for r in tests if r["slaves"])}


def week(start=None):
    """Everything the Dashboard and the weekly report show for the week that starts at `start` (a Monday)."""
    start = start or week_start()
    end = start + timedelta(days=7)
    t0, t1 = start.timestamp(), end.timestamp()
    p0 = (start - timedelta(days=7)).timestamp()
    runs = all_runs()
    cur = [r for r in runs if t0 <= r["started"] < t1]
    prev = [r for r in runs if p0 <= r["started"] < t0]

    by_eng = defaultdict(list)
    by_proj = defaultdict(list)
    for r in cur:
        by_eng[r["who"]].append(r)
        by_proj[r["project"]].append(r)
    engineers = [{"who": w, "runs": len(rs), "projects": sorted({short_project(r["project"]) for r in rs}),
                  "tags": [t for t, _ in Counter(r["tag"] for r in rs).most_common(6)],
                  "hours": round(sum(_hours(r) for r in rs), 1),
                  "unsatisfactory": sum(1 for r in rs if r["verdict"] == "INSATISFACTORIA")}
                 for w, rs in by_eng.items()]
    engineers.sort(key=lambda e: (-e["runs"], e["who"]))

    last_any = {}
    for r in runs:
        last_any.setdefault(r["project"], r)
    known = [p["name"] for p in projects.list_projects()]
    project_rows = []
    for name in sorted(set(known) | set(by_proj)):
        rs = by_proj.get(name, [])
        last = last_any.get(name)
        project_rows.append({
            "name": name, "label": short_project(name), "active": bool(rs), "runs": len(rs),
            "engineers": sorted({r["who"] for r in rs}),
            "tags": [t for t, _ in Counter(r["tag"] for r in rs).most_common(6)],
            "first": min((r["started"] for r in rs), default=None), "last_week": max((r["started"] for r in rs), default=None),
            "last": last["started"] if last else None, "last_by": last["who"] if last else "",
            "satisfactory": sum(1 for r in rs if r["verdict"] == "SATISFACTORIA"),
            "unsatisfactory": sum(1 for r in rs if r["verdict"] == "INSATISFACTORIA"),
            "failed": sum(1 for r in rs if r["status"] in ("failed", "interrupted")),
            "bugs": sorted({r["jira_bug"] for r in rs if r["jira_bug"]})})
    project_rows.sort(key=lambda p: (not p["active"], -p["runs"], p["label"]))

    daily = [0] * 7
    for r in cur:
        d = datetime.fromtimestamp(r["started"], start.tzinfo)
        daily[(d.date() - start.date()).days] += 1

    return {"start": start, "end": end - timedelta(seconds=1), "label": period_label(start), "short": short_period(start), "summary": _summary(cur),
            "previous": _summary(prev), "engineers": engineers, "projects": project_rows,
            "active_projects": [p for p in project_rows if p["active"]],
            "inactive_projects": [p for p in project_rows if not p["active"]],
            "daily": [{"day": DAYS[i], "date": (start + timedelta(days=i)).strftime("%d/%m"), "runs": n}
                      for i, n in enumerate(daily)],
            "runs": cur, "risks": [r for r in cur if r["verdict"] == "INSATISFACTORIA"
                                   or r["status"] in ("failed", "interrupted")],
            "next": upcoming(end)}


def upcoming(after, days=7):
    """Scheduled runs (mine and the team's) in the `days` after `after`: [{when, project, tag, by}]."""
    until = after + timedelta(days=days)
    out = []
    try:
        for s in scheduler.load():
            if not s.get("enabled", True):
                continue
            nxt = scheduler.next_run(s, after)
            if nxt and after <= nxt < until:
                out.append({"when": nxt, "project": s["project"], "tag": s["tag"], "by": s.get("created_by", "")})
    except Exception:  # noqa: BLE001 - a broken schedule file must not break the dashboard
        pass
    if settings.aws_mode():
        from . import team
        for t in team.team_schedules():
            if t.get("next_dt") and after <= t["next_dt"] < until:
                out.append({"when": t["next_dt"], "project": t.get("project", ""), "tag": t.get("tag", ""),
                            "by": t.get("by", "")})
    out.sort(key=lambda x: x["when"])
    return out
