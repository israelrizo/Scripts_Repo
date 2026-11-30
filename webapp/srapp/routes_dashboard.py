"""Dashboard: team metrics per week (Monday to Sunday) and the weekly report deck (.pptx), saved to the engineer's
Google Drive (Google Drive for desktop) or downloaded."""
import io
import json
import threading
from datetime import date, timedelta

from flask import flash, g, jsonify, redirect, render_template, request, send_file, url_for

from . import drive, metrics, weekly_deck
from .app import app, login_required
from .config import Config

_lock = threading.Lock()
FIELDS = ("team", "area", "author", "role", "lead", "lead_title", "mode", "general", "timeline", "equipo", "resumen",
          "logros", "actividades", "milestones", "riesgos", "closing", "site")


def _store():
    return Config.INSTANCE_DIR / "weekly_report.json"


def _last(username):
    try:
        return json.loads(_store().read_text(encoding="utf-8")).get(username) or {}
    except (OSError, ValueError):
        return {}


def _remember(username, content):
    with _lock:
        try:
            data = json.loads(_store().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data[username] = {k: content.get(k, "") for k in weekly_deck.KEEP}
        _store().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _week_arg(value):
    try:
        return metrics.week_start(date.fromisoformat(value)) if value else metrics.week_start()
    except ValueError:
        return metrics.week_start()


@app.get("/api/notifications")
@login_required()
def api_notifications():
    from . import i18n, notifications
    items, unread = notifications.for_user(g.user["username"])
    me = g.user["username"]
    return jsonify(unread=unread, desktop=notifications.prefs(me).get("desktop", False), items=[
        {"id": i["id"], "kind": i["kind"], "level": i.get("level", "info"), "title": i18n.t_plain(i["title"]),
         "body": i18n.t_plain(i.get("body", "")), "url": i.get("url", ""), "created": i["created"],
         "read": me in i.get("read_by", [])} for i in items])


@app.post("/api/notifications/read")
@login_required()
def api_notifications_read():
    from . import notifications
    ids = request.form.getlist("id") or None
    notifications.mark_read(g.user["username"], ids)
    return jsonify(ok=True)


@app.get("/dashboard")
@login_required()
def team_dashboard():
    start = _week_arg(request.args.get("week"))
    w = metrics.week(start)
    this = metrics.week_start()
    return render_template("team_dashboard.html", w=w, form=weekly_deck.prefill(w, _last(g.user["username"])),
                           prev_week=(start - timedelta(days=7)).date().isoformat(),
                           next_week=(start + timedelta(days=7)).date().isoformat() if start < this else None,
                           this_week=start >= this, week=start.date().isoformat(), person=weekly_deck.person,
                           short=metrics.short_project, drive_folder=_drive_folder())


def _drive_folder():
    try:
        return drive.folder_for(g.user["username"])
    except drive.DriveError:
        return None


@app.post("/dashboard/report")
@login_required()
def weekly_report():
    start = _week_arg(request.form.get("week"))
    content = {k: (request.form.get(k) or "").strip()[:6000] for k in FIELDS}
    try:
        w = metrics.week(start)
        data = weekly_deck.build(content, w)
    except weekly_deck.DeckError as exc:
        flash(str(exc), "error")
        return redirect(url_for("team_dashboard", week=start.date().isoformat()))
    _remember(g.user["username"], content)
    name = weekly_deck.file_name(w)
    if request.form.get("to") == "drive":
        try:
            f = drive.save(g.user["username"], name, data)
            flash(f"Presentation saved in your Google Drive: {f}. Drive for desktop uploads it in a few seconds; "
                  "open it in Drive with Google Slides.", "ok")
        except (drive.DriveError, OSError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("team_dashboard", week=start.date().isoformat()))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation")
