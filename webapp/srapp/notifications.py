"""In-app notifications (the bell in the header).

Sources, checked in the background while the app runs:
  team_run  a test launched by another engineer is running on the Master (and when it ends); read from the
            Master's slots through SSM every 90 s, only while the Master is up
  repo      the scripts repository of this computer is behind Bitbucket (origin) or has commits not pushed;
            origin is fetched every 30 min

Texts are stored in English and translated when shown (i18n message patterns). Each user chooses which kinds
they get (Account → Notifications); read state is per user.
"""
import json
import threading
import time
import uuid

from .config import Config

KINDS = {"team_run": "Tests launched by other engineers", "repo": "Scripts repository not up to date",
         "watch": "Requests to monitor a teammate's test",
         "reservation": "Your reservation of the Master was freed or is not valid"}
MAX_ITEMS = 150
TEAM_EVERY = 90
REPO_EVERY = 30 * 60
_lock = threading.Lock()
_thread = None
_state = {"active": None, "repo_at": 0.0, "live": [], "live_at": 0.0, "seen_at": 0.0}
LIVE_MAX = 25            # seconds a page may show the last look at the Master before asking for a new one
LIVE_STALE = 180         # seconds without reaching the Master after which its last list is no longer shown
_team_lock = threading.Lock()


def _path():
    return Config.INSTANCE_DIR / "notifications.json"


def _load():
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": []}


def _save(data):
    _path().parent.mkdir(parents=True, exist_ok=True)
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_path())


def add(kind, key, title, body="", url="", level="info"):
    """Store a notification once per key; returns it (None when the key was already notified)."""
    with _lock:
        data = _load()
        if any(i.get("key") == key for i in data["items"]):
            return None
        item = {"id": uuid.uuid4().hex[:12], "kind": kind, "key": key, "title": title, "body": body, "url": url,
                "level": level, "created": time.time(), "read_by": []}
        data["items"] = ([item] + data["items"])[:MAX_ITEMS]
        _save(data)
        return item


def prefs(username):
    from . import users
    p = (users.get(username) or {}).get("notify") or {}
    return {**{k: True for k in KINDS}, "desktop": False, **p}


def for_user(username, limit=30):
    p = prefs(username)
    items = [i for i in _load()["items"] if p.get(i["kind"], True)]
    unread = sum(1 for i in items if username not in i.get("read_by", []))
    return items[:limit], unread


def mark_read(username, ids=None):
    with _lock:
        data = _load()
        for i in data["items"]:
            if (ids is None or i["id"] in ids) and username not in i["read_by"]:
                i["read_by"].append(username)
        _save(data)


# --------------------------------------------------------------------------- sources
def live_runs():
    """Tests on the Master right now, from the last look (never waits for AWS: pages call this). A look older than
    LIVE_MAX starts a new one in the background. When the Master cannot be reached (AWS session expired) the list is
    dropped after LIVE_STALE: those tests may have ended. `at` is the last successful look. {at, runs: [{run, user, tag, project, distributed, here}]}"""
    from . import settings
    if not settings.aws_mode():
        return {"at": 0, "runs": []}
    if time.time() - _state["live_at"] > LIVE_MAX and not _team_lock.locked():
        threading.Thread(target=_look, daemon=True, name="team-live").start()
    fresh = time.time() - _state["seen_at"] < LIVE_STALE
    return {"at": _state["seen_at"], "runs": _state["live"] if fresh else []}


def _look():
    try:
        check_team_runs()
    except Exception as exc:  # noqa: BLE001 - no AWS session, Master booting...
        _state["live_at"] = time.time()   # do not hammer AWS: try again after LIVE_MAX
        print(f"[notifications/live] {exc}", flush=True)


def check_team_runs():
    """New / finished tests of other engineers on the Master."""
    with _team_lock:
        _check_team_runs()


def _check_team_runs():
    from . import aws, remote_run, runner, settings
    if not settings.aws_mode():
        return
    master = aws.cfg().get("master")
    if not master:
        return
    inst = next((i for i in aws.instances(max_age=60) if i["id"] == master), None)
    if not inst or inst["state"] != "running" or not inst["ssm"]:
        _state.update(active={}, live=[], live_at=time.time(), seen_at=time.time())
        return
    slots = [dict(a, here=bool(runner.get(a["run"]))) for a in remote_run.master_active()]
    _state.update(live=slots, live_at=time.time(), seen_at=time.time())
    current = {a["run"]: a for a in slots if not a["here"]}   # not launched here
    before = _state["active"] or {}
    for run, a in current.items():
        if run not in before:   # notified once per run (the key), also for runs found right after start-up
            add("team_run", f"run:{run}",
                f"{a['user']} started {a['tag']} on {a['project'] or '?'}"
                + (" using the Slaves" if a["distributed"] else ""),
                "A test of another engineer is running on the Master.", f"/watch/{run}")
    for run, a in before.items():
        if run not in current:
            add("team_run", f"end:{run}", f"{a['user']}'s test {a['tag']} on {a['project'] or '?'} ended",
                "The Master has a free slot again.", "/runs?scope=team")
    _state["active"] = current
    if current:
        try:
            from . import team
            for w in team._fetch_remote(list(current), folder="watch"):
                run = w.get("run") or w.get("id")
                a = current.get(run)
                if not a:
                    continue
                add("watch", f"watch:{run}",
                    f"{w.get('by') or a['user']} asks you to monitor {a['tag']} on {a['project'] or '?'}",
                    (w.get("note") or "").strip()
                    or "Open the live console, InfluxDB and New Relic of the test.", f"/watch/{run}", "warn")
        except Exception:  # noqa: BLE001 - watch requests are optional; never break the team check
            pass


def check_repo():
    """Behind origin (Bitbucket) or with local commits not pushed."""
    from . import gitops
    try:
        br = gitops.branch()
        if not br or br == "HEAD":
            return
        gitops._git("fetch", "--quiet", "origin", br, timeout=90)
        remote = gitops.head_sha(f"origin/{br}")
        behind, ahead = map(int, gitops._git("rev-list", "--left-right", "--count", f"origin/{br}...HEAD").split())
    except Exception:  # noqa: BLE001 - offline, no remote, no git: nothing to say
        return
    if behind:
        add("repo", f"behind:{remote}",
            f"The scripts repository is {behind} commit(s) behind Bitbucket (origin/{br})",
            "Pull on the Git page to get the team's latest scripts and tags before running or committing.", "/git",
            "warn")
    if ahead:
        local = gitops.head_sha()
        add("repo", f"ahead:{local}", f"{ahead} commit(s) of this computer are not pushed to Bitbucket",
            "Push them on the Git page so the team and the servers get them.", "/git", "warn")


def tick():
    now = time.time()
    try:
        check_team_runs()
    except Exception as exc:  # noqa: BLE001
        print(f"[notifications/team] {exc}", flush=True)
    if now - _state["repo_at"] > REPO_EVERY:
        _state["repo_at"] = now
        try:
            check_repo()
        except Exception as exc:  # noqa: BLE001
            print(f"[notifications/repo] {exc}", flush=True)


def start_background():
    global _thread
    if _thread and _thread.is_alive():
        return

    def loop():
        time.sleep(15)
        while True:
            tick()
            time.sleep(TEAM_EVERY)

    _thread = threading.Thread(target=loop, name="notifications", daemon=True)
    _thread.start()
