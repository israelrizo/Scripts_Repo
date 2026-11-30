"""Live metrics from InfluxDB written by JMeter's InfluxdbBackendListenerClient (InfluxQL / v1 API).

Schema written by JMeter (measurement "jmeter" by default):
  transaction=internal                         -> minAT, maxAT, meanAT, startedT, endedT  (virtual users)
  transaction=all, statut=all                  -> count, countError, hit, avg, min, max, pct95.0 ...
  transaction=<label>, statut=all|ok|ko        -> count, avg, min, max, pctXX
  transaction=<label>, responseCode, responseMessage -> count   (only for failed samples)
Optional user tags (TAG_host=${__machineName()}) are respected when summing slaves.

Every chart is an independent query: one failing panel never breaks the whole page.
"""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from defusedxml import ElementTree as ET

from .config import _env
from . import projects

INFLUX_URL = _env("SR_INFLUX_URL", "http://localhost:8086").rstrip("/")
INFLUX_USER = _env("SR_INFLUX_USER", "")
INFLUX_PASSWORD = _env("SR_INFLUX_PASSWORD", "")
INFLUX_TOKEN = _env("SR_INFLUX_TOKEN", "")  # InfluxDB 2.x (v1-compatible /query with DBRP mapping)
INFLUX_TIMEOUT = int(_env("SR_INFLUX_TIMEOUT", "20"))
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")


class InfluxError(RuntimeError):
    pass


def base_url(open_tunnel=True):
    """Local mode: SR_INFLUX_URL. AWS mode: the SSM tunnel to the Master's InfluxDB (opened on demand)."""
    from . import settings, tunnels
    if not settings.aws_mode():
        return INFLUX_URL
    try:
        if open_tunnel and settings.get()["tunnels"].get("auto_influx", True):
            return tunnels.ensure("influx")
        d = tunnels._def("influx")
        from . import aws
        if not aws.port_open(d["local_port"]):
            raise InfluxError("InfluxDB tunnel is closed (Servers → Tunnels)")
        return f"http://127.0.0.1:{d['local_port']}"
    except tunnels.TunnelError as exc:
        raise InfluxError(f"InfluxDB tunnel: {exc}")
    except Exception as exc:  # noqa: BLE001 - AwsError etc.
        if isinstance(exc, InfluxError):
            raise
        raise InfluxError(f"InfluxDB tunnel: {exc}")


def _q(s):
    """Quote an InfluxQL string literal (values are pre-validated with NAME_RE)."""
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def query(db, q, open_tunnel=True, timeout=None):
    url = base_url(open_tunnel)
    params = {"q": q, "epoch": "ms"}
    if db:
        params["db"] = db
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{url}/query", data=data, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    if INFLUX_TOKEN:
        req.add_header("Authorization", f"Token {INFLUX_TOKEN}")
    elif INFLUX_USER:
        token = base64.b64encode(f"{INFLUX_USER}:{INFLUX_PASSWORD}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout or INFLUX_TIMEOUT) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        try:
            detail = json.loads(detail).get("error", detail)
        except ValueError:
            pass
        hint = {401: " (set SR_INFLUX_USER/PASSWORD or SR_INFLUX_TOKEN)",
                404: " (InfluxDB 2.x needs a DBRP mapping for this database)"}.get(exc.code, "")
        raise InfluxError(f"InfluxDB HTTP {exc.code}{hint}: {detail}")
    except Exception as exc:  # noqa: BLE001 - surface any connectivity error to the UI
        raise InfluxError(f"InfluxDB not reachable at {url}: {exc}")
    results = body.get("results", [])
    if body.get("error"):
        raise InfluxError(body["error"])
    for r in results:
        if "error" in r:
            raise InfluxError(r["error"])
    return results


def _series(result):
    return result.get("series", []) if result else []


def _first(results):
    return results[0] if results else {}


def ping():
    try:
        query(None, "SHOW DATABASES", open_tunnel=False)  # a status check never opens tunnels by itself
        return True, base_url(False)
    except InfluxError as exc:
        return False, str(exc)


def databases():
    res = _first(query(None, "SHOW DATABASES"))
    return sorted(v[0] for s in _series(res) for v in s.get("values", []) if v and v[0] != "_internal")


def create_database(db):
    """CREATE DATABASE (InfluxDB 1.x; a no-op when it already exists)."""
    _check(db)
    try:
        query(None, f'CREATE DATABASE "{db}"')
    except InfluxError as exc:
        hint = (" — the InfluxDB user needs admin rights to create databases" if "authoriz" in str(exc).lower()
                else "")
        raise InfluxError(f"Could not create database {db}: {exc}{hint}")


PROTECTED = {"_internal"}


def usage():
    """{db: [projects whose tagged scripts write to it]} for every project of this repository."""
    out = {}
    for p in projects.list_projects():
        try:
            for t in project_targets(p["name"]):
                if t["valid"]:
                    out.setdefault(t["db"], set()).add(p["name"])
        except projects.ProjectError:
            continue
    return {k: sorted(v) for k, v in out.items()}


def _guard(db, action):
    _check(db)
    if db in PROTECTED:
        raise InfluxError(f"{db} belongs to InfluxDB itself and cannot be {action}")
    users_ = usage().get(db)
    if users_:
        raise InfluxError(f"{db} is still used by the Backend Listener of {', '.join(users_)}: point those scripts "
                          f"to the right database first, then it can be {action}")
    if db not in databases():
        raise InfluxError(f"Database {db} does not exist")


def drop_database(db):
    """DROP DATABASE: deletes every metric in it, there is no undo."""
    _guard(db, "deleted")
    query(None, f'DROP DATABASE "{db}"')


def rename_database(old, new, log=lambda m: None):
    """InfluxDB 1.x cannot rename: create `new`, copy every measurement of `old` into it (tags kept), and drop `old`
    only when every copy succeeded. `new` may already exist (the data is added to it). Returns points copied."""
    _check(new)
    if old == new:
        raise InfluxError("The new name is the same as the current one")
    if new in PROTECTED:
        raise InfluxError(f"{new} is reserved by InfluxDB")
    _guard(old, "renamed")
    create_database(new)
    res = _first(query(old, "SHOW MEASUREMENTS"))
    measurements = [v[0] for s in _series(res) for v in s.get("values", []) if v]
    copied = 0
    for m in measurements:
        if not NAME_RE.match(m):
            raise InfluxError(f"Unexpected measurement name {m!r}: nothing was deleted")
        out = _first(query(old, f'SELECT * INTO "{new}".."{m}" FROM "{old}".."{m}" GROUP BY *', timeout=600))
        n = sum(int(v[1] or 0) for s in _series(out) for v in s.get("values", []) if len(v) > 1)
        copied += n
        log(f"{m}: {n} points copied")
    query(None, f'DROP DATABASE "{old}"')
    return copied


def database_status(dbs):
    """{db: True/False} existence of each database (raises InfluxError when InfluxDB is unreachable)."""
    have = set(databases())
    return {d: d in have for d in dbs}


def _host_of(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def ours(url, master_ip=""):
    """True when a Backend Listener URL writes to the InfluxDB this app talks to (the Master's, or SR_INFLUX_URL in
    local mode). Listeners pointing somewhere else are left alone."""
    if not url or "${" in url:
        return False
    host = _host_of(url)
    return host in {"localhost", "127.0.0.1", _host_of(INFLUX_URL)} | ({master_ip.lower()} if master_ip else set())


def ensure_for_script(jmx, log, master_ip="", props=None):
    """Before a run: create the databases the script's Backend Listeners write to when they are missing.
    Returns the list of databases created."""
    every = listener_targets(jmx, props)
    for t in every:
        if not NAME_RE.match(t["db"] or ""):
            log(f"influx: could not tell the database of influxdbUrl {t['raw_url']} (resolved: {t['url']}): not checked")
    targets = [t for t in every if NAME_RE.match(t["db"] or "")]
    mine = sorted({t["db"] for t in targets if ours(t["url"], master_ip)})
    for t in targets:
        if t["db"] not in mine:
            log(f"influx: {t['db']} is written to {_host_of(t['url']) or t['url']}, not this InfluxDB: not checked")
    if not mine:
        return []
    status = database_status(mine)
    created = []
    for db in mine:
        if not status[db]:
            create_database(db)
            created.append(db)
            log(f"influx: database {db} did not exist, created")
    if not created:
        log(f"influx: database{'s' if len(mine) > 1 else ''} {', '.join(mine)} ready")
    return created


def applications(db, measurement="jmeter"):
    _check(db, measurement)
    res = _first(query(db, f'SHOW TAG VALUES FROM "{measurement}" WITH KEY = "application"'))
    return sorted(v[1] for s in _series(res) for v in s.get("values", []) if len(v) > 1)


def _check(*names):
    for n in names:
        if not NAME_RE.match(n or ""):
            raise InfluxError(f"Invalid name '{n}'")


# --------------------------------------------------------------------------- JMX discovery
PROP_ARG = re.compile(r"^-[JG]([A-Za-z0-9_.\-]+)=(.*)$")
P_FUNC = re.compile(r"\$\{__(P|property)\(([^()]*)\)\}")
VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.\-]*)\}")


def parse_props(args):
    """['-Jinflux_url=http://…', '-Gapp=X', …] (or one string) -> {name: value}; later ones win."""
    if isinstance(args, str):
        args = args.split()
    out = {}
    for a in args or []:
        m = PROP_ARG.match(a.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def meta_props(meta):
    """JMeter properties a run used: the tag's EXTRA_ARGS, then the run's own -J/-G (run_by_tag.sh order)."""
    t = {}
    try:
        t = projects.get_tag(meta.get("project", ""), meta.get("tag", "")) or {}
    except projects.ProjectError:
        pass
    return parse_props((t.get("extra_args") or "").split() + list(meta.get("props") or []))


def _variables(tree):
    """User Defined Variables of the plan (Test Plan + enabled 'User Defined Variables' elements)."""
    out = {}
    for el in tree.iter():
        if el.tag == "Arguments" and el.get("enabled") == "false":
            continue
        if el.tag != "Arguments" and el.get("name") != "TestPlan.user_defined_variables":
            continue
        for arg in el.iter("elementProp"):
            n = arg.find("./stringProp[@name='Argument.name']")
            v = arg.find("./stringProp[@name='Argument.value']")
            if n is not None and n.text and v is not None:
                out.setdefault(n.text.strip(), (v.text or "").strip())
    return out


def resolve(value, props=None, variables=None):
    """Resolve what JMeter would at run time: ${__P(name,default)}, ${__property(name,var,default)} with the
    -J/-G properties of the run (else the default), and ${VAR} from the User Defined Variables."""
    props, variables = props or {}, variables or {}

    def func(m):
        parts = [x.strip() for x in m.group(2).split(",")]
        name = parts[0]
        if m.group(1) == "P":
            default = ",".join(parts[1:]) if len(parts) > 1 else "1"
        else:
            default = ",".join(parts[2:]) if len(parts) > 2 else ""
        return props.get(name, default)

    for _ in range(6):   # nested: ${__P(influx_url,${INFLUX})}, variables built from properties...
        new = P_FUNC.sub(func, VAR.sub(lambda m: variables.get(m.group(1), m.group(0)), value))
        if new == value:
            break
        value = new
    return value


def listener_targets(jmx: Path, props=None):
    """Return [{db, application, url, …}] for each enabled InfluxDB Backend Listener of a JMX, with ${…} resolved
    like JMeter does (props: the run's -J/-G properties, see meta_props / parse_props). `raw_url` keeps the text
    of the script and `unresolved` flags values that still depend on something only known at run time."""
    out = []
    try:
        tree = ET.parse(str(jmx))
    except Exception:  # noqa: BLE001 - malformed/hostile XML just means "no listener found"
        return out
    props = props or {}
    variables = _variables(tree)
    for bl in tree.iter("BackendListener"):
        if bl.get("enabled") == "false":
            continue
        cls = bl.find("./stringProp[@name='classname']")
        if cls is None or "influxdb" not in (cls.text or "").lower():
            continue
        args = {}
        for el in bl.iter("elementProp"):
            name = el.find("./stringProp[@name='Argument.name']")
            val = el.find("./stringProp[@name='Argument.value']")
            if name is not None and val is not None:
                args[name.text] = (val.text or "").strip()
        raw_url = args.get("influxdbUrl", "")
        url = resolve(raw_url, props, variables)
        app = resolve(args.get("application", ""), props, variables)
        db = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("db", [""])[0].strip()
        out.append({"db": db, "application": app, "url": url, "raw_url": raw_url,
                    "measurement": resolve(args.get("measurement", "jmeter"), props, variables) or "jmeter",
                    "localhost": "localhost" in url or "127.0.0.1" in url,
                    "host_tag": any(k.startswith("TAG_") for k in args),
                    "unresolved": "${" in url or "${" in app})
    return out


def listener_report(project):
    """Why the tagged scripts of a project show no InfluxDB target: [{script, listener, reason}] per Backend
    Listener that was skipped, or per script that has none (shown by the Live monitor tab)."""
    base = projects.project_dir(project)
    out, seen = [], set()
    for t in projects.parse_tags(project):
        if t["script"] in seen:
            continue
        seen.add(t["script"])
        if not t["exists"]:
            out.append({"script": t["script"], "listener": "", "reason": "the script file of the tag does not exist"})
            continue
        try:
            tree = ET.parse(str(base / t["script"]))
        except Exception as exc:  # noqa: BLE001
            out.append({"script": t["script"], "listener": "", "reason": f"the JMX cannot be read ({exc})"})
            continue
        found = False
        for bl in tree.iter("BackendListener"):
            found = True
            cls = (bl.find("./stringProp[@name='classname']") is not None
                   and bl.find("./stringProp[@name='classname']").text) or ""
            name = bl.get("testname") or "Backend Listener"
            if bl.get("enabled") == "false":
                out.append({"script": t["script"], "listener": name, "reason": "disabled"})
            elif "influxdb" not in cls.lower():
                out.append({"script": t["script"], "listener": name,
                            "reason": f"its implementation is {cls.rsplit('.', 1)[-1] or 'empty'}, not "
                                      "InfluxdbBackendListenerClient"})
        if not found:
            out.append({"script": t["script"], "listener": "", "reason": "no Backend Listener in this file"})
    return out


def project_targets(project):
    base = projects.project_dir(project)
    seen, out = set(), []
    for t in projects.parse_tags(project):
        if not t["exists"]:
            continue
        for tgt in listener_targets(base / t["script"], parse_props(t.get("extra_args") or "")):
            key = (tgt["db"], tgt["application"], tgt["raw_url"])
            if key in seen:
                continue
            seen.add(key)
            # listed even when the database cannot be told, so the page says why instead of "no listener found"
            tgt["valid"] = bool(NAME_RE.match(tgt["db"] or "") and NAME_RE.match(tgt["application"] or ""))
            tgt["script"] = t["script"]
            out.append(tgt)
    return out


# --------------------------------------------------------------------------- dashboard
def _bucket(start_ms, end_ms):
    span = max(1, (end_ms - start_ms) / 1000)
    for b in (5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200):
        if span / b <= 240:
            return b
    return 86400


def _points(res, col=1):
    out = []
    for s in _series(res):
        for v in s.get("values", []):
            if len(v) > col and v[col] is not None:
                out.append([v[0], v[col]])
    return out


def _panel_queries(app, start_ms, end_ms, measurement, b):
    m = f'"{measurement}"'
    tr = f"time >= {int(start_ms)}ms AND time <= {int(end_ms)}ms"
    where = f'"application" = {_q(app)} AND {tr}'
    gb = f"GROUP BY time({b}s) fill(none)"
    real_tx = '"transaction" != \'all\' AND "transaction" != \'internal\''
    return {
        # virtual users: max per slave/host, summed (outer query needs its own time range)
        "vusers": [
            f'SELECT sum("u") FROM (SELECT max("maxAT") AS "u" FROM {m} WHERE {where} AND "transaction" = \'internal\' '
            f'GROUP BY time({b}s), "host" fill(none)) WHERE {tr} {gb}',
            # fallback without subquery (very old InfluxDB or no host tag)
            f'SELECT max("maxAT") FROM {m} WHERE {where} AND "transaction" = \'internal\' {gb}',
        ],
        "rates": [
            f'SELECT sum("hit") / {b} AS "hps", sum("countError") / {b} AS "eps", mean("avg") AS "avg", '
            f'max("pct95.0") AS "p95" FROM {m} WHERE {where} AND "transaction" = \'all\' AND "statut" = \'all\' {gb}',
        ],
        "totals": [
            f'SELECT sum("count") AS "req", sum("countError") AS "err", mean("avg") AS "avg", '
            f'max("pct95.0") AS "p95", max("max") AS "max" FROM {m} '
            f'WHERE {where} AND "transaction" = \'all\' AND "statut" = \'all\'',
        ],
        "codes": [
            f'SELECT sum("count") FROM {m} WHERE {where} AND "responseCode" != \'\' GROUP BY "responseCode"',
        ],
        "tx": [
            f'SELECT sum("count") AS "count", mean("avg") AS "avg", max("pct95.0") AS "p95", max("max") AS "max" '
            f'FROM {m} WHERE {where} AND "statut" = \'all\' AND {real_tx} GROUP BY "transaction"',
        ],
        "tx_err": [
            f'SELECT sum("count") FROM {m} WHERE {where} AND "statut" = \'ko\' AND {real_tx} GROUP BY "transaction"',
        ],
        "tx_p95": [
            f'SELECT max("pct95.0") FROM {m} WHERE {where} AND "statut" = \'all\' AND {real_tx} '
            f'GROUP BY time({b}s), "transaction" fill(none)',
        ],
    }


def _run_panels(db, queries):
    out, errors = {}, {}
    for name, candidates in queries.items():
        last = None
        for q in candidates:
            try:
                out[name] = _first(query(db, q))
                last = None
                break
            except InfluxError as exc:
                last = str(exc)
                if "not reachable" in last:
                    raise
        if last:
            out[name] = {}
            errors[name] = last
    return out, errors


def dashboard(db, app, start_ms, end_ms, measurement="jmeter"):
    _check(db, app, measurement)
    b = _bucket(start_ms, end_ms)
    res, errors = _run_panels(db, _panel_queries(app, start_ms, end_ms, measurement, b))

    rates = {"hps": [], "eps": [], "avg": [], "p95": []}
    for s in _series(res["rates"]):
        cols = s.get("columns", [])
        for v in s.get("values", []):
            for k in rates:
                if k in cols and v[cols.index(k)] is not None:
                    rates[k].append([v[0], round(v[cols.index(k)], 2)])

    totals = {"req": 0, "err": 0, "avg": None, "p95": None, "max": None}
    for s in _series(res["totals"]):
        cols, vals = s.get("columns", []), s.get("values") or [[]]
        row = vals[0]
        totals.update({k: row[cols.index(k)] for k in list(totals) if k in cols and cols.index(k) < len(row)})
    req, err = totals["req"] or 0, totals["err"] or 0
    totals["error_pct"] = round(err * 100.0 / req, 2) if req else 0.0

    codes = {}
    for s in _series(res["codes"]):
        vals = s.get("values") or [[None, 0]]
        codes[s.get("tags", {}).get("responseCode", "?")] = vals[0][1] or 0
    ok = max(0, req - err)
    pie = [{"code": "OK (2xx/3xx)", "count": ok}] if ok else []
    pie += [{"code": str(c), "count": n} for c, n in sorted(codes.items(), key=lambda kv: -kv[1])]

    tx = {}
    for s in _series(res["tx"]):
        name = s.get("tags", {}).get("transaction")
        cols, row = s.get("columns", []), (s.get("values") or [[]])[0]
        tx[name] = {"transaction": name, "errors": 0,
                    **{k: (row[cols.index(k)] if k in cols else None) for k in ("count", "avg", "p95", "max")}}
    for s in _series(res["tx_err"]):
        name = s.get("tags", {}).get("transaction")
        tx.setdefault(name, {"transaction": name, "count": 0, "avg": None, "p95": None, "max": None})
        tx[name]["errors"] = (s.get("values") or [[None, 0]])[0][1] or 0
    for t in tx.values():
        t["error_pct"] = round((t["errors"] or 0) * 100.0 / t["count"], 2) if t.get("count") else 0.0

    p95_tx = {}
    for s in _series(res["tx_p95"]):
        p95_tx[s.get("tags", {}).get("transaction")] = [[v[0], round(v[1], 1)] for v in s.get("values", [])
                                                         if v[1] is not None]
    top = sorted(tx.values(), key=lambda t: -(t.get("p95") or 0))[:8]

    return {
        "bucket_s": b, "vusers": _points(res["vusers"]), "hps": rates["hps"], "eps": rates["eps"],
        "avg": rates["avg"], "p95": rates["p95"], "totals": totals, "codes": pie,
        "transactions": sorted(tx.values(), key=lambda t: t["transaction"] or ""),
        "p95_by_tx": {t["transaction"]: p95_tx.get(t["transaction"], []) for t in top},
        "errors": errors,
    }


# --------------------------------------------------------------------------- diagnostics
def diagnostics(db="", app="", measurement="jmeter", minutes=60):
    """Step-by-step checks shown on the admin Settings page."""
    steps = []

    def step(name, fn):
        t0 = time.time()
        try:
            detail = fn()
            steps.append({"name": name, "ok": True, "detail": detail, "ms": round((time.time() - t0) * 1000)})
            return True
        except Exception as exc:  # noqa: BLE001
            steps.append({"name": name, "ok": False, "detail": str(exc), "ms": round((time.time() - t0) * 1000)})
            return False

    if not step("Connect to InfluxDB", lambda: f"databases: {', '.join(databases()) or 'none'}"):
        return steps
    if not db:
        return steps
    step(f"Measurements in {db}", lambda: ", ".join(
        v[0] for s in _series(_first(query(db, "SHOW MEASUREMENTS"))) for v in s.get("values", [])) or "none")
    step(f'Applications in "{measurement}"', lambda: ", ".join(applications(db, measurement)) or "none")
    if not app:
        return steps

    def last_point():
        res = _first(query(db, f'SELECT last("count") FROM "{measurement}" WHERE "application" = {_q(app)}'))
        pts = _points(res)
        if not pts:
            return "no points written yet for this application"
        age = (time.time() * 1000 - pts[0][0]) / 1000
        return f"last sample {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(pts[0][0] / 1000))} ({age:,.0f} s ago)"
    step("Last sample written", last_point)

    end = int(time.time() * 1000)
    start = end - minutes * 60 * 1000
    b = _bucket(start, end)
    for name, candidates in _panel_queries(app, start, end, measurement, b).items():
        def run(cands=candidates):
            errs = []
            for q in cands:
                try:
                    res = _first(query(db, q))
                    n = sum(len(s.get("values", [])) for s in _series(res))
                    return f"{n} rows" + (" (fallback query)" if errs else "")
                except InfluxError as exc:
                    errs.append(str(exc))
            raise InfluxError(" | ".join(errs))
        step(f"Panel query: {name} (last {minutes} min)", run)
    return steps
