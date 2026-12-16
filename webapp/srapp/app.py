"""Scripts_Repo JMeter Control Center - Flask application."""
import functools
import io
import os
import re
import secrets
import tarfile
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from markupsafe import Markup
from werkzeug.security import safe_join

from . import confluence, i18n, influx, projects, runner, settings, totp, users, version
from . import compare as cmp
from . import report as rpt
from .config import Config, load_secret_key
from .icons import icon
from .repolock import RepoBusy, edits_repo

app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_secret_key(),
    MAX_CONTENT_LENGTH=Config.MAX_UPLOAD_MB * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_NAME="sr_session",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=Config.SESSION_HOURS),
)

_failed_logins = {}  # (ip, user) -> [count, first_ts]
LOCK_AFTER, LOCK_SECONDS = 5, 300


# --------------------------------------------------------------------------- helpers
@app.template_filter("dt")
def _dt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "—"


@app.template_filter("size")
def _size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


@app.template_filter("duration")
def _duration(meta):
    if not meta.get("started"):
        return "—"
    secs = int((meta.get("ended") or time.time()) - meta["started"])
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token
app.jinja_env.globals["icon"] = icon
i18n.init_app(app)
app.jinja_env.globals["csp_nonce"] = lambda: g.get("csp_nonce", "")


def _allowed_hosts():
    hosts = {"localhost", "127.0.0.1", "[::1]", "::1"}
    pub = settings.get()["app"].get("public_url") or ""
    host = urlparse(pub).hostname
    if host:
        hosts.add(host.lower())
    hosts.update(h.strip().lower() for h in os.environ.get("SR_ALLOWED_HOSTS", "").split(",") if h.strip())
    return hosts


@app.before_request
def _load_user():
    # DNS rebinding: a web page can resolve its own name to 127.0.0.1 and talk to this app; only answer known names
    host = (request.host or "").rsplit(":", 1)[0].lower() if not (request.host or "").startswith("[") \
        else (request.host or "").split("]")[0] + "]"
    if host not in _allowed_hosts():
        abort(400, "Unknown host name. Open the app at http://localhost:8090 (or add the name to SR_ALLOWED_HOSTS).")
    g.csp_nonce = secrets.token_urlsafe(16)
    g.user = None
    g.api = False
    if request.path.startswith("/api/v1/"):
        auth = request.headers.get("Authorization", "")
        u = users.user_by_token(auth[7:].strip()) if auth.startswith("Bearer ") else None
        if not u:
            return jsonify(error="invalid or missing API token"), 401
        g.user, g.api = u, True
        return None
    name = session.get("user")
    if name:
        u = users.get(name)
        if u:
            g.user = {"username": name, "role": u["role"]}
        else:
            session.clear()
    if request.method == "POST":
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Invalid or missing CSRF token, reload the page.")


@app.after_request
def _headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    # JMeter HTML dashboards (results/<run>/report/) ship their own inline scripts: they keep the basic headers only
    if resp.mimetype == "text/html" and "/report/" not in request.path and g.get("csp_nonce"):
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; "
                                f"script-src 'self' 'nonce-{g.csp_nonce}'; "
                                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; "
                                "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; "
                                "frame-ancestors 'self'")
    if request.path.startswith(("/login", "/account", "/admin")):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.context_processor
def _ctx():
    return {"me": g.get("user"), "can": can, "cfg": Config, "grafana_url": settings.get()["grafana"].get("url"),
            "grafana_link": settings.grafana_link, "crit_presets": rpt.CRITERIA_PRESETS, "app_version": version.info,
            "watch_url": settings.watch_url, "p95_limit": rpt.p95_limit, "stop_rule": rpt.stop_rule}


def can(role):
    return bool(g.get("user")) and users.ROLE_RANK[g.user["role"]] >= users.ROLE_RANK[role]


def login_required(role="viewer"):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    return jsonify(error="login required"), 401
                return redirect(url_for("login", next=request.full_path))
            if not can(role):
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def _project_or_404(name):
    try:
        projects.project_dir(name)
    except projects.ProjectError:
        abort(404)
    return name


@app.errorhandler(projects.ProjectError)
@app.errorhandler(RepoBusy)
def _project_error(exc):
    if request.path.startswith("/api/"):
        return jsonify(error=str(exc)), 400
    flash(str(exc), "error")
    return redirect(request.referrer or url_for("dashboard"))


@app.errorhandler(413)
def _too_big(_exc):
    flash(f"File too large (limit {Config.MAX_UPLOAD_MB} MB, SR_MAX_UPLOAD_MB).", "error")
    return redirect(request.referrer or url_for("dashboard"))


# --------------------------------------------------------------------------- auth
@app.route("/login", methods=["GET", "POST"])
def login():
    if users.count() == 0:
        return render_template("login.html", no_users=True)
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        key = (request.remote_addr, username.lower())
        count, first = _failed_logins.get(key, (0, time.time()))
        if count >= LOCK_AFTER and time.time() - first < LOCK_SECONDS:
            flash("Too many failed attempts, try again in a few minutes.", "error")
            return render_template("login.html"), 429
        user = users.authenticate(username, request.form.get("password", ""))
        if user:
            _failed_logins.pop(key, None)
            nxt = request.args.get("next", "")
            session.clear()
            if user.get("totp_enc"):
                session["pending_2fa"] = {"user": username, "ts": time.time(), "next": nxt}
                csrf_token()
                return redirect(url_for("login_2fa"))
            return _complete_login(username, nxt)
        if time.time() - first >= LOCK_SECONDS:
            count, first = 0, time.time()
        _failed_logins[key] = (count + 1, first)
        flash("Invalid username or password.", "error")
    return render_template("login.html")


def _complete_login(username, nxt=""):
    session.clear()
    session.permanent = True
    session["user"] = username
    csrf_token()
    safe = (nxt.startswith("/") and not nxt.startswith(("//", "/\\")) and "\\" not in nxt
            and not urlparse(nxt).netloc and not any(ord(ch) < 32 for ch in nxt))
    return redirect(nxt if safe else url_for("dashboard"))


@app.route("/login/2fa", methods=["GET", "POST"])
def login_2fa():
    pending = session.get("pending_2fa")
    if not pending or time.time() - pending["ts"] > 300:
        session.pop("pending_2fa", None)
        flash("Sign in again.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        key = (request.remote_addr, "2fa:" + pending["user"])
        count, first = _failed_logins.get(key, (0, time.time()))
        if count >= LOCK_AFTER and time.time() - first < LOCK_SECONDS:
            session.pop("pending_2fa", None)
            flash("Too many wrong codes, try again later.", "error")
            return redirect(url_for("login"))
        u = users.get(pending["user"]) or {}
        counter = totp.verify(settings.decrypt(u.get("totp_enc", "")), request.form.get("code"), u.get("totp_last"))
        if counter is not None:
            users.set_totp_last(pending["user"], counter)
            _failed_logins.pop(key, None)
            return _complete_login(pending["user"], pending.get("next", ""))
        _failed_logins[key] = (count + 1, first)
        flash("Wrong or expired code.", "error")
    return render_template("login_2fa.html", username=pending["user"])


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required()
def account():
    me = g.user["username"]
    if request.method == "POST":
        action = request.form.get("action", "password")
        try:
            if action == "password":
                if not users.authenticate(me, request.form.get("current", "")):
                    raise ValueError("Current password is wrong.")
                if request.form.get("new") != request.form.get("confirm"):
                    raise ValueError("New passwords do not match.")
                users.set_password(me, request.form.get("new", ""))
                flash("Password updated.", "ok")
            elif action == "email":
                users.set_email(me, request.form.get("email"))
                flash("E-mail saved.", "ok")
            elif action == "2fa_start":
                session["totp_setup"] = totp.new_secret()
            elif action == "2fa_confirm":
                secret = session.get("totp_setup")
                counter = totp.verify(secret or "", request.form.get("code"))
                if not secret or counter is None:
                    raise ValueError("Code not valid, scan the QR again and use the current code.")
                users.set_totp(me, settings.encrypt(secret))
                users.set_totp_last(me, counter)
                session.pop("totp_setup", None)
                flash("Two-factor authentication enabled.", "ok")
            elif action == "2fa_disable":
                u = users.get(me)
                if totp.verify(settings.decrypt(u.get("totp_enc", "")), request.form.get("code"), u.get("totp_last")) is None:
                    raise ValueError("Wrong code; 2FA is still enabled.")
                users.clear_totp(me)
                flash("Two-factor authentication disabled.", "ok")
            elif action == "token_add":
                token = users.add_api_token(me, request.form.get("name", "ci"))
                session["new_token"] = token
                flash("API token created. Copy it now, it will not be shown again.", "ok")
            elif action == "jmeter":
                from . import jmeter_gui
                path = request.form.get("jmeter_path", "")
                if path:
                    exe = jmeter_gui.resolve(path)
                    flash(f"JMeter found: {exe}", "ok")
                    try:
                        done = jmeter_gui.ensure_windows_env(exe)
                    except OSError as exc:
                        done = []
                        flash(f"Could not declare JMeter for Windows ({exc}).", "warn")
                    if done:
                        flash("Declared for Windows (your user): " + "; ".join(done)
                              + ". New consoles and Explorer pick it up; .jmx files now open in JMeter.", "ok")
                    problem = jmeter_gui.java_problem()
                    if problem:
                        flash(problem, "warn")
                users.set_jmeter_path(me, path)
            elif action == "lang":
                users.set_lang(me, request.form.get("lang", ""))
                g.lang = None
                flash("Language saved.", "ok")
                nxt = request.form.get("next", "")
                if nxt.startswith("/") and not nxt.startswith("//"):
                    return redirect(nxt)
            elif action == "notify":
                from . import notifications
                users.set_notify(me, {**{k: bool(request.form.get(k)) for k in notifications.KINDS},
                                      "desktop": bool(request.form.get("desktop"))})
                flash("Notification preferences saved.", "ok")
            elif action == "drive":
                from pathlib import Path as _P
                path = request.form.get("drive_path", "").strip().strip('"')
                if path and not _P(os.path.expanduser(path)).is_dir():
                    raise ValueError(f"Folder not found on this computer: {path}")
                users.set_drive_path(me, path)
                flash("Google Drive folder saved." if path else "Google Drive folder: detected automatically.", "ok")
            elif action == "token_delete":
                users.delete_api_token(me, request.form.get("id", ""))
                flash("API token revoked.", "ok")
        except Exception as exc:  # noqa: BLE001 - ValueError, GuiError
            flash(str(exc), "error")
        return redirect(url_for("account"))
    u = users.get(me) or {}
    setup = session.get("totp_setup")
    from . import drive, jmeter_gui, notifications
    return render_template("account.html", u=u, notify=notifications.prefs(me), notify_kinds=notifications.KINDS, has_2fa=bool(u.get("totp_enc")), setup=setup,
                           jmeter_found=jmeter_gui.detect(), drive_found=drive.detect(u.get("email", "")),
                           qr=totp.qr_svg(totp.uri(setup, me)) if setup else None,
                           new_token=session.pop("new_token", None), tokens=u.get("api_tokens", []))


# --------------------------------------------------------------------------- dashboard
@app.get("/")
@login_required()
def dashboard():
    return render_template("dashboard.html", projects=projects.list_projects(),
                           active=runner.active_runs(), recent=runner.list_runs(limit=8),
                           jmeter_ok=runner.jmeter_available())


@app.get("/api/status")
@login_required()
def api_status():
    ok, detail = influx.ping()
    slaves = [] if settings.aws_mode() else runner.slave_status()
    return jsonify(slaves=slaves, active=runner.active_runs(), aws=settings.aws_mode(),
                   influx={"ok": ok, "detail": detail}, jmeter=runner.jmeter_available())


@app.route("/projects/new", methods=["GET", "POST"])
@login_required("admin")
def new_project():
    if request.method == "POST":
        folder = projects.create_project(request.form.get("slug"), request.form.get("app_name"),
                                         request.form.get("folders"))
        flash(f"Project {folder} created from the template. Upload scripts and register tags.", "ok")
        db = (request.form.get("influx_db") or "").strip()
        if db:
            try:
                influx.create_database(db)
                flash(f"InfluxDB database {db} is ready.", "ok")
            except influx.InfluxError as exc:
                flash(f"{exc}. Create it later in the project's Live monitor tab.", "warn")
        return redirect(url_for("project", name=folder, tab="scripts"))
    return render_template("new_project.html", suffix=Config.PROJECT_SUFFIX)


# --------------------------------------------------------------------------- project
@app.get("/p/<name>")
@login_required()
def project(name):
    _project_or_404(name)
    tab = request.args.get("tab", "tags")
    ctx = {"name": name, "tab": tab, "tags": projects.parse_tags(name), "slaves": runner.slave_list()}
    if tab == "tags":
        from . import gitops
        ctx.update(unshared=gitops.unshared_tags(name), team_ahead=gitops.project_behind(name))
    if tab == "scripts":
        ctx.update(scripts=projects.list_scripts(name), folders=projects.test_subfolders(name),
                   folder_info=projects.test_folder_info(name))
        from . import loadplan
        base = projects.project_dir(name)
        loads = [dict(loadplan.read(base / s), script=s) for s in sorted({t["script"] for t in ctx["tags"] if t["exists"]})]
        ctx.update(loads=sorted(loads, key=lambda x: ("ok", "fixable", "no").index(x["state"])))
    elif tab == "data":
        ctx.update(data=projects.list_data(name))
    elif tab == "results":
        ctx.update(results=projects.list_results(name), published=rpt.history(name))
    elif tab == "runs":
        ctx.update(runs=runner.list_runs(project=name))
    elif tab == "monitor":
        targets = _safe_targets(name, all_rows=True)
        master_ip = ""
        if settings.aws_mode():
            try:
                from . import aws
                master_ip = next((i["private_ip"] for i in aws.instances() if i["role"] == "master"), "")
            except Exception:  # noqa: BLE001 - only used to tell our InfluxDB from another one
                pass
        for t in targets:
            t["ours"] = influx.ours(t["url"], master_ip)
        db_status, db_error, all_dbs, db_usage = {}, None, [], {}
        try:
            db_status = influx.database_status(sorted({t["db"] for t in targets if t["ours"] and t["valid"]}))
            if can("admin"):
                all_dbs, db_usage = influx.databases(), influx.usage()
        except influx.InfluxError as exc:
            db_error = str(exc)
        try:
            skipped = influx.listener_report(name)
        except projects.ProjectError:
            skipped = []
        ctx.update(targets=targets, db_status=db_status, db_error=db_error, all_dbs=all_dbs, db_usage=db_usage,
                   skipped=skipped)
    elif tab == "settings":
        from . import team
        ctx.update(ps=settings.project(name), crit=rpt.load_defaults(name), crit_info=team.profile_info(name),
                   ps_info=team.profile_info(name, "project_settings"))
    elif tab == "quality":
        from . import quality
        res = quality.review_project(projects.project_dir(name))
        ctx.update(quality=res, q_avg=round(sum(r["score"] for r in res) / len(res)) if res else None)
    if tab == "results":
        ctx.update(baselines=cmp.baselines(name), grafana_links=_grafana_links(name, ctx["results"]))
    if tab in ("tags", "scripts"):
        ctx.update(all_scripts=[s["path"] for s in projects.list_scripts(name) if s["path"].endswith(".jmx")])
    return render_template("project.html", **ctx)


def _grafana_links(name, results):
    """Deep link per execution: project dashboard + application + execution time window."""
    if not settings.get()["grafana"].get("url"):
        return {}
    apps = {}
    for t in projects.parse_tags(name):
        if t["exists"]:
            tg = influx.listener_targets(projects.project_dir(name) / t["script"],
                                         influx.parse_props(t.get("extra_args") or ""))
            if tg:
                apps[t["script"].rsplit("/", 1)[-1][:-4]] = tg[0]["application"]
    out = {}
    for r in results:
        start = _result_window(r["name"])
        script = rpt._script_name(r["name"])
        out[r["name"]] = settings.grafana_link(name, apps.get(script), start, int(r["mtime"] * 1000) + 15000)
    return out


def _safe_targets(name, all_rows=False):
    try:
        rows = influx.project_targets(name)
        return rows if all_rows else [t for t in rows if t["valid"]]
    except projects.ProjectError:
        return []


@app.post("/p/<name>/influx/databases")
@login_required("operator")
def influx_create_db(name):
    _project_or_404(name)
    f = request.form
    db, action = (f.get("db") or "").strip(), f.get("action", "create")
    try:
        if action == "create":
            influx.create_database(db)
            flash(f"InfluxDB database {db} is ready.", "ok")
        elif action in ("rename", "delete"):
            if not can("admin"):
                abort(403)
            if action == "rename":
                new = (f.get("new_db") or "").strip()
                n = influx.rename_database(db, new)
                flash(f"Database {db} renamed to {new} ({n:,} points copied, {db} deleted).", "ok")
            else:
                if (f.get("confirm") or "").strip() != db:
                    raise influx.InfluxError(f"Type the database name ({db}) to confirm the deletion")
                influx.drop_database(db)
                flash(f"Database {db} deleted with all its metrics.", "ok")
            app.logger.warning("influx %s %s by %s", action, db, g.user["username"])
        else:
            abort(400)
    except influx.InfluxError as exc:
        flash(str(exc), "error")
    return redirect(url_for("project", name=name, tab="monitor", _anchor="influx-dbs"))


@app.post("/p/<name>/tags")
@login_required("operator")
def add_tag(name):
    _project_or_404(name)
    projects.add_tag(name, request.form.get("tag", "").strip(), request.form.get("script", ""),
                     request.form.get("extra_args", ""), request.form.get("group", ""))
    flash(f"Tag '{request.form.get('tag')}' added to run_by_tag.sh (backup kept in instance/backups).", "ok")
    flash("It is only on this computer for now: use 'Share with the team' in the Tags tab so the others can run it.", "warn")
    return redirect(url_for("project", name=name, tab="tags"))


@app.post("/p/<name>/tags/share")
@login_required("operator")
def share_tags(name):
    """Commit and push the tags registered here, with their scripts and data files, so the whole team can run them."""
    from . import gitops, quality
    _project_or_404(name)
    back = redirect(url_for("project", name=name, tab="tags"))
    pending = gitops.unshared_tags(name)
    if not pending:
        flash("Every tag of this project is already shared.", "ok")
        return back
    paths = sorted({f for files in pending.values() for f in files})
    base = projects.project_dir(name)
    bad = [p for p in paths if p.endswith(".jmx") and quality.review_file(
        Config.REPO_ROOT / p, base, quality._tagged(base))["counts"]["error"]]
    if bad and not request.form.get("accept_quality"):
        flash(f"{len(bad)} script(s) have quality errors (see the Quality tab). Fix them, or share them as they are.", "warn")
        return redirect(url_for("project", name=name, tab="tags", share="anyway"))
    try:
        if gitops._git("status", "--porcelain=v1", "--", f"{name}/run_by_tag.sh").strip():
            paths.append(f"{name}/run_by_tag.sh")
        me = users.get(g.user["username"]) or {}
        changed = [p for p in paths if gitops._git("status", "--porcelain=v1", "--", p).strip()]
        if changed:
            sha = gitops.commit_and_push(changed, f"{projects.short_name(name)}: tags {', '.join(sorted(pending))}"[:200],
                                         g.user["username"], me.get("email", ""))
        else:   # committed before, the push never arrived
            sha = gitops.push()
        flash(f"Shared with the team ({sha}): {', '.join(sorted(pending))}.", "ok")
    except Exception as exc:  # noqa: BLE001 - GitError, timeouts
        flash(str(exc), "error")
    return back


@app.post("/p/<name>/tags/<tag>/delete")
@login_required("operator")
def delete_tag(name, tag):
    _project_or_404(name)
    projects.remove_tag(name, tag)
    flash(f"Tag '{tag}' removed.", "ok")
    return redirect(url_for("project", name=name, tab="tags"))


@app.post("/p/<name>/upload")
@login_required("operator")
@edits_repo   # all the files and their tag, or nothing
def upload(name):
    _project_or_404(name)
    kind = request.form.get("kind")
    files = request.files.getlist("files")
    if not files or not files[0].filename:
        raise projects.ProjectError("Choose at least one file")
    saved = []
    for storage in files:
        rel, warnings = projects.save_upload(name, kind, storage, request.form.get("subfolder", ""),
                                             overwrite=bool(request.form.get("overwrite")))
        saved.append(rel)
        for w in warnings:
            flash(f"{rel}: {w}", "warn")
        if kind == "script":
            from . import quality
            base = projects.project_dir(name)
            q = quality.review_file(base / rel, base, quality._tagged(base))
            errs = [f["title"] for f in q["findings"] if f["severity"] == "error"]
            flash(f"Quality {rel.rsplit('/', 1)[-1]}: {q['score']}/100 ({q['grade']})"
                  + (f" · errors: {'; '.join(errs[:3])}" if errs else "") + " — details in the Quality tab.",
                  "error" if errs else ("warn" if q["counts"]["warn"] else "ok"))
    tag = request.form.get("tag", "").strip()
    if kind == "script" and tag:
        if len(saved) != 1:
            flash("Tag not registered: provide a tag only when uploading a single script.", "warn")
        else:
            projects.add_tag(name, tag, saved[0], request.form.get("extra_args", ""), request.form.get("group", ""))
            flash(f"Tag '{tag}' registered for {saved[0]}.", "ok")
            flash("It is only on this computer for now: use 'Share with the team' in the Tags tab so the others can run it.", "warn")
    flash(f"Uploaded: {', '.join(saved)}", "ok")
    return redirect(url_for("project", name=name, tab="scripts" if kind == "script" else "data"))


@app.post("/p/<name>/files/delete")
@login_required("operator")
def delete_file(name):
    _project_or_404(name)
    rel = request.form.get("path", "")
    projects.remove_file(name, rel)
    flash(f"{rel} moved to the web app trash (instance/trash).", "ok")
    return redirect(request.referrer or url_for("project", name=name))


@app.post("/p/<name>/folders")
@login_required("operator")
def folder_action(name):
    _project_or_404(name)
    f, action = request.form, request.form.get("action")
    back = url_for("project", name=name, tab="scripts")
    try:
        if action == "create":
            flash(f"Folder tests/{projects.create_folder(name, f.get('path'))} created.", "ok")
        elif action == "rename":
            new, moved = projects.rename_folder(name, f.get("path"), f.get("new_path"))
            flash(f"Folder renamed to tests/{new}." + (f" Tags updated: {', '.join(moved)}." if moved else ""), "ok")
        elif action == "clone":
            new = projects.clone_folder(name, f.get("path"), f.get("new_path"), bool(f.get("with_files")))
            flash(f"Folder cloned as tests/{new}" + (" with its files." if f.get("with_files") else " (folders only)."), "ok")
        elif action == "delete":
            flash(f"Folder tests/{projects.delete_folder(name, f.get('path'))} deleted.", "ok")
        else:
            abort(400)
    except projects.ProjectError as exc:
        flash(str(exc), "error")
    return redirect(back)


@app.get("/p/<name>/files/download")
@login_required()
def download_file(name):
    _project_or_404(name)
    f = projects.safe_path(name, request.args.get("path", ""))
    if not f.is_file():
        abort(404)
    return send_file(f, as_attachment=True)


@app.post("/p/<name>/run")
@login_required("operator")
def run(name):
    _project_or_404(name)
    try:
        extra = settings.parse_emails(request.form.get("extra_emails", ""))
    except ValueError as exc:
        raise projects.ProjectError(str(exc))
    chosen = request.form.getlist("slave") if settings.aws_mode() else None
    from . import loadplan
    load = loadplan.props_for(name, request.form.get("tag", ""), request.form.get("load_users"),
                              request.form.get("load_ramp"), request.form.get("load_duration"))
    meta = runner.start_tag_run(name, request.form.get("tag", ""), g.user["username"],
                                " ".join([request.form.get("props", "")] + load), bool(request.form.get("distributed")) or bool(chosen),
                                jira=request.form.get("jira", ""), notes=request.form.get("notes", ""),
                                extra_emails=extra, notify=bool(request.form.get("notify")),
                                auto_start=bool(request.form.get("auto_start")),
                                stop_after=bool(request.form.get("stop_after")), slaves=chosen,
                                auto_stop=bool(request.form.get("auto_stop")) if request.form.get("auto_stop_asked") else None)
    return redirect(url_for("run_detail", run_id=meta["id"]))


@app.get("/api/p/<name>/load")
@login_required()
def tag_load(name):
    """What load the script of a tag can be asked for (the run dialog)."""
    from . import loadplan
    _project_or_404(name)
    return jsonify(loadplan.of_tag(name, request.args.get("tag", "")))


@app.post("/p/<name>/load/prepare")
@login_required("operator")
def prepare_load(name):
    from . import loadplan
    _project_or_404(name)
    script = request.form.get("script", "")
    done = loadplan.prepare(name, script)
    flash(f"{script.rsplit('/', 1)[-1]} can now be asked for another load; without one it runs as before "
          f"({', '.join(f'{loadplan.NAMES[k]}={v}' for k, v in done.items())}).", "ok")
    flash("The script changed only on this computer: share it on the Git page so the others can use it.", "warn")
    return redirect(url_for("project", name=name, tab=request.form.get("tab") or "scripts"))


@app.post("/p/<name>/sync")
@login_required("operator")
def sync(name):
    _project_or_404(name)
    if settings.aws_mode():
        from . import remote_run
        meta = runner.start_op(f"Sync {name} to the servers", g.user["username"],
                               lambda log: remote_run.op_sync(log, force=False, project=name))
    else:
        meta = runner.start_sync(name, g.user["username"])
    return redirect(url_for("run_detail", run_id=meta["id"]))


# --------------------------------------------------------------------------- results
@app.get("/p/<name>/results/<run_name>/report/")
@app.get("/p/<name>/results/<run_name>/report/<path:filename>")
@login_required()
def report(name, run_name, filename="index.html"):
    _project_or_404(name)
    # not send_from_directory: it joins with "/", which a Windows \\?\ long path does not translate
    parts = filename.split("/")
    if safe_join("x", filename) is None or any(p in ("", ".", "..") for p in parts):
        abort(404)
    f = (projects.longpath(projects.result_dir(name, run_name)) / "html_report").joinpath(*parts)
    if not f.is_file():
        abort(404)
    return send_file(f)


@app.get("/p/<name>/results/<run_name>/download")
@login_required()
def download_result(name, run_name):
    _project_or_404(name)
    d = projects.result_dir(name, run_name)
    tar = d.parent / f"{run_name}.tar.gz"
    if tar.is_file():
        return send_file(tar, as_attachment=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(str(projects.longpath(d)), arcname=run_name)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{run_name}.tar.gz", mimetype="application/gzip")


@app.get("/p/<name>/compare")
@login_required()
def compare(name):
    _project_or_404(name)
    base = request.args.get("base") or None
    others = [r for r in request.args.getlist("r") if r][:5]
    if not base and not others:
        base, others = cmp.default_selection(name)
    elif not base and others:
        base, others = others[0], others[1:]
    try:
        thr = max(1.0, min(200.0, float(request.args.get("thr", 10))))
    except ValueError:
        thr = 10.0
    data = cmp.build(name, base, others, request.args.get("metric", "p95"), thr) if (base or others) else None
    if data and request.args.get("format") == "csv":
        return app.response_class(cmp.to_csv(data), mimetype="text/csv", headers={
            "Content-Disposition": f"attachment; filename=compare_{name}.csv"})
    return render_template("compare.html", name=name, data=data, baselines=cmp.baselines(name),
                           all_results=[r for r in projects.list_results(name) if r["has_report"]])


@app.post("/p/<name>/results/<run_name>/baseline")
@login_required("operator")
def set_baseline(name, run_name):
    _project_or_404(name)
    cmp.set_baseline(name, run_name)
    from . import team
    team.profile_changed(name, "baselines", g.user["username"])
    flash(f"{run_name} is now the baseline for its script (shared with the team).", "ok")
    return redirect(request.referrer or url_for("project", name=name, tab="results"))


def _result_window(run_name):
    """Run_DDMMYY_HHMMSS_<script> (or Ejecucion_…) -> (start_ms) in generator local time."""
    m = re.match(r"^" + projects.RESULT_PREFIX_RE + r"(\d{6})_(\d{6})_", run_name)
    if not m:
        return None
    return int(datetime.strptime(m.group(1) + m.group(2), "%d%m%y%H%M%S").timestamp() * 1000)


# --------------------------------------------------------------------------- runs
@app.get("/runs")
@login_required()
def runs():
    if request.args.get("scope") == "team":
        from . import team
        project, who = request.args.get("project") or None, request.args.get("who") or None
        rows = team.history(project=project, who=who)
        everyone = team.history()
        return render_template("runs.html", scope="team", team_rows=rows, team_state=team.state(),
                               team_projects=sorted({r["project"] for r in everyone if r.get("project")}),
                               team_people=sorted({r["email"] for r in everyone if r.get("email")}),
                               f_project=project or "", f_who=who or "")
    return render_template("runs.html", scope="mine", runs=runner.list_runs(limit=200))


@app.get("/runs/<run_id>")
@login_required()
def run_detail(run_id):
    meta = runner.get(run_id)
    if not meta:
        abort(404)
    targets = []
    if meta["kind"] == "test":
        try:
            targets = influx.listener_targets(projects.project_dir(meta["project"]) / meta["script"],
                                              influx.meta_props(meta))
        except projects.ProjectError:
            targets = []
    verdict = ""
    if meta["kind"] == "test" and meta.get("status") in ("finished", "stopped") and meta.get("result_dir"):
        try:
            from . import notify
            verdict = notify.run_summary(meta).get("verdict") or ""
        except Exception:  # noqa: BLE001 - the page renders without the verdict
            app.logger.exception("run verdict failed")
    shared_bug = None
    if meta["kind"] == "test" and not meta.get("jira_bug") and meta.get("result_dir"):
        from . import bugs
        shared_bug = bugs.bug_for(meta["project"], meta["result_dir"])   # filed from another computer
    from . import remote_run
    return render_template("run.html", run=meta, targets=targets, verdict=verdict, shared_bug=shared_bug,
                           guard_text=remote_run.guard_text)


@app.get("/api/runs/<run_id>/log")
@login_required()
def run_log(run_id):
    meta = runner.get(run_id)
    if not meta:
        return jsonify(error="not found"), 404
    text, offset = runner.read_log(run_id, int(request.args.get("offset", 0)))
    return jsonify(text=text, offset=offset, status=meta["status"], result_dir=meta.get("result_dir"),
                   started=meta.get("started"), ended=meta.get("ended"), guard=meta.get("guard_state"))


@app.get("/api/runs/<run_id>/health")
@login_required()
def run_health(run_id):
    """Last reading of each generator of a run of this computer, and what has lasted two readings."""
    from . import health
    if not runner.get(run_id):
        return jsonify(error="not found"), 404
    data = health.readings(run_id)
    return jsonify(every=health.EVERY, nodes=[dict(rows[-1], role=role, lasting=list(health.lasting(rows).values()),
                                                   cpu_max=max(r.get("cpu", 0) for r in rows))
                                              for role, rows in data.items() if rows])


@app.post("/runs/<run_id>/stop")
@login_required("operator")
def stop_run(run_id):
    flash(runner.stop(run_id, force=request.form.get("force") == "1"), "ok")
    return redirect(url_for("run_detail", run_id=run_id))


# --------------------------------------------------------------------------- live monitor
@app.get("/monitor")
@login_required()
def monitor():
    db, app_name = request.args.get("db", ""), request.args.get("app", "")
    start = request.args.get("from", type=int)
    end = request.args.get("to", type=int)
    rng = request.args.get("range", type=int)  # a "Window" choice: live view of the last N seconds
    run_name = request.args.get("result")
    if run_name and not start:
        start = _result_window(run_name)
    try:
        dbs = influx.databases()
        err = None
    except Exception as exc:  # noqa: BLE001 - always render the page, show why Influx failed
        app.logger.exception("monitor: listing databases failed")
        dbs, err = [], str(exc)
    if db and db not in dbs and not err:
        err = f"Database {db} not found in InfluxDB"
    return render_template("monitor.html", dbs=dbs, db=db, app_name=app_name, start=start, end=end,
                           rng=rng, influx_error=err)


@app.get("/api/influx/apps")
@login_required()
def influx_apps():
    try:
        return jsonify(apps=influx.applications(request.args.get("db", "")))
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("influx apps failed")
        return jsonify(error=str(exc)), 502


@app.get("/api/influx/dashboard")
@login_required()
def influx_dashboard():
    now = int(time.time() * 1000)
    end = request.args.get("to", type=int) or now
    start = request.args.get("from", type=int) or (end - request.args.get("range", 900, type=int) * 1000)
    try:
        data = influx.dashboard(request.args.get("db", ""), request.args.get("app", ""), start, end,
                                request.args.get("measurement", "jmeter"))
    except influx.InfluxError as exc:
        return jsonify(error=str(exc)), 502
    except Exception as exc:  # noqa: BLE001 - never a bare 500: tell the user what broke
        app.logger.exception("influx dashboard failed")
        return jsonify(error=f"{type(exc).__name__}: {exc} (see Settings → InfluxDB diagnostics)"), 500
    data.update(start=start, end=end)
    return jsonify(data)


# --------------------------------------------------------------------------- confluence
@app.route("/account/confluence", methods=["GET", "POST"])
@login_required()
def confluence_settings():
    me = g.user["username"]
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "delete":
                confluence.delete_settings(me)
                flash("Confluence connection removed.", "ok")
            elif action == "test":
                client = confluence.Client.for_user(me)
                who = client.whoami()
                s = confluence.get_settings(me)
                msg = f"Connected as {who}."
                if s.get("space_key"):
                    msg += f" Space {s['space_key']}: {client.space(s['space_key']).get('name', 'ok')}."
                flash(msg, "ok")
            else:
                confluence.save_settings(me, request.form.get("base_url"), request.form.get("auth_type"),
                                         request.form.get("account"), request.form.get("token"),
                                         request.form.get("space_key"), request.form.get("parent_id"))
                flash("Confluence connection saved. Use 'Test connection' to verify it.", "ok")
        except confluence.ConfluenceError as exc:
            flash(str(exc), "error")
        return redirect(url_for("confluence_settings"))
    from . import atlassian
    return render_template("confluence_settings.html", s=confluence.get_settings(me), atl=atlassian.get(me))


@app.route("/p/<name>/results/<run_name>/confluence", methods=["GET", "POST"])
@login_required()
def confluence_report(name, run_name):
    _project_or_404(name)
    me = g.user["username"]
    try:
        data = rpt.gather(name, run_name)
    except rpt.ReportError as exc:
        flash(str(exc), "error")
        return redirect(url_for("project", name=name, tab="results"))
    settings = confluence.get_settings(me)
    fields = rpt.initial_fields(name, run_name, data, settings)
    published = rpt.history(name).get(run_name)
    action = request.form.get("action") if request.method == "POST" else None
    if action:
        fields = {k: request.form.get(k, "") for k in list(fields) + ["page_mode"]}
    if action == "regen":
        fields.update(rpt.drafts(name, run_name, data, fields))
        flash("Texts regenerated from the current values and criteria.", "ok")
    elif action in ("preview", "publish"):
        now_status = rpt.evaluate(fields, data["totals"], (data.get("meta") or {}).get("auto_stop") or "")[0] or "SIN CRITERIOS"
        if fields.get("status") == "auto" and fields.get("draft_status") and fields["draft_status"] != now_status:
            flash(f"The texts were drafted for status {fields['draft_status']} but the criteria now give "
                  f"{now_status}. Use 'Regenerar textos' or review the narrative before publishing.", "warn")
        try:
            images = rpt.decode_images(request.form)
            attachments = rpt.build_attachments(name, run_name, data, fields)
            if action == "preview":
                ctx = rpt.context(name, run_name, data, fields, images, attachments, preview=True)
                body = Markup(render_template("report/storage.xml", **ctx))
                return render_template("report/preview.html", f=fields, body=body)
            if not can("operator"):
                abort(403)
            ctx = rpt.context(name, run_name, data, fields, images, attachments, preview=False)
            storage = render_template("report/storage.xml", **ctx)
            url = rpt.publish(name, run_name, me, data, fields, images, storage, attachments)
            flash(Markup('Published to Confluence: <a href="{0}" target="_blank" rel="noopener">{0}</a>').format(url), "ok")
            return redirect(url_for("confluence_report", name=name, run_name=run_name))
        except (rpt.ReportError, confluence.ConfluenceError) as exc:
            flash(str(exc), "error")
    auto_status, _ = rpt.evaluate(fields, data["totals"], (data.get("meta") or {}).get("auto_stop") or "")
    return render_template("report_form.html", name=name, run_name=run_name, d=data, f=fields,
                           settings=settings, published=published, auto_status=auto_status,
                           image_names=rpt.IMAGE_NAMES, max_mb=rpt.MAX_ATTACH_MB)


# --------------------------------------------------------------------------- admin
@app.route("/admin/users", methods=["GET", "POST"])
@login_required("admin")
def admin_users():
    if request.method == "POST":
        action = request.form.get("action")
        username = request.form.get("username", "").strip()
        try:
            if action == "create":
                users.create(username, request.form.get("password", ""), request.form.get("role", "viewer"))
                flash(f"User {username} created.", "ok")
            elif action == "role":
                users.set_role(username, request.form.get("role", ""))
                flash(f"Role of {username} updated.", "ok")
            elif action == "password":
                users.set_password(username, request.form.get("password", ""))
                flash(f"Password of {username} reset.", "ok")
            elif action == "reset_2fa":
                users.clear_totp(username)
                flash(f"2FA of {username} removed; they can enrol again from their account.", "ok")
            elif action == "delete":
                if username == g.user["username"]:
                    raise ValueError("You cannot delete yourself")
                users.delete(username)
                flash(f"User {username} deleted.", "ok")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin_users"))
    return render_template("users.html", users=users.list_users(), roles=users.ROLES)


# Feature routes (settings, schedules, git/Bitbucket, shift-left, e-mail, API) live in routes_extra.py
from . import routes_extra  # noqa: E402,F401
from . import routes_remote  # noqa: E402,F401
from . import routes_dashboard  # noqa: E402,F401
from . import routes_watch  # noqa: E402,F401

version.prime()
