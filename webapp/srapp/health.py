"""Health of the load generators (Master and Slaves) while a test runs.

A generator short of CPU, memory, ports or Java heap measures its own delays as if they were the system's. Every EVERY
seconds each server of the test answers one small shell script through SSM (only /proc, and jstat when the JDK has it):
nothing is installed on them. The readings of a run stay in instance/health/<run>.json.

The limits are rules of thumb, not measurements: a warning says "check this before trusting the times".
"""
import json
import re
import threading
import time

from . import aws
from .config import Config

EVERY = 30
KEEP_DAYS = 90        # files of older runs are deleted (the record of the run keeps its summary)
KEEP = 2000           # readings per server kept for a run (about 16 h)
# reading: (limit, over when, text)
LIMITS = {"cpu": (80, "high", "CPU at {} %"),
          "steal": (10, "high", "the hypervisor withholds {} % of the CPU (burst credits used up?)"),
          "mem": (10, "low", "only {} % of the memory available"),
          "ports": (80, "high", "{} % of the outgoing ports in use"),
          "heap": (90, "high", "Java heap of JMeter at {} %"),
          "disk": (5, "low", "only {} % of the disk free")}
_lock = threading.Lock()
_cache = {}

PROBE = r"""
export LC_ALL=C
c() { awk '/^cpu /{i=$5+$6; t=0; for(k=2;k<=9;k++) t+=$k; print t, i, $9; exit}' /proc/stat; }
n() { sed 's/:/ /' /proc/net/dev | awk 'NR>2 && $1!="lo"{r+=$2; t+=$10} END{printf "%.0f %.0f", r, t}'; }
A=$(c); X=$(n); sleep 2; B=$(c); Y=$(n)
CPU=$(echo "$A $B" | awk '{d=$4-$1; if(d<1)d=1; printf "cpu=%.0f steal=%.0f", 100*(1-($5-$2)/d), 100*($6-$3)/d}')
NET=$(echo "$X $Y" | awk '{printf "rx=%.1f tx=%.1f", ($3-$1)*8/2e6, ($4-$2)*8/2e6}')
MEM=$(awk '/^MemTotal/{t=$2} /^MemAvailable/{a=$2} END{if(t)printf "mem=%.0f", 100*a/t}' /proc/meminfo)
PORTS=$(cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | wc -l | awk -v r="$(cat /proc/sys/net/ipv4/ip_local_port_range)" '{split(r,a," "); d=a[2]-a[1]; if(d>0)printf "ports=%.0f", 100*$1/d}')
DISK=$(df -Pk . | awk 'END{if($2)printf "disk=%.0f", 100*$4/$2}')
HEAP=""
if command -v jstat >/dev/null 2>&1; then   # old generation in use against its maximum, the fullest JMeter
  o() { jstat "$1" "$2" 2>/dev/null | awk -v n="$3" 'NR==1{for(i=1;i<=NF;i++) if($i==n) c=i} NR==2 && c{print $c}'; }
  H=$(for p in $(pgrep -f ApacheJMeter); do echo "$(o -gc "$p" OU) $(o -gccapacity "$p" OGCMX)"; done | awk '$2>0{v=100*$1/$2; if(v>m)m=v} END{if(m)printf "%.0f", m}')
  [ -n "$H" ] && HEAP="heap=$H"
fi
echo "@@H@@ $CPU $NET $MEM $PORTS $DISK $HEAP"
"""


def parse(out):
    """{cpu, steal, rx, tx, mem, ports, disk, heap} of one answer (only what the server could tell), or None."""
    m = re.search(r"@@H@@ (.*)", out or "")
    if not m:
        return None
    return {k: float(v) for k, v in re.findall(r"\b(cpu|steal|rx|tx|mem|ports|disk|heap)=(-?\d+(?:\.\d+)?)", m.group(1))}


def problems(r):
    """What is over its limit in a reading: {name: text}."""
    out = {}
    for k, (limit, side, text) in LIMITS.items():
        if k in r and (r[k] >= limit if side == "high" else r[k] < limit):
            out[k] = text.format(f"{r[k]:.0f}")
    return out


def sample(ids, max_age=0):
    """One reading of each server: {instance id: {at, role, cpu…, problems} | {at, role, error}}. max_age: seconds an
    earlier reading is good for (several people may look at the same servers)."""
    with _lock:
        old = {i: _cache[i] for i in ids if i in _cache and time.time() - _cache[i]["at"] < max_age}
    todo = [i for i in ids if i not in old]
    c = aws.cfg()
    roles = {c.get("master"): "Master", **{s: f"Slave {n}" for n, s in enumerate(c.get("slaves") or [], 1)}}
    for i, res in (aws.run_many(todo, PROBE, timeout=40) if todo else {}).items():
        r = {"at": time.time(), "role": roles.get(i, i)}
        got = None if isinstance(res, Exception) else parse(res[1])
        if got:
            r.update(got, problems=problems(got))
        else:
            r["error"] = str(res if isinstance(res, Exception) else (res[2] or "no answer"))[:200]
        with _lock:
            _cache[i] = r
        old[i] = r
    return {i: old[i] for i in ids if i in old}


# --------------------------------------------------------------------------- one run
def _path(run_id):
    if not re.match(r"^[0-9a-f]{12}$", run_id or ""):
        raise ValueError("bad run id")
    d = Config.INSTANCE_DIR / "health"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{run_id}.json"


def readings(run_id):
    """{role: [reading, …]} of a run, oldest first."""
    try:
        return json.loads(_path(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _keep(run_id, got):
    data = readings(run_id)
    for r in got.values():
        if "error" not in r:
            data.setdefault(r["role"], []).append({k: v for k, v in r.items() if k != "role"})
            del data[r["role"]][:-KEEP]
    tmp = _path(run_id).with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(_path(run_id))
    return data


def lasting(rows):
    """Problems of the last two readings in a row: one isolated peak says nothing."""
    if len(rows) < 2:
        return {}
    return {k: v for k, v in rows[-1]["problems"].items() if k in rows[-2]["problems"]}


def summary(run_id):
    """For the record of the run: {role: {max CPU…, problems: {name: share of the readings, %}}} or None."""
    out = {}
    for role, rows in readings(run_id).items():
        seen, n = {}, len(rows)
        for a, b in zip(rows, rows[1:]):
            for k in b["problems"]:
                if k in a["problems"]:
                    seen[k] = seen.get(k, 1) + 1
        out[role] = {"cpu": max((r.get("cpu", 0) for r in rows), default=0), "n": n,
                     "problems": {k: round(v * 100 / n) for k, v in seen.items()}}
    return out or None


def check_before(ids, log):
    """Just before the launch: say how the generators are. Never stops the run."""
    try:
        for r in sample(ids).values():
            if "error" in r:
                log(f"generators: {r['role']} did not answer ({r['error'][:100]})")
            else:
                log(f"generators: {r['role']} ready · CPU {r.get('cpu', 0):.0f} % · memory available {r.get('mem', 0):.0f} %")
                for text in r["problems"].values():
                    log(f"WARNING generators: {r['role']}: {text}. The times of this test may not be reliable")
    except Exception as exc:  # noqa: BLE001 - informative only
        log(f"generators: could not be checked ({str(exc)[:120]})")


def _clean():
    for f in (Config.INSTANCE_DIR / "health").glob("*.json"):
        try:
            if time.time() - f.stat().st_mtime > KEEP_DAYS * 86400:
                f.unlink()
        except OSError:
            pass        # another thread deleted it, or Windows has it open: next time


def follow(run_id, ids, log):
    """Read the generators while the run lasts (a thread per run)."""
    from . import runner
    warned = set()
    _clean()
    while True:
        meta = runner.get(run_id)
        if not meta or meta["status"] not in ("running", "stopping"):
            return
        try:
            data = _keep(run_id, sample(ids, max_age=EVERY / 2))
            for role, rows in data.items():
                for k, text in lasting(rows).items():
                    if (role, k) not in warned:
                        warned.add((role, k))
                        log(f"WARNING generators: {role}: {text}. The times may be the generator's, not the system's")
        except Exception as exc:  # noqa: BLE001 - no AWS session, Master busy: next round
            print(f"[health] {run_id}: {exc}", flush=True)
        time.sleep(EVERY)
