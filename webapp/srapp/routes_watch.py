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
    targets, note = [], ""
    try:
        sp = projects.project_dir(meta.get("project") or "") / (meta.get("script") or "")
        if not meta.get("script") or not sp.is_file():
            raise projects.ProjectError("script missing")
        targets = influx.listener_targets(sp, influx.meta_props(meta))
    except (projects.ProjectError, OSError, ValueError):
        note = ("The project or script of this test is not in your local clone (pull the repository): "
                "the live charts are unavailable.")
    started = meta.get("started") or meta.get("created") or time.time()
    return render_template("watch.html", run=meta, targets=targets, targets_note=note,
                           started_ms=int(started * 1000 - 5000),
                           ended_ms=int(meta["ended"] * 1000 + 15000) if meta.get("ended") and not meta["live"] else None,
                           live=meta["live"], nr_enabled=newrelic.enabled())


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
    return jsonify(text=d["text"], offset=d["offset"], status=status, alive=d["alive"])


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
                f"Open it in your Control Center: http://localhost:8090/watch/{run_id}")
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
