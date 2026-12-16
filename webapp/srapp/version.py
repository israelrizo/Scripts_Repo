"""Which version of the Control Center this computer runs, and whether a newer one is on origin.

The app lives in the scripts repository, so its version is the last commit that changed webapp/:
  running   the commit loaded when the app started (what is actually executing)
  installed the commit in the checkout now (differs after a pull until the app restarts)
  behind    commits on origin/<branch> that change webapp/ and are not here yet (origin is fetched in the
            background every few hours, never while answering a page)
"""
import subprocess
import threading
import time

from . import gitops

FETCH_EVERY = 3 * 3600
CACHE_S = 60
_lock = threading.Lock()
_state = {"at": 0.0, "info": None, "fetched": 0.0, "fetching": False}


def _webapp_commit(ref="HEAD"):
    out = gitops._git("log", "-1", "--format=%h|%cs|%ct", ref, "--", "webapp", timeout=15).strip()
    if not out:
        return None
    sha, day, ts = out.split("|")
    return {"sha": sha, "date": day, "ts": int(ts)}


def _read():
    try:
        cur = _webapp_commit()
    except (gitops.GitError, OSError, subprocess.TimeoutExpired, ValueError):
        return {"available": False}
    if not cur:
        return {"available": False}
    info = {"available": True, **cur, "branch": "", "behind": 0, "dirty": False}
    try:
        info["branch"] = gitops.branch()
        dirty = gitops._git("status", "--porcelain=v1", "--untracked-files=no", "--", "webapp/srapp", "webapp/run.py",
                            "webapp/requirements.txt", timeout=15)
        info["dirty"] = bool(dirty.strip())
        if info["branch"] and info["branch"] != "HEAD":
            n = gitops._git("rev-list", "--count", f"HEAD..origin/{info['branch']}", "--", "webapp", timeout=15,
                            check=False).strip()
            info["behind"] = int(n) if n.isdigit() else 0
    except (gitops.GitError, OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return info


RUNNING = None


def _fetch(branch):
    try:
        gitops._git("fetch", "--quiet", "origin", branch, timeout=90)
    except (gitops.GitError, OSError, subprocess.TimeoutExpired):
        pass
    finally:
        with _lock:
            _state.update(fetching=False, fetched=time.time(), at=0.0)


def info():
    """{available, sha, date, branch, behind, dirty, running, restart} — cached; may start a background fetch."""
    global RUNNING
    with _lock:
        if _state["info"] is not None and time.time() - _state["at"] < CACHE_S:
            return _state["info"]
    data = _read()
    if data.get("available"):
        if RUNNING is None:
            RUNNING = {"sha": data["sha"], "date": data["date"]}
        data["running"] = RUNNING
        data["restart"] = RUNNING["sha"] != data["sha"]
    with _lock:
        _state.update(at=time.time(), info=data)
        due = time.time() - _state["fetched"] > FETCH_EVERY and not _state["fetching"]
        if due and data.get("branch") and data["branch"] != "HEAD":
            _state["fetching"] = True
            threading.Thread(target=_fetch, args=(data["branch"],), daemon=True, name="version-fetch").start()
    return data


def refresh():
    """Read the version again on the next page (after a pull)."""
    with _lock:
        _state["at"] = 0.0


def prime():
    """Record the running version at start-up (before anyone pulls)."""
    try:
        info()
    except Exception:  # noqa: BLE001 - the version is informative only
        pass
