"""How much load a script can be asked for: whether its users, ramp-up and duration come from a property of the run
(-Jthreads=200) or are written inside the .jmx, where the app cannot change them.

The scripts of the team that can do it read `threads`, `rampup` and `duration` with ${__P(name,default)}; prepare() leaves
a script with fixed numbers like that, with the same numbers as defaults, so it runs as before until somebody asks for
another load. The .jmx is read and edited as text: it is fast and nothing else of the file changes.
"""
import hashlib
import re
from pathlib import Path

from defusedxml import ElementTree as ET

from . import projects
from .repolock import edits_repo

NAMES = {"users": "threads", "ramp": "rampup", "duration": "duration"}
GROUP = re.compile(r"<((?:[\w.]+\.)?(?:ThreadGroup|SteppingThreadGroup|UltimateThreadGroup|ConcurrencyThreadGroup|"
                   r"ArrivalsThreadGroup|FreeFormArrivalsThreadGroup))\b([^>]*)>(.*?)</\1>", re.S)
PROP = re.compile(r"\$\{__P\(\s*([\w.\-]+)\s*(?:,\s*([^)]*?)\s*)?\)\}|\$\{__property\(\s*([\w.\-]+)\s*(?:,[^,)]*(?:,\s*([^)]*?)\s*)?)?\)\}")
VAR = re.compile(r"^\$\{([\w.\-]+)\}$")
# element of each kind of group that holds users, ramp-up and duration
FIELDS = {"ThreadGroup": ("ThreadGroup.num_threads", "ThreadGroup.ramp_time", "ThreadGroup.duration"),
          "SteppingThreadGroup": ("ThreadGroup.num_threads", "rampUp", "flighttime"),
          "ConcurrencyThreadGroup": ("TargetLevel", "RampUp", "Hold")}
# the climb of a Stepping Thread Group: {name: element}
STEPS = {"delay": "Threads initial delay", "first": "Start users count burst", "count": "Start users count",
         "every": "Start users period", "out": "Stop users count", "out_every": "Stop users period"}
LIMITS = {"users": (1, 100000), "ramp": (0, 86400), "duration": (1, 604800)}
_cache = {}


def _field(body, name):
    m = re.search(r'<(\w+Prop) name="' + re.escape(name) + r'">([^<]*)</\1>', body)
    return m.group(2).strip() if m else None


def _variables(text):
    """User Defined Variables and similar: {name: value}."""
    return dict(re.findall(r'<stringProp name="Argument\.name">([^<]+)</stringProp>\s*'
                           r'<stringProp name="Argument\.value">([^<]*)</stringProp>', text))


def _source(value, variables):
    """Where a number comes from: {"prop", "value"} | {"value"} (fixed) | {} (something else)."""
    v = VAR.match(value or "")
    if v and v.group(1) in variables:
        value = variables[v.group(1)]
    m = PROP.search(value or "")
    if m:
        return {"prop": m.group(1) or m.group(3), "value": (m.group(2) or m.group(4) or "").strip()}
    return {"value": value} if (value or "").strip().isdigit() else {}


def read(path: Path):
    """{state: ok | fixable | no, users / ramp / duration: {prop, value}, reason, partial}. Cached by date of the file."""
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    text = path.read_text(encoding="utf-8", errors="replace")
    variables, groups = _variables(text), []
    for kind, attrs, body in GROUP.findall(text):
        if 'enabled="false"' in attrs:
            continue
        kind = kind.rsplit(".", 1)[-1]
        g = {"kind": kind}
        if kind in FIELDS:
            for what, name in zip(NAMES, FIELDS[kind]):
                g[what] = _source(_field(body, name), variables)
            if kind == "ThreadGroup" and not re.search(r'name="ThreadGroup\.scheduler">true<', body):
                g["duration"] = {}          # runs a number of loops: a duration would be ignored
            if kind == "ThreadGroup":
                g["delay"] = _source(_field(body, "ThreadGroup.delay") or "0", variables)
        if kind == "SteppingThreadGroup":
            g["steps"] = {k: int(v) if (v := _source(_field(body, n), variables).get("value", "")).isdigit() else None
                          for k, n in STEPS.items()}
        g["rest"] = _rest(body, kind)
        groups.append(g)
    out = dict(_judge(groups), groups=groups, serial=bool(re.search(r'name="TestPlan\.serialize_threadgroups">true<', text)))
    _cache[str(path)] = (key, out)
    return out


def _rest(body, kind):
    """Fingerprint of everything else in a group (loops, tables of steps, fixed expressions): the numbers the app reads
    and the comment are left out."""
    for name in (*FIELDS.get(kind, ()), "TestPlan.comments"):
        body = re.sub(r'<(\w+Prop) name="' + re.escape(name) + r'">(?:\s*\d+\s*|[^<]*__P[^<]*|' + (r"[^<]*" if "comments" in name else r"(?!)")
                      + r')</\1>', "", body)
    return hashlib.sha1(re.sub(r"\s+", "", body).encode()).hexdigest()[:12]


def planned(project, script, props, extra_args=""):
    """The load a run really asks for: {groups: [[kind, users, ramp, duration, rest]], users, seconds, other: fingerprint
    of the properties that are not load (their values may be private), script: fingerprint of the file}. A number is None
    when the script does not let the app know it; `users` and `seconds` are then None too. Users are those of one
    generator."""
    given = dict(re.findall(r"-[JG]([\w.\-]+)=(\S+)", f"{extra_args or ''} {' '.join(props or [])}"))
    path = projects.project_dir(project) / script
    rows, seconds, used, plan = [], [], set(), read(path)
    for g in plan["groups"]:
        n = {}
        for what in (*NAMES, "delay"):
            src = g.get(what) or {}
            if what in NAMES:       # the delay is not in the rows: its property counts among the others
                used.add(src.get("prop"))
            v = str(given.get(src["prop"], src["value"]) if "prop" in src else src.get("value", "")).strip()
            n[what] = int(v) if v.isdigit() else None
        rows.append([g["kind"], n["users"], n["ramp"], n["duration"], g["rest"]])
        seconds.append(_seconds(g, n))
    known = [r[1] for r in rows]
    other = sorted((k, v) for k, v in given.items() if k not in used)
    return {"groups": rows, "other": hashlib.sha1(repr(other).encode()).hexdigest()[:12] if other else "",
            "script": hashlib.sha1(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:12], "users": sum(known) if known and None not in known else None,
            "seconds": (sum if plan["serial"] else max)(seconds) if seconds and None not in seconds else None}


def _seconds(g, n):
    if n["duration"] is None:
        return None
    if g["kind"] == "ThreadGroup":
        return None if n["delay"] is None else n["delay"] + n["duration"]     # the ramp-up is inside the duration
    if n["ramp"] is None:
        return None
    if g["kind"] == "ConcurrencyThreadGroup":    # its unit (seconds or minutes) is another field
        return None
    s = g.get("steps") or {}
    if n["users"] is None or None in s.values() or not s.get("count") or not s.get("out"):
        return None
    steps = -(-max(0, n["users"] - (s["first"] or s["count"])) // s["count"])
    return s["delay"] + steps * (s["every"] + n["ramp"]) + n["ramp"] + n["duration"] + n["users"] // s["out"] * s["out_every"]


def _judge(groups):
    able = [g for g in groups if "prop" in g.get("users", {})]
    if able:
        # one field changes one property: only the groups that read the same one as the first
        same = [g for g in able if g["users"]["prop"] == able[0]["users"]["prop"]]
        out = {"state": "ok"}
        for what in NAMES:
            src = next((g[what] for g in same if "prop" in g.get(what, {})), None)
            if src:
                out[what] = src
        out["partial"] = any(g.get(w, {}).get("prop") != out[w]["prop"] for g in groups for w in NAMES if w in out)
        steps = next((g["steps"] for g in same if "steps" in g), None)
        if steps:
            out["steps"] = steps
        return out
    if not groups:
        return {"state": "no", "reason": "it has no active thread group"}
    if len(groups) > 1:
        return {"state": "no", "reason": f"it has {len(groups)} thread groups with their own users: decide in JMeter how to share them"}
    g = groups[0]
    if g["kind"] not in FIELDS:
        return {"state": "no", "reason": f"its load is a table of steps inside the script ({g['kind']}): change it in JMeter"}
    if "value" in g["users"]:
        return {"state": "fixable", "reason": f"its {int(g['users']['value']):,} users are written inside the script",
                "now": {k: g[k]["value"] for k in NAMES if "value" in g.get(k, {})}}
    return {"state": "no", "reason": "its users come from an expression the app does not understand"}


def of_tag(project, tag):
    """read() of the script of a tag, with the values the tag itself sets in EXTRA_ARGS."""
    t = projects.get_tag(project, tag)
    if not t or not t["exists"]:
        raise projects.ProjectError(f"Unknown tag '{tag}' or missing script")
    out = dict(read(projects.project_dir(project) / t["script"]), script=t["script"])
    out.pop("groups")
    out.pop("serial")
    own = dict(re.findall(r"-[JG]([\w.\-]+)=(\S+)", t.get("extra_args") or ""))
    for what in NAMES:
        if what in out and out[what]["prop"] in own:
            out[what] = dict(out[what], value=own[out[what]["prop"]])
    return out


def props_for(project, tag, users="", ramp="", duration=""):
    """The -J arguments that ask a tag for this load. Raises ProjectError when its script cannot do it."""
    asked = {k: str(v).strip() for k, v in (("users", users), ("ramp", ramp), ("duration", duration)) if str(v or "").strip()}
    if not asked:
        return []
    cap, out = of_tag(project, tag), []
    words = {"users": "users", "ramp": "ramp-up", "duration": "duration"}
    if cap["state"] != "ok":
        raise projects.ProjectError(f"The load of '{tag}' cannot be changed from here: {cap['reason']}. The test was not started")
    for what, v in asked.items():
        low, high = LIMITS[what]
        if not v.isdigit() or not low <= int(v) <= high:
            raise projects.ProjectError(f"Load: the {words[what]} must be a number from {low:,} to {high:,}")
        if what not in cap:
            raise projects.ProjectError(f"The script of '{tag}' does not let the {words[what]} be changed. The test was not started")
        out.append(f"-J{cap[what]['prop']}={v}")
    return out


def ignored(project, script, props):
    """Properties given to a run that its script never reads (they would do nothing), e.g. -Jthreads=50 with fixed users.
    Names with a dot are settings of JMeter itself."""
    names = [m.group(1) for m in (re.match(r"^-[JG]([\w.\-]+)=", p) for p in props) if m]
    names = [n for n in names if "." not in n and n != "data_dir"]
    if not names:
        return []
    try:
        text = (projects.project_dir(project) / script).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [n for n in names if not re.search(r"__(?:P|property)\(\s*" + re.escape(n) + r"\s*[,)]|[\"'(]" + re.escape(n) + r"[\"')]",
                                              text)]


@edits_repo
def prepare(project, script):
    """Make users, ramp-up and duration of a script with one thread group readable from the run, keeping its numbers as
    defaults. Returns {what: value}. The previous file stays in instance/backups."""
    base = projects.project_dir(project)
    path = projects._inside(base, base / script)
    if path.suffix != ".jmx" or not path.is_file():
        raise projects.ProjectError("Script file not found")
    cap = read(path)
    if cap["state"] != "fixable":
        raise projects.ProjectError("This script cannot be prepared: " + cap.get("reason", "it already takes its load from the run"))
    raw = path.read_bytes().decode("utf-8")          # bytes: the line ends stay as they are
    m = next(x for x in GROUP.finditer(raw) if 'enabled="false"' not in x.group(2))
    body, done = m.group(3), {}
    for what, name in zip(NAMES, FIELDS[m.group(1).rsplit(".", 1)[-1]]):
        if what not in cap["now"]:
            continue
        # JMeter only accepts a function in a stringProp: in an intProp the script would not open
        body, n = re.subn(r'<(\w+Prop) name="' + re.escape(name) + r'">\s*(\d+)\s*</\1>',
                          lambda x: f'<stringProp name="{name}">${{__P({NAMES[what]},{x.group(2)})}}</stringProp>', body, count=1)
        if n:
            done[what] = cap["now"][what]
    new = raw[:m.start(3)] + body + raw[m.end(3):]
    try:
        ET.fromstring(new.encode("utf-8"))
    except ET.ParseError as exc:
        raise projects.ProjectError(f"The script was not changed: the result would not be valid ({exc})")
    if "users" not in done:
        raise projects.ProjectError("The script was not changed: its users are in a variable; change them in JMeter")
    projects._backup(path)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(new.encode("utf-8"))
    tmp.replace(path)
    return done
