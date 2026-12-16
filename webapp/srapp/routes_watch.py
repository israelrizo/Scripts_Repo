"""Watch a test launched by ANOTHER engineer (it runs on the shared Master): console, InfluxDB live charts and
New Relic, read-only. The owner can also ask the team to monitor his test while he is away."""
import re
import time

from flask import abort, flash, g, jsonify, redirect, render_template, request, url_for

from . import aws, google, influx, newrelic, projects, remote_run, runner, settings, team
from .app import app, login_required

RUN_ID = re.compile(r"^[0-9a-f]{12}$")
LIVE = ("running", "starting", "stopping")
NOTE_MAX = 300


def _valid(run_id):
    if not RUN_ID.match(run_id or ""):
        abort(404)


def _pseudo_meta(run_id):
    """Run record of someone else's test (Master history + live slots). None when the Master knows nothing of it."""
    try:
        rec = team.remote_record(run_id)
    except (aws.AwsError, team.TeamError):
        rec = None
    try:
        slot = next((a for a in remote_run.master_active() if a["run"] == run_id), None)
    except aws.AwsError:
        slot = None
    rec = rec or team.cached_history().get(run_id)   # Master off or no AWS session: what this computer already knows
    if not rec and not slot:
        return None
    meta = dict(rec or {})
    if slot:
        meta.setdefault("project", slot["project"])
        meta.setdefault("tag", slot["tag"])
        meta.setdefault("user", slot["user"])
        meta["distributed"] = meta.get("distributed") or slot["distributed"]
    meta.update(id=run_id, kind="test", live=bool(slot))
    if slot:
        meta["status"] = "running"
    elif meta.get("status") in LIVE or not meta.get("status"):
        meta["status"] = "finished"   # no slot any more: the record was left as running (e.g. the owner is offline)
    if slot and not meta.get("started"):
        meta["started"] = meta.get("created") or time.time()
    return meta


@app.get("/watch/<run_id>")
@login_required()
def watch_run(run_id):
    _valid(run_id)
    if runner.get(run_id):
        return redirect(url_for("run_detail", run_id=run_id))
    if not settings.aws_mode():
        flash("Remote (AWS) mode is disabled. Enable it in Settings → AWS.", "warn")
        return redirect(url_for("runs"))
    meta = _pseudo_meta(run_id)
    if not meta:
        flash("That test is not on the Master (it may be old or the AWS session expired).", "warn")
        return redirect("/runs?scope=team")
    # the targets published by who launched it win: this computer may have another version of the script, or none
    targets, note = [t for t in meta.get("targets") or [] if influx.NAME_RE.match(t.get("db") or "")
                     and influx.NAME_RE.match(t.get("application") or "")], ""
    try:
        if targets:
            raise StopIteration
        sp = projects.project_dir(meta.get("project") or "") / (meta.get("script") or "")
        if not meta.get("script") or not sp.is_file():
            raise projects.ProjectError("script missing")
        targets = influx.listener_targets(sp, influx.meta_props(meta))
    except StopIteration:
        pass
    except (projects.ProjectError, OSError, ValueError):
        note = ("The project or script of this test is not in your local clone (pull the repository): "
                "the live charts are unavailable.")
    started = meta.get("started") or meta.get("created") or time.time()
    return render_template("watch.html", run=meta, targets=targets, targets_note=note,
                           started_ms=int(started * 1000 - 5000),
                           ended_ms=int(meta["ended"] * 1000 + 15000) if meta.get("ended") and not meta["live"] else None,
                           live=meta["live"], nr_enabled=newrelic.enabled())


@app.get("/watch/schedule/<sid>")
@login_required()
def watch_schedule(sid):
    """Permanent link of a schedule, valid before it fires and on every computer: opens its test when it is running,
    else its last one, else says when it starts."""
    if not re.match(r"^[0-9a-f]{8,32}$", sid):
        abort(404)
    if not settings.aws_mode():
        flash("Remote (AWS) mode is disabled. Enable it in Settings → AWS.", "warn")
        return redirect(url_for("runs"))
    from . import scheduler
    item, last = None, ""
    mine = next((s for s in scheduler.load() if s["id"] == sid), None)
    if mine:
        h = next((h for h in mine.get("history") or [] if str(h.get("result", "")).startswith("run ")), None)
        nxt = scheduler.next_run(mine)
        item = {"project": mine["project"], "tag": mine["tag"], "next": nxt.strftime("%Y-%m-%d %H:%M") if nxt else ""}
        last = h["result"][4:] if h else ""
    else:
        try:   # the owner publishes the run id when it fires; one look at the Master, this is a click and not a poll
            for a in remote_run.master_active():
                if (team.remote_record(a["run"]) or {}).get("schedule") == sid:
                    return redirect(url_for("watch_run", run_id=a["run"]))
            team.sync_schedules()
        except (aws.AwsError, team.TeamError):
            pass
        t = next((t for t in team.team_schedules() if t.get("id") == sid), None)
        if t:
            item = {"project": t["project"], "tag": t["tag"],
                    "next": t["next_dt"].strftime("%Y-%m-%d %H:%M") if t["next_dt"] else ""}
            last = t.get("last_run") or ""
        else:
            rec = next((r for r in team.history() if r.get("schedule") == sid), None)
            last = rec["id"] if rec else ""
    if last:
        return redirect(url_for("watch_run", run_id=last))
    if item and item["next"]:
        flash(f"{item['tag']} ({item['project']}) has not started yet: it runs on {item['next']}. This link opens it live "
              "then.", "warn")
    else:
        flash("That schedule has no test to watch (deleted, paused or not synced yet).", "warn")
    return redirect(url_for("schedules"))


@app.get("/api/team/live")
@login_required()
def team_live():
    from . import notifications
    d = notifications.live_runs()
    return jsonify(at=d["at"], runs=[dict(a, url=url_for("watch_run", run_id=a["run"])) for a in d["runs"]
                                     if RUN_ID.match(a["run"])])


@app.get("/api/watch/<run_id>/health")
@login_required()
def watch_health(run_id):
    """The generators right now, for whoever watches a teammate's test (read again at most every 20 s)."""
    from . import health
    _valid(run_id)
    try:
        ids = aws.node_ids(request.args.get("slaves") == "1")
        up = {i["id"] for i in aws.instances() if i["state"] == "running" and i["ssm"]}
        got = health.sample([i for i in ids if i in up], max_age=20)
    except aws.AwsError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(every=health.EVERY, nodes=[dict(r, lasting=list(r["problems"].values())) for r in got.values()
                                              if "error" not in r])


@app.get("/api/watch/<run_id>/log")
@login_required()
def watch_log(run_id):
    _valid(run_id)
    try:
        d = remote_run.read_remote_log(run_id, request.args.get("offset", 0, type=int))
    except aws.AwsError as exc:
        return jsonify(error=str(exc)), 502
    if d["alive"]:
        status = "running"
    else:
        status = "finished" if d["rc"] in (None, "0") else "failed"
    return jsonify(text=d["text"], offset=d["offset"], status=status, alive=d["alive"],
                   more=d["offset"] < d["size"])


@app.get("/watch/<run_id>/newrelic")
@login_required()
def watch_newrelic(run_id):
    _valid(run_id)
    if not newrelic.enabled():
        return jsonify(error="New Relic is not configured"), 400
    meta = _pseudo_meta(run_id)
    if not meta or not meta.get("project"):
        return jsonify(error="That test is not on the Master"), 404
    try:
        t = projects.get_tag(meta["project"], meta.get("tag", "")) or {}
        apps = [a for a in meta.get("nr_apps") or [] if newrelic.APP_RE.match(a)]
        source = "pinned"
        if not apps:
            apps, source = newrelic.apps_for(meta["project"], meta.get("script"), t.get("extra_args", ""))
        if not apps:
            return jsonify(error="No APM service matched this script; pin them in project → Settings"), 404
        start = int((meta.get("started") or meta.get("created") or time.time()) * 1000) - 60000
        end = int((meta.get("ended") or time.time()) * 1000) + 60000
        summary = newrelic.window_summary(apps, start, end, meta["project"])
        summary["source"] = source
        return jsonify(summary)
    except (newrelic.NewRelicError, projects.ProjectError, aws.AwsError) as exc:
        return jsonify(error=str(exc)), 502


@app.post("/runs/<run_id>/ask-watch")
@login_required("operator")
def ask_watch(run_id):
    meta = runner.get(run_id)
    if not meta or meta.get("kind") != "test" or meta.get("mode") != "aws":
        abort(404)
    back = redirect(url_for("run_detail", run_id=run_id))
    if meta.get("status") not in ("running", "starting"):
        flash("The test is not running, there is nothing to monitor.", "warn")
        return back
    who = meta.get("email") or meta.get("user") or g.user["username"]
    note = (request.form.get("note") or "").strip()[:NOTE_MAX]
    try:
        team._write_remote(f"{remote_run._jdir()}/watch/{run_id}.json",
                           {"id": run_id, "run": run_id, "by": who, "note": note, "at": time.time(),
                            "project": meta["project"], "tag": meta.get("tag", "")})
    except (aws.AwsError, team.TeamError) as exc:
        flash(f"Could not publish the request: {exc}", "warn")
        return back
    sent = 0
    if settings.get()["chat"].get("enabled"):
        text = (f"{who} asks the team to monitor {meta.get('tag', '')} ({meta['project']}). "
                f"Open it in your Control Center: {settings.watch_url(run_id)}")
        if note:
            text += f"\n{note}"
        for space in google.chat_targets(meta["project"]):
            try:
                google.send_chat(space, {"text": text})
                sent += 1
            except Exception:  # noqa: BLE001 - a broken webhook must not hide the others
                app.logger.exception("ask-watch: chat space failed")
    if sent:
        flash(f"The team was asked to monitor this test ({sent} Google Chat space(s) and Control Center notifications).", "ok")
    else:
        flash("The team was asked to monitor this test: only Control Center notifications will show it.", "ok")
    return back
