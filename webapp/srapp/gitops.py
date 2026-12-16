"""Git sync of the scripts repository (Bitbucket remote) from the UI: status, pull, commit & push.

Uses the git credentials already configured on the Master for `origin` (SSH key or credential
helper). Commits are authored by the web user (name + profile e-mail) so history shows who changed what.
"""
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import Config
from .repolock import RepoBusy, hold

SAFE_PATH = re.compile(r"^[A-Za-z0-9_.\-/ ]+$")


class GitError(RuntimeError):
    pass


class PullLater(GitError):
    """The pull was refused for something that ends by itself (a test being copied, another pull): try again soon."""


_pull_lock = threading.Lock()


_fetch_lock = threading.Lock()


def _git(*args, timeout=60, check=True):
    """Run git in the clone. One fetch at a time: the app also fetches in the background (version, notifications) and
    two at once fail with "cannot lock ref". Another program can be fetching too (an editor): try again."""
    if "fetch" not in args[:3]:
        return _run_git(args, timeout, check)
    with _fetch_lock:
        for wait in (1, 3, None):
            try:
                return _run_git(args, timeout, check)
            except GitError as exc:
                if wait is None or "cannot lock ref" not in str(exc):
                    raise
                time.sleep(wait)


def _run_git(args, timeout, check):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", LC_ALL="C")
    if os.name != "nt":
        env["GIT_ASKPASS"] = "true"
    p = subprocess.run(["git", "-C", str(Config.REPO_ROOT), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, env=env,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and p.returncode != 0:
        raise GitError((p.stderr or p.stdout).strip()[:800] or f"git {args[0]} failed")
    return p.stdout


def available():
    try:
        _git("rev-parse", "--is-inside-work-tree", timeout=10)
        return True
    except (GitError, OSError, subprocess.TimeoutExpired):
        return False


def status(fetch=False):
    if fetch:
        try:
            _git("fetch", "--quiet", "origin", timeout=60)
        except (GitError, subprocess.TimeoutExpired) as exc:
            fetch_error = str(exc)
        else:
            fetch_error = None
    else:
        fetch_error = None
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    ahead = behind = None
    try:
        out = _git("rev-list", "--left-right", "--count", "@{u}...HEAD").split()
        behind, ahead = int(out[0]), int(out[1])
    except GitError:
        pass
    files = []
    for line in _git("status", "--porcelain=v1", "-uall").splitlines():
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        if IGNORED.search(path):
            continue
        files.append({"code": code.strip() or "?", "path": path,
                      "kind": {"M": "modified", "A": "added", "D": "deleted", "R": "renamed",
                               "??": "new"}.get(code.strip(), code.strip())})
    last = _git("log", "-1", "--format=%h · %an · %ar · %s").strip()
    remote = _git("remote", "get-url", "origin", check=False).strip()
    remote = re.sub(r"//[^@/]+@", "//", remote)  # never show embedded credentials
    return {"branch": branch, "ahead": ahead, "behind": behind, "files": files, "last": last,
            "remote": remote, "fetch_error": fetch_error}


def _merge_opts():
    """git -c options that merge run_by_tag.sh tag by tag (tagmerge.py) instead of line by line."""
    attrs = Config.INSTANCE_DIR / "git-attributes"
    attrs.parent.mkdir(parents=True, exist_ok=True)
    # eol=lf: the scripts run on Linux, also when this computer's git turns line ends into Windows ones
    attrs.write_text("*.sh text eol=lf\nJenkinsfile text eol=lf\nwebapp/bin/jmeter text eol=lf\n"
                     "run_by_tag.sh merge=jmcctags\n", encoding="utf-8")
    driver = f'"{Path(sys.executable).as_posix()}" "{(Path(__file__).parent / "tagmerge.py").as_posix()}" %O %A %B'
    return ["-c", f"core.attributesFile={attrs.as_posix()}", "-c", "merge.jmcctags.name=JMeter tags",
            "-c", f"merge.jmcctags.driver={driver}", "-c", "rerere.enabled=false"]


def _unmerged():
    return _git("diff", "--name-only", "--diff-filter=U", check=False).split("\n")[:-1]


def _busy_state():
    """A merge / rebase somebody left half done in this clone (by hand): never touch it."""
    d = Path(_git("rev-parse", "--absolute-git-dir").strip())
    return next((n for n in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD") if (d / n).exists()), None)


def pull():
    """Bring the team's latest scripts and tags, keeping what is only on this computer: commits not pushed are
    replayed on top and uncommitted edits are put back. run_by_tag.sh is merged tag by tag. All or nothing: on a real
    conflict the clone is left exactly as it was. A copy of the edits stays in refs/jmcc/backup.
    The download runs without the repository lock, so a slow network never blocks saving a tag."""
    with _pull_lock:
        br = branch()
        if br == "HEAD":
            raise GitError("The local repository is in detached HEAD; check out a branch first")
        _git("fetch", "--quiet", "origin", br, timeout=120)
        try:
            with hold():
                return _pull()
        except RepoBusy as exc:
            raise PullLater(str(exc))


def _pull():
    br = branch()
    if br == "HEAD":
        raise GitError("The local repository is in detached HEAD; check out a branch first")
    if _busy_state():
        raise GitError("There is an unfinished merge or rebase in this folder; finish or abort it with git first")
    up = f"origin/{br}"
    behind, ahead = map(int, _git("rev-list", "--left-right", "--count", f"{up}...HEAD").split())
    if not behind:
        return "Already up to date."
    from . import runner
    if any(r.get("status") == "starting" and r.get("kind") == "test" for r in runner.active_runs()):
        raise PullLater("A test is being copied to the servers right now; pull again in a minute")
    # new files here that the team also added (e.g. a script received by chat): git refuses to overwrite them
    same, differ, late = {}, [], {}
    names = lambda *a: {x for x in _git("-c", "core.quotepath=off", *a).split("\0") if x}   # noqa: E731
    for f in names("ls-files", "-z", "--others", "--exclude-standard") & names("diff", "-z", "--name-only", "HEAD", up):
        if not _in_ref(up, f):
            continue
        if _git("hash-object", "--", f).strip() == _git("rev-parse", f"{up}:{f}").strip():
            same[f] = (Config.REPO_ROOT / f).read_bytes()
        else:
            differ.append(f)
    if differ:
        raise GitError(f"The team shared a different version of {', '.join(sorted(differ)[:5])}. Rename or remove yours "
                       "(Scripts tab) and pull again. Nothing was changed on this computer.")
    start = head_sha()
    opts = _merge_opts()
    who = ["-c", "user.name=JMeter Control Center", "-c", "user.email=jmcc@localhost"]
    edits = _git(*who, "stash", "create").strip()   # tracked edits as a commit; the files are not touched
    if edits:
        _git("update-ref", "refs/jmcc/backup", edits)

    def set_aside():
        """Files another program (JMeter) saved while the pull was moving things: our own edits are already out of the
        way, so anything that differs from HEAD now is such a save. Kept to be written back at the end."""
        for f in names("diff", "-z", "--name-only", "HEAD"):
            path = Config.REPO_ROOT / f
            if path.is_file():
                late[f] = path.read_bytes()
                _git(*opts, "checkout", "--quiet", "HEAD", "--", f)

    def write_late():
        for f, data in late.items():
            (Config.REPO_ROOT / f).write_bytes(data)

    def restore():
        """Back to how the clone was. Returns what could not be put back (a file open in JMeter on Windows), or None."""
        problem = None
        for wait in (0, 1, 3):   # a program may hold a file only for a moment
            time.sleep(wait)
            try:
                if _busy_state():
                    _git("rebase", "--abort", check=False)
                _git(*opts, "reset", "--hard", "--quiet", start)
                if edits:
                    _git(*opts, "stash", "apply", "--quiet", "--index", edits)
                problem = None
                break
            except (GitError, OSError, subprocess.TimeoutExpired) as exc:
                problem = " ".join(str(exc).split())[-250:]
        for f, data in same.items():
            try:
                (Config.REPO_ROOT / f).parent.mkdir(parents=True, exist_ok=True)
                (Config.REPO_ROOT / f).write_bytes(data)
            except OSError as exc:
                problem = problem or str(exc)
        try:
            write_late()
        except OSError as exc:
            problem = problem or str(exc)
        return problem

    clean = not edits   # True while the working tree should be exactly a commit
    try:
        for f in same:
            (Config.REPO_ROOT / f).unlink()
        if edits:
            _git(*opts, "reset", "--hard", "--quiet", "HEAD")
            clean = True
        if ahead:
            _git(*opts, *who, "rebase", "--quiet", up, timeout=180)
        else:
            _git(*opts, "merge", "--ff-only", "--quiet", up, timeout=180)
        if edits:
            set_aside()
            clean = False
            _git(*opts, *who, "stash", "apply", "--quiet", edits, timeout=120)
            _git("reset", "--quiet")   # leave them as plain uncommitted edits
            write_late()
    except (GitError, OSError, subprocess.TimeoutExpired) as exc:
        files = _unmerged()
        if clean and not files and not _busy_state():
            try:
                set_aside()
            except (GitError, OSError, subprocess.TimeoutExpired):
                pass   # restoring the clone matters more
        problem = restore()
        if problem:
            cmd = f"1) git reset --hard {start[:12]}"   # one by one: Windows PowerShell does not know &&
            if edits:   # its own name: the next pull reuses refs/jmcc/backup
                rescue = f"refs/jmcc/rescue-{time.strftime('%Y%m%d-%H%M%S')}"
                _git("update-ref", rescue, edits, check=False)
                cmd += f"  2) git stash apply {rescue}"
            raise GitError("The pull failed and your files could not be put back as they were. Your changes are saved in "
                           f"git. Close JMeter and any program using the scripts, then run in the repository folder, one by one: {cmd}"
                           f" — Detail: {problem}")
        if files:
            raise GitError(f"You and a teammate changed the same thing in: {', '.join(files[:5])}. Nothing was changed "
                           "on this computer. To keep the team's version, undo your change (for a tag: remove it here) and "
                           f"pull again. Detail: {' '.join(str(exc).split())[-250:]}")
        raise GitError(f"Pull failed, nothing was changed on this computer: {exc}")
    msg = (f"Updated: {behind} commit(s) from the team" + (f", {ahead} of yours on top" if ahead else "")
           + (", your uncommitted changes kept" if edits else "") + ".")
    return msg + (f" {RESTART}" if _app_changed(start) else "")


RESTART = "This app was updated too: restart it when no test is running."


def _app_changed(since):
    """A pull that also brought code of this app: pages may fail until it restarts. Leaves a notification, because the
    pull may come from a scheduled test with nobody looking."""
    from . import notifications, version
    if not _git("diff", "--name-only", since, "HEAD", "--", "webapp/srapp", "webapp/run.py", "webapp/requirements.txt",
                check=False).strip():
        return False
    try:
        version.refresh()
        notifications.add("repo", f"restart:{head_sha()}", "JMeter Control Center was updated on this computer",
                          "Restart the app when no test is running: until then some pages may fail.", "/git", "warn")
    except Exception as exc:  # noqa: BLE001 - the pull itself worked: never report it as failed
        print(f"[gitops] restart notice not stored: {exc}", flush=True)
    return True


# --------------------------------------------------------------------------- tags and the files they need
def _show(ref, path):
    """Text of a file in a commit, or None."""
    try:
        return _git("show", f"{ref}:{path}", timeout=20)
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None


def _in_ref(ref, path):
    return bool(_git("ls-tree", "--name-only", ref, "--", path, check=False, timeout=20).strip())


def _tag_files(project, script):
    """The script of a tag and the project data files it reads (repository paths)."""
    from . import projects
    base = projects.project_dir(project)
    return [f"{project}/{script}"] + [f"{project}/{r}" for r in projects.data_refs(base / script) if (base / r).is_file()]


def unshared_tags(project):
    """Tags added, edited or removed on this computer that the team does not have as they are here:
    {tag: [files not on origin as they are here]}. Compares with the last fetched origin, no network."""
    from . import projects, tagmerge
    try:
        ref = f"origin/{branch()}"
        theirs = _show(ref, f"{project}/run_by_tag.sh")
        if theirs is None and not _git("rev-parse", "--verify", "--quiet", ref, check=False).strip():
            return {}
        differ = set(_git("-c", "core.quotepath=off", "diff", "--name-only", ref, "--", project, timeout=30).splitlines())
        differ |= set(_git("-c", "core.quotepath=off", "ls-files", "--others", "--exclude-standard", "--", project,
                           timeout=30).splitlines())
        remote = tagmerge.parse(theirs or "")[1]
        # what both sides started from: a teammate's edit not pulled yet is not a change of this computer
        fork = _git("merge-base", ref, "HEAD", check=False).strip()
        base = tagmerge.parse(_show(fork, f"{project}/run_by_tag.sh") or "")[1] if fork else {}
        local = tagmerge.parse((projects.project_dir(project) / "run_by_tag.sh").read_text(encoding="utf-8"))[1]
        behind = int(_git("rev-list", "--count", f"HEAD..{ref}", "--", project, timeout=20).strip() or 0)
    except (GitError, OSError, ValueError, tagmerge.Conflict, subprocess.TimeoutExpired):
        return {}
    out = {}
    if not differ:
        return out
    tags = {t["tag"]: t for t in projects.parse_tags(project)}
    body = lambda d, k: d[k]["body"] if k in d else None   # noqa: E731
    changed = {k for k in set(base) | set(local) if body(local, k) not in (body(base, k), body(remote, k))}
    out.update({k[0]: [] for k in changed if k not in local and k[0] not in tags})   # removed here
    data = any("/data/" in f for f in differ)   # reading every JMX is slow: only when some data file differs
    for key, b in local.items():
        t = tags.get(key[0])
        if not t or not t["exists"]:
            continue
        script = f"{project}/{t['script']}"
        files = [f for f in (_tag_files(project, t["script"]) if data or key in changed else [script]) if f in differ]
        if behind:   # origin moved on: only what was really changed here counts as ours
            files = [f for f in files if _git("diff", "--name-only", f"{ref}...HEAD", "--", f, check=False).strip()
                     or _git("status", "--porcelain=v1", "--", f, check=False).strip()]
        if key in changed or files:
            out[key[0]] = files
    return out


def incomplete_commit(paths):
    """What keeps the tags of a commit from working for the team. Two dicts: {tag: [files to commit too]} and
    {tag: script that is not on this computer}."""
    from . import projects, tagmerge
    chosen, out, lost = set(paths), {}, {}
    for p in paths:
        if not p.endswith("/run_by_tag.sh") or p.count("/") != 1:
            continue
        project = p.split("/")[0]
        try:
            before = tagmerge.parse(_show("HEAD", p) or "")[1]
            after = tagmerge.parse((Config.REPO_ROOT / p).read_text(encoding="utf-8"))[1]
        except (OSError, tagmerge.Conflict):
            continue
        for key, b in after.items():
            if key in before and before[key]["body"] == b["body"]:
                continue
            t = projects.get_tag(project, key[0])
            if not t:
                continue
            if not t["exists"]:
                lost[key[0]] = f"{project}/{t['script']}"
                continue
            need = [f for f in _tag_files(project, t["script"])
                    if f not in chosen and _git("status", "--porcelain=v1", "--", f, check=False).strip()]
            if need:
                out[key[0]] = need
    return out, lost


def project_behind(project):
    """Commits of the team that change this project and are not here (last fetched origin, no network)."""
    try:
        return int(_git("rev-list", "--count", f"HEAD..origin/{branch()}", "--", project, timeout=20).strip() or 0)
    except (GitError, OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def tag_on_origin(project, tag):
    """What the team's repository says about a tag that does not work here: None (not there) or
    {script, has_script, by}. Fetches origin."""
    from . import tagmerge
    br = branch()
    _git("fetch", "--quiet", "origin", br, timeout=60)
    ref, rel = f"origin/{br}", f"{project}/run_by_tag.sh"
    blocks = tagmerge.parse(_show(ref, rel) or "")[1]
    b = blocks.get((tag, 1))
    if not b:
        return None
    m = next((re.match(r'^\s*SCRIPT="([^"]*)"', x) for x in b["body"] if "SCRIPT=" in x), None)
    script = m.group(1) if m else ""
    by = _git("log", "-1", "--format=%an", f"-S{tag}", ref, "--", rel, check=False, timeout=30).strip()
    return {"script": script, "has_script": bool(script) and _in_ref(ref, f"{project}/{script}"), "by": by}


def commit_and_push(paths, message, author_name, author_email):
    message = (message or "").strip()
    if len(message) < 5:
        raise GitError("Write a commit message (min. 5 characters)")
    paths = [p for p in paths if p]
    if not paths:
        raise GitError("Select at least one file")
    for p in paths:
        if not SAFE_PATH.match(p) or p.startswith("/") or ".." in p.split("/") or p.startswith("webapp/instance"):
            raise GitError(f"Refusing path {p}")
    try:
        with hold():
            sha = _commit(paths, message, author_name, author_email)
    except RepoBusy as exc:
        raise GitError(str(exc))
    try:
        return push()
    except GitError as exc:
        raise GitError(f"Committed on this computer ({sha}) but not shared with the team yet: {exc}")


def _commit(paths, message, author_name, author_email):
    missing, lost = incomplete_commit(paths)
    if lost:
        raise GitError("The script of these tags is not on this computer: "
                       + "; ".join(f"{t} ({f})" for t, f in lost.items())
                       + ". Upload it to that folder (Scripts tab) or remove the tag (Tags tab), then commit again.")
    if missing:
        raise GitError("These tags would not work for the rest of the team, select their files too: "
                       + "; ".join(f"{t} needs {', '.join(f)}" for t, f in missing.items()))
    _git(*_merge_opts(), "add", "-A", "--", *paths)
    # keep shell scripts executable for the Linux servers, also when committed from Windows
    for p in paths:
        if p.endswith(".sh") and (Config.REPO_ROOT / p).is_file():
            _git("update-index", "--chmod=+x", "--", p, check=False)
    email = author_email or f"{author_name}@users.noreply.local"
    _git(*_merge_opts(), "-c", f"user.name={author_name}", "-c", f"user.email={email}",
         "commit", "-m", message, "--", *paths)
    return _git("rev-parse", "--short", "HEAD").strip()


def push():
    """Push the commits of this computer. When a teammate pushed first, put them on top of theirs and retry once."""
    try:
        try:
            _git("push", "origin", "HEAD", timeout=120)
        except GitError as exc:
            if not re.search(r"rejected|non-fast-forward|fetch first", str(exc)):
                raise
            pull()
            _git("push", "origin", "HEAD", timeout=120)
    except subprocess.TimeoutExpired:
        raise GitError("the push timed out")
    return _git("rev-parse", "--short", "HEAD").strip()


# --------------------------------------------------------------------------- centralized sync (AWS mode)
IGNORED = re.compile(r"(^|/)results/|^\.jmcc/|\.DS_Store$|^webapp/instance/")


def branch():
    return _git("rev-parse", "--abbrev-ref", "HEAD").strip()


def head_sha(ref="HEAD"):
    return _git("rev-parse", ref).strip()


def require_pushed(project=None):
    """The repository (origin) is the single source of truth for Master and Slaves.
    Returns (branch, sha) when this computer's clone is clean and identical to origin; raises GitError otherwise."""
    br = branch()
    if br == "HEAD":
        raise GitError("The local repository is in detached HEAD; check out a branch first")
    try:
        _git("fetch", "--quiet", "origin", br, timeout=60)
    except (GitError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Cannot reach the repository (origin): {exc}")
    dirty = []
    for line in _git("status", "--porcelain=v1", "-uall").splitlines():
        path = line[3:].split(" -> ")[-1].strip('"')
        if IGNORED.search(path):
            continue
        if project is None or path.startswith(project + "/") or path.startswith("webapp/bin/"):
            dirty.append(path)
    if dirty:
        shown = ", ".join(dirty[:4]) + (f" (+{len(dirty) - 4} more)" if len(dirty) > 4 else "")
        raise GitError(f"Uncommitted changes: {shown}. Commit & push them on the Git page so the servers get them.")
    try:
        behind, ahead = map(int, _git("rev-list", "--left-right", "--count", f"origin/{br}...HEAD").split())
    except GitError:
        raise GitError(f"Branch {br} does not exist on origin yet; push it first (Git page)")
    if ahead:
        raise GitError(f"{ahead} local commit(s) not pushed. Push them on the Git page so the servers get them.")
    if behind:
        raise GitError(f"This computer is {behind} commit(s) behind origin/{br}. Pull on the Git page first.")
    return br, head_sha()


def sync_hint(rc, output=""):
    """Explain a failed server_sync_script by its exit code (3 = folder, 4 = fetch, 5 = checkout/merge)."""
    low = (output or "").lower()
    if rc == 3:
        return "the scripts folder does not exist on the server (check Settings → AWS → scripts folder)"
    if rc == 4:
        if any(k in low for k in ("password", "username", "authentication", "permission denied", "403", "401")):
            return ("the server cannot log in to the repository: give the scripts owner on the server non-interactive "
                    "read access (repository access token or access key), see DEPLOYMENT.md §3")
        if any(k in low for k in ("could not resolve", "timed out", "unable to access", "connection")):
            return "the server cannot reach the repository host (DNS / outbound HTTPS or SSH from the VPC)"
        return "git fetch failed on the server (does the branch exist on origin and can the server read it?)"
    if rc == 5:
        return "the server clone has local changes or diverged; use Servers → Force sync (discards them)"
    return "unexpected error running git on the server"


def server_sync_script(remote_root, br, force=False):
    """Script run on Master/Slaves: bring the server clone to origin/<branch> and print the commit."""
    import shlex
    q = shlex.quote
    if force:
        update = f"git checkout -q -f {q(br)} 2>&1 && git reset -q --hard origin/{q(br)} 2>&1"
    else:
        update = (f"(git checkout -q {q(br)} 2>&1 || git checkout -q -b {q(br)} --track origin/{q(br)} 2>&1) && "
                  f"git merge -q --ff-only origin/{q(br)} 2>&1")
    return (f"cd {q(remote_root)} || exit 3\n"
            f"export GIT_TERMINAL_PROMPT=0\n"
            f"git fetch -q origin {q(br)} 2>&1 || exit 4\n"
            f"{update} || exit 5\n"
            f"echo \"@@SHA@@ $(git rev-parse HEAD)\"\n")
