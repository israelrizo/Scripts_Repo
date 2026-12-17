"""Remote execution on the JMeter Master through AWS SSM (the app itself runs on the engineer's computer).

Pipeline of a test run:
  1. servers   make sure Master (+ Slaves) are running and reachable by SSM (optionally start them)
  2. sync      push: copy this computer's project folder (+ webapp/bin) to every server over SSH through SSM
              git:  git fetch + fast-forward to origin/<branch> on every server
  3. slaves    check jmeter-server on each Slave from the Master (start it when needed)
  4. launch    take a Master slot (.jmcc/active.d/<project>: 1 test per project, max_runs per Master, Slaves for one
              distributed test) and start run_by_tag.sh detached (survives SSM / laptop sleep)
  5. monitor   poll the remote console log through SSM and mirror it into the local run log
  6. collect   download the result folder (tar.gz through an SSM tunnel) into this computer's clone
  7. finish    notifications, optional stop of the servers
Server maintenance jobs (start / stop / sync / health / SSO login) run as "ops" with the same console page.
"""
import base64
import gzip
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from . import aws, gitops, health, measure, projects, push_sync, runner, settings
from .config import Config

q = shlex.quote
CHUNK = 16000          # SSM returns at most 24,000 characters of stdout per command
POLL_SECONDS = 3


class Abort(RuntimeError):
    pass


RESERVED_POLL = 30      # seconds between two looks at the reservations while a scheduled test waits


def _log(run_id, msg):
    with (runner._runs_dir() / f"{run_id}.log").open("a", encoding="utf-8", errors="replace") as fh:
        fh.write(f"### [{time.strftime('%H:%M:%S')}] {msg}\n")


def _append(run_id, text):
    with (runner._runs_dir() / f"{run_id}.log").open("a", encoding="utf-8", errors="replace") as fh:
        fh.write(text)


def _jdir():
    return f"{aws.remote_root()}/.jmcc"


def _cancelled(run_id):
    return (runner.get(run_id) or {}).get("status") == "stopping"


# --------------------------------------------------------------------------- pipeline
def pipeline(run_id):
    L = lambda m: _log(run_id, m)  # noqa: E731
    meta = runner.get(run_id)
    try:
        email = aws.sso_email()
        if email:   # who launched it, as the team sees it (AWS SSO e-mail)
            meta = runner.update(run_id, email=email)
        c = aws.cfg()
        master = c["master"]
        ids = aws.node_ids(meta["distributed"], meta.get("slave_ids"))
        if meta["distributed"] and len(ids) < 2:
            raise Abort("None of the chosen Slaves is configured any more (Settings → AWS)")
        _ensure_servers(run_id, meta, ids, L)
        if _cancelled(run_id):
            raise Abort("cancelled before launch")
        left = aws.auto_off_minutes()
        if left is not None and left < 90:
            L(f"WARNING: the servers shut down automatically at {c['auto_off']} (in {left:.0f} min)")

        _check_reservations(meta, L)
        _precheck(meta)
        newer = gitops.project_behind(meta["project"])
        if newer:
            L(f"WARNING: the team has {newer} newer commit(s) of {meta['project']} that are not on this computer: this "
              "test uses your version (Git → Pull brings theirs)")
        if (meta.get("sync_method") or "git") == "push":
            L(f"sync: copying {meta['project']} from this computer to {len(ids)} server(s) (SSH through SSM)"
              + (f" · includes {meta['local_changes']} uncommitted change(s)" if meta.get("local_changes") else ""))
            try:
                push_sync.push(ids, L, only=[meta["project"], "webapp/bin"])
            except push_sync.SyncError as exc:
                raise Abort(str(exc))
            ids_to_check = []
        else:
            L(f"sync: {len(ids)} server(s) → origin/{meta['branch']} @ {meta['sha'][:8]}")
            results = aws.run_many(ids, gitops.server_sync_script(aws.remote_root(), meta["branch"]), timeout=180)
            ids_to_check = ids
        for iid in ids_to_check:
            r = results[iid]
            if isinstance(r, Exception):
                raise Abort(f"sync failed on {iid}: {r}")
            rc, out, err = r
            m = re.search(r"@@SHA@@ ([0-9a-f]{40})", out)
            if rc != 0 or not m:
                raise Abort(f"sync failed on {iid} (exit {rc}): {(out + err).strip()[-300:]} — "
                            f"{gitops.sync_hint(rc, out + err)}")
            if m.group(1) != meta["sha"]:
                raise Abort(f"{iid} is at {m.group(1)[:8]} but this computer is at {meta['sha'][:8]}")
        L("sync: all servers have this computer's files" if ids_to_check == [] else "sync: all servers at the same commit")

        _ensure_influx(meta, master, L)
        ips = []
        if meta["distributed"]:
            ips = _check_slaves(run_id, master, ids[1:], L)
        if _cancelled(run_id):
            raise Abort("cancelled before launch")

        health.check_before(ids, L)
        _bring_baseline(meta, L)
        pid = _launch(run_id, meta, master, ips, L)
        meta = runner.update(run_id, status="running", started=time.time(), remote_pid=pid, remote_offset=0,
                             remote_hosts=ips, stage="running")
        L(f"live monitor for the team: {settings.watch_url(run_id)}")
        if meta["status"] == "stopping":   # a stop arrived while launching
            stop(meta)
        runner._fire("start", meta)
    except (Abort, aws.AwsError, gitops.GitError, projects.ProjectError) as exc:
        L(f"ABORTED: {exc}")
        cur = runner.get(run_id) or {}
        runner.update(run_id, status="stopped" if cur.get("status") == "stopping" else "failed",
                      ended=time.time(), error=str(exc)[:300])
        return
    except Exception as exc:  # noqa: BLE001
        L(f"ABORTED (unexpected): {type(exc).__name__}: {exc}")
        runner.update(run_id, status="failed", ended=time.time(), error=str(exc)[:300])
        return
    monitor(run_id)


def _ensure_servers(run_id, meta, ids, L):
    inst = {i["id"]: i for i in aws.instances(use_cache=False)}
    missing = [i for i in ids if i not in inst or inst[i]["state"] == "not-found"]
    if missing:
        raise Abort(f"Instance(s) not found: {', '.join(missing)} (Settings → AWS)")
    down = [i for i in ids if inst[i]["state"] != "running" or not inst[i]["ssm"]]
    if not down:
        L("servers: " + ", ".join(f"{inst[i]['role']} running" for i in ids))
        return
    if not meta.get("auto_start"):
        raise Abort("Servers are not running: " + ", ".join(f"{inst[i]['role']} ({inst[i]['state']})" for i in down)
                    + ". Start them on the Servers page or tick 'Start servers if they are stopped'.")
    stopped = [i for i in down if inst[i]["state"] == "stopped"]
    if stopped:
        L(f"servers: starting {len(stopped)} instance(s)")
        aws.start(stopped)
        runner.update(run_id, started_servers=True)
    aws.wait_ready(ids, L)


def _ensure_influx(meta, master, L):
    """Create the InfluxDB databases the script writes to when they do not exist yet (new projects): InfluxDB 1.x
    drops every point sent to a missing database and the live charts stay empty. Never fails the run."""
    from . import influx
    try:
        ip = next((i["private_ip"] for i in aws.instances() if i["id"] == master), "")
        jmx = projects.project_dir(meta["project"]) / meta["script"]
        props = influx.meta_props(meta)
        props.update(influx.parse_props(meta.get("props") or []))
        influx.ensure_for_script(jmx, L, ip, props)
    except Exception as exc:  # noqa: BLE001 - metrics are optional, the test still runs
        L(f"WARNING influx: could not check the databases ({exc}); create them in project → Live monitor if the "
          "charts stay empty")


def _check_slaves(run_id, master, slave_ids, L):
    c = aws.cfg()
    inst = {i["id"]: i for i in aws.instances(use_cache=False)}
    ips = [inst[s]["private_ip"] for s in slave_ids]
    if not all(ips):
        raise Abort("Could not read the private IP of every Slave")
    port = int(c.get("rmi_port") or 1099)
    probe = "\n".join(f'(timeout 4 bash -c "</dev/tcp/{ip}/{port}") 2>/dev/null && echo "@@UP@@ {ip}" || echo "@@DOWN@@ {ip}"'
                      for ip in ips)
    rc, out, _ = aws.run(master, probe, timeout=60)
    down = re.findall(r"@@DOWN@@ (\S+)", out)
    if down and c.get("slave_start_cmd"):
        L(f"slaves: jmeter-server not answering on {', '.join(down)}; starting it")
        for sid in slave_ids:
            if inst[sid]["private_ip"] in down:
                aws.run(sid, c["slave_start_cmd"], timeout=90, as_user=False)
        time.sleep(8)
        rc, out, _ = aws.run(master, probe, timeout=60)
        down = re.findall(r"@@DOWN@@ (\S+)", out)
    if down:
        raise Abort(f"jmeter-server is not reachable from the Master on {', '.join(down)}:{port}")
    L(f"slaves: jmeter-server up on {', '.join(ips)}")
    return ips


def _slot_scan():
    """Shell snippet: walk the Master slots, drop stale ones, count live ones (sets N, prints @@ACTIVE@@ lines)."""
    return r"""
N=0
for f in "$J"/active.d/* "$J/active"; do
  [ -f "$f" ] || continue
  APID= AUSER= ATAG= ARUN= APROJ= ADIST=
  read -r APID AUSER ATAG ARUN APROJ ADIST < "$f" || true
  if [ -n "$APID" ] && kill -0 "$APID" 2>/dev/null; then
    N=$((N+1)); echo "@@ACTIVE@@ $AUSER $ATAG $ARUN ${APROJ:--} ${ADIST:-0}"
  else
    rm -f "$f"
  fi
done
"""


def _unix_scripts(meta, root):
    """Shell lines that take the Windows line ends out of the scripts this run uses, however they got there (rsync copies
    them as they are, an older version of the app, somebody by hand). Not with the git method: the servers have their
    own clone and changing it would stop its next update."""
    if (meta.get("sync_method") or "git") != "push":
        return ""
    return (f"for f in *.sh {q(root + '/webapp/bin/jmeter')}; do\n"
            "  [ -f \"$f\" ] && grep -q $'\\r' \"$f\" && sed -i.crlf $'s/\\r$//' \"$f\" && rm -f \"$f.crlf\"\ndone\n")


def _launch(run_id, meta, master, ips, L):
    j = _jdir()
    root = aws.remote_root()
    proj = meta["project"]
    max_runs = int(aws.cfg().get("max_runs") or 3)
    dist = 1 if ips else 0
    script = f"""
J={q(j)}; RUN={q(run_id)}; P={q(proj)}; MAX={max_runs}; DIST={dist}
mkdir -p "$J/runs" "$J/active.d"
exec 9>"$J/slots.lock"
if command -v flock >/dev/null 2>&1; then flock -w 30 9 || {{ echo "@@LOCKWAIT@@"; exit 74; }}; fi
{_slot_scan()}
if [ -f "$J/active.d/$P" ]; then read -r a u t r rest < "$J/active.d/$P"; echo "@@BUSYPROJ@@ $u $t $r"; exit 75; fi
if [ "$DIST" = 1 ] && grep -qs ' 1$' "$J"/active.d/* ; then
  b=$(grep -ls ' 1$' "$J"/active.d/* | head -1); read -r a u t r rest < "$b"; echo "@@BUSYSLAVES@@ $u $t $r"; exit 75
fi
if [ "$N" -ge "$MAX" ]; then echo "@@BUSYMAX@@ $N"; exit 75; fi
REAL=$(command -v jmeter) || {{ echo "@@NOJMETER@@"; exit 76; }}
cd {q(root + '/' + proj)} || exit 77
{_unix_scripts(meta, root)}export PATH={q(root + '/webapp/bin')}:"$PATH"
export SR_REAL_JMETER="$REAL" SR_EXTRA_PROPS={q(' '.join(meta['props']))} SR_REMOTE_HOSTS={q(','.join(ips))}
S=""; command -v setsid >/dev/null 2>&1 && S=setsid
$S nohup bash -c 'bash run_by_tag.sh "$0"; echo $? > "$1"' {q(meta['tag'])} "$J/runs/$RUN.rc" > "$J/runs/$RUN.log" 2>&1 < /dev/null 9>&- &
PID=$!
echo "$PID {q(meta.get('email') or meta['user'])} {q(meta['tag'])} $RUN $P $DIST" > "$J/active.d/$P"
echo "@@STARTED@@ $PID $REAL"
{_guard_start(run_id, meta, root + '/' + proj)}"""
    rc, out, err = aws.run(master, script, timeout=90)
    busy = re.search(r"@@BUSYPROJ@@ (\S+) (\S+) (\S+)", out)
    if busy:
        raise Abort(f"{meta['project']} is already running on the Master: {busy.group(1)} started {busy.group(2)} "
                    f"(run {busy.group(3)}). Only one execution per project at a time.")
    busy = re.search(r"@@BUSYSLAVES@@ (\S+) (\S+) (\S+)", out)
    if busy:
        raise Abort(f"The Slaves are in use by {busy.group(1)} ({busy.group(2)}, run {busy.group(3)}): only one "
                    "distributed test at a time. Run without the Slaves or wait.")
    m = re.search(r"@@BUSYMAX@@ (\d+)", out)
    if m:
        raise Abort(f"The Master already runs {m.group(1)} tests (maximum {max_runs} at the same time). Wait for one "
                    "to finish.")
    if "@@LOCKWAIT@@" in out:
        raise Abort("Another engineer is launching a test right now; try again in a few seconds")
    if "@@NOJMETER@@" in out:
        raise Abort(f"'jmeter' is not on the PATH of user {aws.cfg().get('remote_user') or 'root'} on the Master")
    m = re.search(r"@@STARTED@@ (\d+) (\S+)", out)
    if rc != 0 or not m:
        raise Abort(f"launch failed (exit {rc}): {(out + err).strip()[-300:]}")
    L(f"launched on the Master: pid {m.group(1)} · {m.group(2)}"
      + (f" · -R {','.join(ips)}" if ips else " · Master only"))
    if meta.get("guard"):
        if "@@GUARD@@" in out:
            L("automatic stop: on · " + guard_text(meta["guard"]))
        else:
            L("WARNING automatic stop: it could not be started on the Master (python3 is needed); this test will not stop by itself")
            runner.update(run_id, guard_state={"state": "error", "problem": "python3 was not found on the Master"})
    _append(run_id, "#" * 60 + "\n")
    return int(m.group(1))


def guard_text(rule):
    """The rule in words: 'p95 > 900 ms or errors > 5 % during 60 s (after 60 s of warm-up)'."""
    limits = [f"p95 > {rule['p95']:g} ms"] if rule.get("p95") else []
    limits += [f"errors > {rule['err']:g} %"] if rule.get("err") is not None else []
    return f"{' or '.join(limits)} during {rule['sustain']} s (after {rule['grace']} s of warm-up)"


def _guard_start(run_id, meta, pdir):
    """Shell lines that leave guard.py watching the test on the Master ("" when the run has no automatic stop)."""
    if not meta.get("guard"):
        return ""
    code = base64.b64encode(gzip.compress((Path(__file__).parent / "guard.py").read_bytes())).decode()
    args = json.dumps(dict(meta["guard"], dir=pdir, state=f"{_jdir()}/runs/{run_id}.guard",
                           log=f"{_jdir()}/runs/{run_id}.log",
                           stop=_shutdown_script("@PID@")))   # the pid is known only there: guard.py puts it in
    return f"""G="$J/runs/$RUN.guard.py"
if command -v python3 >/dev/null 2>&1 && printf %s {code} | base64 -d | gunzip > "$G"; then
  $S nohup python3 "$G" {q(args)} "$PID" > /dev/null 2> "$J/runs/$RUN.guard.err" < /dev/null 9>&- &
  echo "@@GUARD@@"
fi
"""


# --------------------------------------------------------------------------- monitor
def monitor(run_id):
    """Mirror the remote console into the local log until the run ends (safe to call again after a restart).
    Never dies silently: an unexpected error is logged and retried, otherwise the run would stay 'running'
    (or 'stopping') forever on this computer and in the team history."""
    errors, last_err = 0, ""
    meta = runner.get(run_id) or {}
    threading.Thread(target=health.follow, daemon=True, name=f"health-{run_id}", args=(
        run_id, aws.node_ids(meta.get("distributed"), meta.get("slave_ids")), lambda m: _log(run_id, m))).start()
    while True:
        try:
            _monitor(run_id)
            return
        except Exception as exc:  # noqa: BLE001
            errors += 1
            msg = f"{type(exc).__name__}: {exc}"[:300]
            if msg != last_err:
                try:
                    _log(run_id, f"monitor error (retrying): {msg}")
                except Exception:  # noqa: BLE001
                    pass
                last_err = msg
            if errors >= 30:
                try:
                    _log(run_id, "INTERRUPTED: monitoring keeps failing; the test may still be running on the Master")
                    meta = runner.update(run_id, status="interrupted", ended=time.time(), error=msg[:200])
                    runner._fire("end", meta)
                except Exception:  # noqa: BLE001
                    pass
                return
            time.sleep(10)


def _monitor(run_id):
    L = lambda m: _log(run_id, m)  # noqa: E731
    master = aws.cfg()["master"]
    j = _jdir()
    fails, warned_auth, gone = 0, False, 0
    while True:
        meta = runner.get(run_id)
        if not meta or meta["status"] not in ("running", "stopping"):
            return
        off = int(meta.get("remote_offset") or 0)
        pid = int(meta.get("remote_pid") or 0)
        script = (f'L={q(j)}/runs/{q(run_id)}.log; S=$(stat -c %s "$L" 2>/dev/null || stat -f %z "$L" 2>/dev/null || echo 0)\n'
                  f'tail -c +{off + 1} "$L" 2>/dev/null | head -c {CHUNK}\n'
                  f'A=up; [ {pid} -gt 0 ] && ! kill -0 {pid} 2>/dev/null && A=down\n'
                  f'G=$(base64 < {q(j)}/runs/{q(run_id)}.guard 2>/dev/null | tr -d "\\n")\n'
                  f'printf "\\n@@META@@ %s %s %s %s\\n" "$S" "$(cat {q(j)}/runs/{q(run_id)}.rc 2>/dev/null || echo -)" "$A" "${{G:--}}"\n')
        try:
            rc, out, err = aws.run(master, script, timeout=60)
            fails = 0
            if warned_auth:
                L("AWS session is back, monitoring resumed")
                warned_auth = False
        except aws.AwsError as exc:
            if exc.auth:
                if not warned_auth:
                    L(f"AWS session problem: {exc}. Sign in again (Settings → AWS → SSO login); "
                      "the test keeps running on the Master and monitoring resumes automatically.")
                    warned_auth = True
                time.sleep(20)
                continue
            fails += 1
            state = None
            try:
                state = next((i["state"] for i in aws.instances(use_cache=False) if i["id"] == master), None)
            except aws.AwsError:
                pass
            if state and state != "running":
                hint = f" (daily auto-off {aws.cfg().get('auto_off')})" if aws.cfg().get("auto_off") else ""
                L(f"INTERRUPTED: the Master is {state}{hint}")
                meta = runner.update(run_id, status="interrupted", ended=time.time(), error=f"Master {state}")
                runner._fire("end", meta)
                return
            if fails >= 20:
                L(f"INTERRUPTED: lost contact with the Master ({exc})")
                meta = runner.update(run_id, status="interrupted", ended=time.time(), error=str(exc)[:200])
                runner._fire("end", meta)
                return
            time.sleep(6)
            continue
        m = re.search(r"\n@@META@@ (\d+) (\S+)(?: (up|down))?(?: (\S+))?\s*$", out)
        if not m:
            time.sleep(POLL_SECONDS)
            continue
        size, rcval = int(m.group(1)), m.group(2)
        chunk = out[:m.start()]
        consumed = min(CHUNK, max(0, size - off))
        if chunk and consumed:
            _append(run_id, chunk)
        new_off = off + consumed
        if new_off != off:
            runner.update(run_id, remote_offset=new_off)
        if meta.get("guard"):
            _guard_seen(run_id, meta, m.group(4), L)
        if rcval != "-" and new_off >= size:
            finish(run_id, int(rcval) if rcval.lstrip("-").isdigit() else 1)
            return
        # the process is gone but left no exit code (killed, Master rebooted, wrapper lost): end the run here too
        gone = gone + 1 if (m.group(3) == "down" and new_off >= size) else 0
        if gone >= 3:
            L("the test process is no longer running on the Master and left no exit code: closing the run")
            finish(run_id, 143 if meta["status"] == "stopping" else 1)
            return
        if new_off < size:
            continue  # more output waiting
        time.sleep(POLL_SECONDS)


def _guard_seen(run_id, meta, token, L):
    """Keep what the guard wrote on the Master and say in the console when it changes."""
    try:
        g = json.loads(base64.b64decode(token or "-", validate=True).decode())
    except ValueError:
        return
    old = meta.get("guard_state") or {}
    if g == old:
        return
    runner.update(run_id, guard_state=g)
    if g.get("state") != old.get("state"):
        if g.get("state") == "over":
            L(f"automatic stop: over the limit ({g.get('reason')}); it stops if this lasts {meta['guard']['sustain']} s")
        elif g.get("state") == "ok" and old.get("state") == "over":
            L("automatic stop: back under the limit")
        elif g.get("state") == "stopped":
            L(f"AUTOMATIC STOP: {g.get('reason')} during {g.get('over_s')} s. JMeter is finishing and writing the report")
    if g.get("problem") and g.get("problem") != old.get("problem"):
        L(f"WARNING automatic stop: {g['problem']}")


def finish(run_id, rc):
    L = lambda m: _log(run_id, m)  # noqa: E731
    meta = runner.get(run_id)
    master = aws.cfg()["master"]
    j = _jdir()
    _append(run_id, "\n" + "#" * 60 + "\n")
    try:
        aws.run(master, f'for f in {q(j)}/active.d/* {q(j)}/active; do [ -f "$f" ] || continue; '
                        f'read -r a b c r rest < "$f"; [ "$r" = {q(run_id)} ] && rm -f "$f"; done; true', 30)
    except aws.AwsError:
        pass
    status = "stopped" if meta["status"] == "stopping" else ("finished" if rc == 0 else "failed")
    text, _ = runner.read_log(run_id, 0, 20 * 1024 * 1024)
    result_dir = None
    for line in text.splitlines():
        m = runner.RESULT_RE.search(line)
        if m:
            result_dir = Path(m.group(1)).name
    updates = {"returncode": rc, "health": health.summary(run_id)}
    g = meta.get("guard_state") or {}
    if g.get("state") == "stopped":   # JMeter ended in order (exit 0), but not because the test was complete
        status = "stopped"
        updates["auto_stop"] = f"{g.get('reason')} during {g.get('over_s')} s"
    if result_dir and projects.is_result_name(result_dir) and aws.safe_name(result_dir):
        try:
            collect(meta["project"], result_dir, L, run_id)
            updates["result_dir"] = result_dir
        except (aws.AwsError, Abort, OSError, tarfile.TarError) as exc:
            L(f"WARNING: results not downloaded ({exc}). They stay on the Master; use Reports → Fetch from Master.")
            updates["result_remote_only"] = result_dir
    meta = runner.update(run_id, status=status, ended=time.time(), **updates)
    meta = _review(meta, L)
    L(f"run {status} (exit {rc})")
    runner._fire("end", meta)
    if meta.get("stop_after"):
        time.sleep(2)
        try:
            others = master_active()
            if others:
                L("servers left running: other tests are still running on the Master ("
                  + ", ".join(f"{a['user']} {a['tag']}" for a in others) + ")")
                return
            reserved = _reserved_soon()
            if reserved:
                L(f"servers left running: {reserved}")
                return
            ids = aws.node_ids(True)
            L(f"stopping {len(ids)} server(s) as requested")
            aws.stop(ids)
        except aws.AwsError as exc:
            L(f"WARNING: could not stop the servers: {exc}")


def safe_extract(tf, base, top):
    """Unpack a result archive under `base`, building every path from pathlib parts: tarfile joins member names with
    '/', which a Windows \\?\ long path rejects (WinError 123). Names are checked lexically too: everything must
    sit under `top`, with no absolute path, drive letter, '..', link or device."""
    for member in tf.getmembers():
        name = member.name.replace("\\", "/")
        parts = [x for x in name.split("/") if x not in ("", ".")]
        if name.startswith("/") or ":" in name or ".." in parts or not parts or parts[0] != top:
            raise Abort("unsafe path in archive")
        if member.issym() or member.islnk() or member.isdev():
            raise Abort("unsafe entry in archive")
        target = base.joinpath(*parts)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not member.isfile():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with tf.extractfile(member) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out, 1024 * 1024)
        try:
            os.utime(target, (member.mtime, member.mtime))
        except (OSError, OverflowError, ValueError):
            pass


def _review(meta, L):
    """What the report says about itself (measure.py) and against the earlier tests (regress.py). Never fails."""
    try:
        found = measure.of_run(meta)
        if found is not None:
            meta = runner.update(meta["id"], measure=found)
            for a in found:
                if a["level"] == "warn":
                    L(f"CHECK THE MEASUREMENT: {a['text']}")
    except Exception as exc:  # noqa: BLE001 - informative: the result is what it is
        L(f"the measurement could not be reviewed: {type(exc).__name__}: {exc}")
    return runner.compare_with_before(meta, L)


def arrived(project, result_dir, L):
    """A report was brought from the Master: if it is of a test of this computer that ended without it, the test gets
    its report and the reviews it missed. Never fails."""
    from . import team
    try:
        meta = next((m for m in runner.list_runs(project=project, limit=500)
                     if m.get("kind") == "test" and m.get("result_remote_only") == result_dir), None)
        if not meta:
            return
        _review(runner.update(meta["id"], result_dir=result_dir, result_remote_only=None), L)
        L(f"run {meta['id']}: it has its report now, and was compared with the earlier ones")
        team.republish(meta["id"])
    except Exception as exc:  # noqa: BLE001 - the report is already here
        L(f"the run of this report was not updated: {type(exc).__name__}: {exc}")


def _bring_baseline(meta, L):
    """In the background while the test starts, so its end has something to compare with and does not wait for it."""
    from . import regress

    def work():
        try:
            base = regress.baseline_to_bring(meta["project"], meta.get("script"))
            if base:
                L(f"bringing the report of the baseline ({base}) to compare this test at the end")
                collect(meta["project"], base, L, include_jtl=False)
        except Exception as exc:  # noqa: BLE001 - the end says that it is not here
            L(f"the baseline was not downloaded: {exc}")
    threading.Thread(target=work, daemon=True).start()


def collect(project, result_dir, L, token=None, include_jtl=True):
    """tar the result folder on the Master, download it through SSM and unpack it into the local clone."""
    c = aws.cfg()
    master = c["master"]
    token = token or f"fetch{int(time.time())}"
    outbox = f"{_jdir()}/outbox/{token}"
    limit = int(c.get("jtl_max_mb") or 200)
    script = f"""
cd {q(aws.remote_root() + '/' + project + '/results')} || exit 3
[ -d {q(result_dir)} ] || {{ echo "@@MISSING@@"; exit 4; }}
mkdir -p {q(outbox)}
MB=$(du -cm {q(result_dir)}/*.jtl 2>/dev/null | tail -1 | cut -f1)
EX=""
if [ {0 if include_jtl else 1} = 1 ]; then EX="--exclude=*.jtl"; echo "@@SKIPJTL@@";
elif [ "${{MB:-0}}" -gt {limit} ]; then EX="--exclude=*.jtl"; echo "@@NOJTL@@ $MB"; fi
tar -czf {q(outbox)}/{q(result_dir)}.tar.gz $EX {q(result_dir)} && echo "@@TAR@@ OK"
"""
    rc, out, err = aws.run(master, script, timeout=900)
    if "@@MISSING@@" in out:
        raise Abort(f"{result_dir} does not exist on the Master")
    if rc != 0 or "@@TAR@@ OK" not in out:
        raise Abort(f"could not package the results: {(out + err).strip()[-200:]}")
    nojtl = re.search(r"@@NOJTL@@ (\d+)", out)
    if nojtl:
        L(f"the .jtl is {nojtl.group(1)} MB (> {limit} MB): left on the Master, report downloaded without it")
    dest = projects.project_dir(project) / "results"
    dest.mkdir(exist_ok=True)
    # \\?\ paths on Windows: the HTML report's deepest files pass the 260-character limit
    tmpdir = projects.longpath(tempfile.mkdtemp(prefix="jmcc_", dir=str(Config.INSTANCE_DIR)))
    try:
        local_tar = tmpdir / f"{result_dir}.tar.gz"
        aws.fetch_file(master, outbox, f"{result_dir}.tar.gz", local_tar, L)
        with tarfile.open(local_tar) as tf:
            base = tmpdir / "x"
            safe_extract(tf, base, result_dir)
        src = base / result_dir
        if not src.is_dir():
            raise Abort("archive does not contain the result folder")
        final = projects.longpath(dest / result_dir)
        if final.exists():
            shutil.rmtree(final)
        shutil.move(str(src), str(final))
        L(f"results saved in {project}/results/{result_dir}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        try:
            aws.run(master, f"rm -rf {q(outbox)}", 60)
        except aws.AwsError:
            pass


def _shutdown_script(pid):
    """Orderly stop. Several tests may run on the Master: send Shutdown only to the UDP port of THIS run's JMeter
    (4445…4455). Prints @@SENT@@, @@GONE@@ or @@NOPORT@@."""
    return f"""
kill -0 {pid} 2>/dev/null || {{ echo "@@GONE@@"; exit 0; }}
d() {{ echo "$1"; for c in $(pgrep -P "$1" 2>/dev/null); do d "$c"; done; }}
PIDS=$(d {pid} | tr '\\n' '|' | sed 's/|$//')
[ -n "$PIDS" ] || {{ echo "@@GONE@@"; exit 0; }}
PORTS=$(ss -Hulnp 2>/dev/null | grep -E "pid=($PIDS)," | grep -oE ':(444[5-9]|445[0-5]) ' | tr -d ': ' | sort -u)
[ -n "$PORTS" ] || {{ echo "@@NOPORT@@"; exit 0; }}
for p in $PORTS; do echo -n "Shutdown" > /dev/udp/127.0.0.1/$p && echo "@@SENT@@ $p"; done
"""


def stop(meta, force=False):
    master = aws.cfg()["master"]
    pid = meta.get("remote_pid")
    if not pid:
        return "Cancelling before launch."
    if force:
        script = (f'kt() {{ for c in $(pgrep -P "$1" 2>/dev/null); do kt "$c"; done; kill -TERM "$1" 2>/dev/null; }}\n'
                  f"kill -TERM -- -{int(pid)} 2>/dev/null || kt {int(pid)}\n"
                  f'echo 143 > {q(_jdir())}/runs/{q(meta["id"])}.rc\n')
        aws.run(master, script, timeout=60)
        return "Kill sent to the Master (no HTML report will be generated)."
    script = _shutdown_script(int(pid))
    rc, out, _ = aws.run(master, script, timeout=60)
    if "@@GONE@@" in out:
        return "The test already ended on the Master."
    if "@@SENT@@" not in out:
        return ("Could not find this run's JMeter shutdown port on the Master; use Force stop "
                "(other tests on the Master are not affected).")
    return "Graceful shutdown requested on the Master (threads finish their current iteration)."


def resume_all():
    """After an app restart: re-attach to runs still executing on the Master."""
    for meta in runner.list_runs(limit=100):
        if meta.get("mode") != "aws" or meta.get("kind") != "test":
            continue
        if meta["status"] in ("running", "stopping") and meta.get("remote_pid"):
            _log(meta["id"], "Control Center restarted: re-attaching to the run on the Master")
            threading.Thread(target=monitor, args=(meta["id"],), daemon=True).start()
        elif meta["status"] == "starting":
            runner.update(meta["id"], status="interrupted", ended=time.time(),
                          error="Control Center restarted before the launch")


# --------------------------------------------------------------------------- remote info
def read_remote_log(run_id, offset=0, chunk=CHUNK):
    """Read-only view of the console log of ANY run on the Master (also another engineer's).
    Returns {text, offset, size, rc, alive}. Raises ValueError for a bad id, aws.AwsError on SSM failures."""
    if not re.match(r"^[0-9a-f]{12}$", str(run_id or "")):
        raise ValueError("invalid run id")
    offset, chunk = max(0, int(offset or 0)), max(1, int(chunk))
    j = _jdir()
    script = (f'J={q(j)}; RUN={q(run_id)}; L=$J/runs/$RUN.log\n'
              f'S=$(stat -c %s "$L" 2>/dev/null || stat -f %z "$L" 2>/dev/null || echo 0)\n'
              f'O={offset}; P=""\n'
              f'if [ "$O" -eq 0 ] && [ "$S" -gt 65536 ]; then O=$((S-65536)); P=1; fi\n'
              f'[ -n "$P" ] && printf "@@SKIP@@ %s\\n" "$O"\n'
              f'tail -c +$((O+1)) "$L" 2>/dev/null | head -c {chunk}\n'
              f'PID=$(grep -h -E "^[0-9]+ [^ ]+ [^ ]+ $RUN( |$)" "$J"/active.d/* 2>/dev/null | head -1 | cut -d" " -f1)\n'
              f'A=down; [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null && A=up\n'
              f'printf "\\n@@META@@ %s %s %s\\n" "$S" "$(cat "$J/runs/$RUN.rc" 2>/dev/null || echo -)" "$A"\n')
    rc, out, err = aws.run(aws.cfg()["master"], script, timeout=40)
    m = re.search(r"\n@@META@@ (\d+) (\S+)(?: (up|down))?\s*$", out)
    if not m:
        raise aws.AwsError(f"could not read the log of {run_id}: {(err or out).strip()[-150:]}")
    size, text = int(m.group(1)), out[:m.start()]
    skipped = re.match(r"@@SKIP@@ (\d+)\n", text)
    if skipped:
        offset, text = int(skipped.group(1)), "…\n" + text[skipped.end():]
    return {"text": text, "offset": offset + min(chunk, max(0, size - offset)), "size": size,
            "rc": None if m.group(2) == "-" else m.group(2), "alive": m.group(3) != "down"}


def master_active():
    """Tests running on the Master right now (any engineer): [{user, tag, run, project, distributed}]."""
    j = _jdir()
    rc, out, _ = aws.run(aws.cfg()["master"], f"J={q(j)}\n{_slot_scan()}\ntrue", timeout=40)
    return [{"user": u, "tag": t, "run": r, "project": "" if p == "-" else p, "distributed": d == "1"}
            for u, t, r, p, d in re.findall(r"@@ACTIVE@@ (\S+) (\S+) (\S+) (\S+) (\S+)", out)]


def _precheck(meta):
    """Fail fast (before copying anything) when the project, the Slaves or every Master slot is taken."""
    try:
        act = master_active()
    except aws.AwsError:
        return
    max_runs = int(aws.cfg().get("max_runs") or 3)
    for a in act:
        if a["project"] == meta["project"] and a["run"] != meta["id"]:
            raise Abort(f"{meta['project']} is already running on the Master: {a['user']} started {a['tag']} "
                        f"(run {a['run']}). Only one execution per project at a time.")
        if meta.get("distributed") and a["distributed"]:
            raise Abort(f"The Slaves are in use by {a['user']} ({a['tag']}): only one distributed test at a time.")
    if len(act) >= max_runs:
        raise Abort(f"The Master already runs {len(act)} tests (maximum {max_runs} at the same time).")


def _check_reservations(meta, L):
    """The Master is on by now, so this is the list that counts. Without an answer the test goes on, and says so. A
    scheduled test waits for the reservation to end as long as it would be retried with the Master busy: its slot is
    already used, so nothing else would start it."""
    from . import reservations, scheduler
    scheduled = str(meta.get("source") or "").startswith("schedule:")
    until = meta["created"] + scheduler.RETRY_MINUTES * 60 if scheduled else 0
    told = False
    while True:
        problem = reservations.refresh_quietly()
        if problem and not told:
            L(f"WARNING the reservations of the Master could not be read ({problem}): using the last ones known here")
        look = reservations.outlook(meta.get("distributed"), (meta.get("load") or {}).get("seconds"))
        if not look or look["level"] != "error":
            break
        if time.time() >= until:
            raise Abort(look["text"])
        if not told:
            L(f"waiting up to {scheduler.RETRY_MINUTES} min for the Master: {look['text']}")
        told = True
        for _ in range(RESERVED_POLL):
            if _cancelled(meta["id"]):
                raise Abort("cancelled before launch")
            time.sleep(1)
    if look:
        L(f"WARNING {look['text']}")


def _reserved_soon():
    """Why the servers should stay on for somebody else ("" when nobody reserved them for now or the next minutes)."""
    from . import reservations
    reservations.refresh_quietly()
    i = reservations.blocking(True, any_scope=True, margin=reservations.SOON)
    return f"{i['by']} reserved {reservations.NAMES[i['scope']]} ({reservations.when(i)})" if i else ""


def remote_results(project, limit=40):
    """Result folders on the Master for a project: [{name, mb, local}]."""
    pdir = projects.project_dir(project)
    rc, out, err = aws.run(aws.cfg()["master"],
                           f"cd {q(aws.remote_root() + '/' + project + '/results')} 2>/dev/null || exit 0\n"
                           f"ls -1dt Run_*/ Ejecucion_*/ 2>/dev/null | head -{int(limit)} | while read -r d; do "
                           f'd=${{d%/}}; echo "@@R@@ $d $(du -sm "$d" | cut -f1) $([ -f "$d/html_report/index.html" ] && echo 1 || echo 0)"; done',
                           timeout=60)
    out_list = []
    for name, mb, has in re.findall(r"@@R@@ (\S+) (\d+) ([01])", out):
        out_list.append({"name": name, "mb": int(mb), "has_report": has == "1",
                         "local": (pdir / "results" / name / "html_report" / "index.html").is_file()})
    return out_list


# --------------------------------------------------------------------------- ops (server maintenance jobs)
def op_start(log, ids=None):
    """Start every server, or only `ids` (e.g. just the Master, or the Master and one Slave)."""
    ids = [i for i in aws.node_ids(True) if ids is None or i in ids]
    if not ids:
        raise Abort("unknown server")
    inst = {i["id"]: i for i in aws.instances(use_cache=False)}
    stopped = [i for i in ids if inst[i]["state"] == "stopped"]
    if stopped:
        log(f"starting {len(stopped)} instance(s): {', '.join(inst[i]['role'] for i in stopped)}")
        aws.start(stopped)
    else:
        log("no stopped instances")
    aws.wait_ready(ids, log)
    left = aws.auto_off_minutes()
    if left is not None:
        log(f"servers ready · automatic shutdown at {aws.cfg()['auto_off']} (in {left / 60:.1f} h)")
    _team_sync(log)


def _team_sync(log):
    from . import team
    if not settings.get()["team"].get("auto_sync"):
        return
    try:
        team.sync(log)
    except Exception as exc:  # noqa: BLE001 - the sync never fails the job that triggered it
        log(f"team sync failed: {exc}")


def op_stop(log, force=False, ids=None):
    """Stop every server, or only `ids`. A busy Master (or busy Slaves) is refused unless forced."""
    only = ids
    ids = [i for i in aws.node_ids(True) if only is None or i in only]
    if not ids:
        raise Abort("unknown server")
    inst = {i["id"]: i for i in aws.instances(use_cache=False)}
    master = aws.cfg()["master"]
    if not force and inst.get(master, {}).get("state") == "running" and inst[master]["ssm"]:
        active = master_active()
        if active and only is not None and master not in ids:
            active = [a for a in active if a["distributed"]]   # a Slave is only in use by distributed tests
        if active:
            raise Abort("Tests are running on the Master: " + ", ".join(f"{a['user']} {a['tag']}" for a in active)
                        + ". Stop them first (or use Force stop).")
        reserved = _reserved_soon()
        if reserved:
            raise Abort(f"{reserved}. Agree with them first, free the reservation, or use Force stop.")
    running = [i for i in ids if inst[i]["state"] in ("running", "pending")]
    if not running:
        log("all servers are already stopped")
        return
    from . import tunnels
    if master in running:
        tunnels.close_all()
    log(f"stopping {len(running)} instance(s): {', '.join(inst[i]['role'] for i in running)}")
    aws.stop(running)
    deadline = time.time() + 240
    while time.time() < deadline:
        cur = [i for i in aws.instances(use_cache=False) if i["id"] in ids]
        log("servers: " + ", ".join(f"{i['role']}={i['state']}" for i in cur))
        if all(i["state"] in ("stopped", "terminated", "not-found") for i in cur):
            return
        time.sleep(8)


def op_sync(log, force=False, project=None):
    c = aws.cfg()
    inst = {i["id"]: i for i in aws.instances(use_cache=False)}
    ids = [i for i in aws.node_ids(True) if inst[i]["state"] == "running" and inst[i]["ssm"]]
    if not ids:
        raise Abort("no running servers to sync")
    if (c.get("sync_method") or "push") == "push":
        busy = []
        try:
            busy = sorted({a["project"] for a in master_active() if a["project"]})
        except aws.AwsError:
            pass
        br, sha, n = push_sync.local_state()
        log(f"{'MIRROR ' if force else ''}copy of {project or 'every project'} from this computer ({br}@{sha[:8]}"
            f"{f' + {n} uncommitted change(s)' if n else ''}) to {len(ids)} server(s)")
        if project and project in busy:
            raise Abort(f"{project} has a test running on the Master; its files cannot change until it ends")
        if busy and not project:
            log(f"  left untouched because a test is running: {', '.join(busy)}")
        try:
            if project:
                push_sync.push(ids, log, only=[project, "webapp/bin"])
            else:
                push_sync.push(ids, log, mirror=force, skip=busy)
        except push_sync.SyncError as exc:
            raise Abort(str(exc))
        log("all servers have this computer's scripts")
        return
    br = c.get("branch") or gitops.branch()
    try:
        gitops._git("fetch", "--quiet", "origin", br, timeout=60)
        want = gitops.head_sha(f"origin/{br}")
    except (gitops.GitError, subprocess.TimeoutExpired) as exc:
        raise Abort(f"cannot read origin/{br} from this computer: {exc}")
    log(f"{'FORCE ' if force else ''}sync origin/{br} @ {want[:8]} on {len(ids)} server(s)")
    results = aws.run_many(ids, gitops.server_sync_script(aws.remote_root(), br, force), timeout=180)
    bad = 0
    for iid in ids:
        r = results[iid]
        role = inst[iid]["role"]
        if isinstance(r, Exception):
            log(f"  {role}: ERROR {r}")
            bad += 1
            continue
        rc, out, err = r
        m = re.search(r"@@SHA@@ ([0-9a-f]{40})", out)
        if rc == 0 and m and m.group(1) == want:
            log(f"  {role}: OK {m.group(1)[:8]}")
        else:
            log(f"  {role}: FAILED (exit {rc}) {(out + err).strip()[-200:]} — {gitops.sync_hint(rc, out + err)}")
            bad += 1
    if bad:
        raise Abort(f"{bad} server(s) not in sync (see the reason above each server).")
    log("all servers in sync with the repository")


def op_health(log):
    c = aws.cfg()
    inst = aws.instances(use_cache=False)
    up = [i for i in inst if i["state"] == "running" and i["ssm"]]
    for i in inst:
        log(f"{i['role']}: {i['id']} {i['state']}{' · SSM online' if i['ssm'] else ''} {i['private_ip']} {i['type']}")
    if not up:
        return
    script = (f"echo \"host=$(hostname) up=$(uptime -p 2>/dev/null || uptime)\"\n"
              f"echo \"disk=$(df -h {q(aws.remote_root())} 2>/dev/null | tail -1 | awk '{{print $4\" free of \"$2}}')\"\n"
              f"echo \"jmeter=$(command -v jmeter || echo NOT-FOUND)\"\n"
              f"echo \"rsync=$(command -v rsync || echo no) ssh22=$( (exec 3<>/dev/tcp/127.0.0.1/22) 2>/dev/null && echo up || echo DOWN)\"\n"
              + ("" if (c.get("sync_method") or "push") == "push" else
                 f"cd {q(aws.remote_root())} 2>/dev/null && echo \"git=$(git rev-parse --abbrev-ref HEAD) "
                 f"$(git rev-parse --short HEAD) dirty=$(git status --porcelain 2>/dev/null | grep -v '^??' | wc -l | tr -d ' ')\"\n"))
    results = aws.run_many([i["id"] for i in up], script, timeout=90)
    for i in up:
        r = results[i["id"]]
        if isinstance(r, Exception):
            log(f"  {i['role']}: ERROR {r}")
        else:
            for line in r[1].strip().splitlines():
                log(f"  {i['role']}: {line}")
    master = next((i for i in up if i["id"] == c["master"]), None)
    slaves = [i for i in up if i["id"] != c["master"]]
    if master and slaves:
        port = int(c.get("rmi_port") or 1099)
        probe = "\n".join(f'(timeout 4 bash -c "</dev/tcp/{s["private_ip"]}/{port}") 2>/dev/null && echo "{s["role"]} '
                          f'jmeter-server UP ({s["private_ip"]}:{port})" || echo "{s["role"]} jmeter-server DOWN '
                          f'({s["private_ip"]}:{port})"' for s in slaves)
        rc, out, _ = aws.run(master["id"], probe, timeout=60)
        for line in out.strip().splitlines():
            log(f"  master → {line}")
    if master:
        active = master_active()
        mx = int(c.get("max_runs") or 3)
        if active:
            for a in active:
                log(f"  master slot: {a['user']} running {a['tag']} ({a['project'] or '?'}, run {a['run']}"
                    f"{', distributed' if a['distributed'] else ''})")
        log(f"  master slots in use: {len(active)}/{mx}")
    if (c.get("sync_method") or "push") == "push":
        for i in up:
            ok, msg = push_sync.test(i["id"])
            log(f"  {i['role']}: SSH through SSM {'OK ' + msg if ok else 'FAILED: ' + msg}")


def op_sso_login(log):
    args = aws._base_args() + ["sso", "login"]
    log("running: aws sso login (a browser window opens on this computer)")
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise Abort("AWS CLI not found on this computer")
    deadline = time.time() + 300
    for line in proc.stdout:
        log(line.rstrip())
        if time.time() > deadline:
            proc.kill()
            raise Abort("SSO login timed out")
    if proc.wait() != 0:
        raise Abort("aws sso login failed (is this profile an SSO profile? otherwise run 'aws configure')")
    aws.invalidate()
    ident = aws.identity()
    log(f"signed in: {ident['email'] or ident['arn'].rsplit('/', 1)[-1]}")
    from . import team
    ok, why = team.master_ready()
    if ok:
        _team_sync(log)
    else:
        log(f"team sync: {why} — it runs when the servers start")


def op_team_sync(log):
    from . import team
    team.sync(log)


def op_fetch(project, result_dir):
    def job(log):
        collect(project, result_dir, log)
        arrived(project, result_dir, log)
    return job
