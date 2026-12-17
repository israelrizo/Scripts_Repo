"""Reservations of the load generators: who has the Master (or only its Slaves) for a while.

Each installation writes one file on the Master, .jmcc/reservations/<install id>.json, and reads everybody's, like the
schedules (team.py). What one engineer frees for another goes in .jmcc/reservations/released.d/<id>, so nobody writes
in the file of somebody else. A reservation counts for the team once it is on the Master: `since` is that moment, and
between two that clash the first one to get there wins. `since` is read from the clock of the Master: those of the
computers may differ. With the Master off it waits here (`since` empty).

A reservation stops the tests of the others from STARTING, at launch. It never stops one that is already running.
"""
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from . import aws, settings, team

ID_RE = re.compile(r"^[0-9a-f]{12}$")
SCOPES = ("master", "slaves")
MAX_HOURS, MAX_DAYS, MAX_OPEN = 24, 60, 20
KEEP = 86400                 # a finished one is still listed for a day
SOON = 1800                  # the servers are not stopped this many seconds before a reservation of somebody else
_lock = threading.RLock()    # this process is the only one that writes the files of this computer


class ReservationError(ValueError):
    pass


# --------------------------------------------------------------------------- storage
def _mine():
    return team._load("my_reservations.json", {"items": [], "free": {}})


def _cache():
    return team._load("reservations.json", {"at": 0, "others": [], "released": {}})


def _clean(inst):
    """The reservations in the file of one installation: it comes from another computer, so nothing is taken for granted."""
    out = []
    for i in inst.get("items") or []:
        try:
            item = {"id": str(i["id"]), "scope": i["scope"], "from": float(i["from"]), "to": float(i["to"]),
                    "since": float(i["since"]), "note": str(i.get("note") or "")[:200], "by": str(inst.get("by") or inst.get("host") or "unknown")[:120],
                    "host": str(inst.get("host") or "")[:80], "install": inst["id"], "lost": str(i.get("lost") or "")[:120]}
        except (KeyError, TypeError, ValueError):
            continue
        if ID_RE.match(item["id"]) and item["scope"] in SCOPES and 0 < item["to"] - item["from"] <= MAX_HOURS * 3600 + 60:
            out.append(item)
    return out


def _clash(a, b):
    """They share some time: the Master includes the Slaves, so any two at the same time get in each other's way."""
    return a["from"] < b["to"] and b["from"] < a["to"]


def _same_owner(a, b):
    return a["install"] == b["install"] or bool(a["by"]) and "@" in a["by"] and a["by"].lower() == b["by"].lower()


def everything():
    """Reservations known here, by start: each with mine, state (pending | lost | released | ok) and, if any, other."""
    mine, cache = _mine(), _cache()
    me = {"install": team.install_id(), "by": team._me() or team._host(), "host": team._host()}
    items = [dict(i, **me) for i in mine["items"]] + [dict(i) for i in cache["others"]]
    released = {**cache["released"], **mine["free"]}
    for i in items:
        i["mine"] = _same_owner(i, me)
        i["other"] = ""
        if i["id"] in released:
            i["state"], i["other"] = "released", released[i["id"]]
        elif i.get("lost"):      # its owner was told: it stays so, even if the one that won is freed later
            i["state"], i["other"] = "lost", i["lost"]
        else:
            i["state"] = "ok" if i.get("since") else "pending"
    solid = sorted((i for i in items if i["state"] == "ok"), key=lambda i: (i["since"], i["id"]))
    held = []
    for i in solid:
        first = next((h for h in held if _clash(h, i) and not _same_owner(h, i)), None)
        if first:
            i["state"], i["other"] = "lost", first["by"]
        else:
            held.append(i)
    return sorted((i for i in items if i["to"] > time.time() - KEEP), key=lambda i: (i["from"], i["id"]))


# --------------------------------------------------------------------------- sync with the Master
def _folder():
    return f"{team._jdir()}/reservations"


def _pull():
    """Bring everybody's reservations. Returns the time on the Master, always after those already there: its clock gives
    whole seconds, and one sent in the same second as another must not win over it."""
    d = team.q(_folder())
    rc, out, err = aws.run(aws.cfg()["master"],
                           "echo \"@@T@@ $(date +%s)\"\n"
                           f"cd {d} 2>/dev/null || {{ echo @@DONE@@; exit 0; }}\n"
                           "find released.d -type f -mtime +70 -delete 2>/dev/null\n"
                           "for f in *.json; do [ -f \"$f\" ] && echo \"@@S@@ ${f%.json}\"; done\n"
                           "for f in released.d/*; do [ -f \"$f\" ] && echo \"@@X@@ ${f#released.d/} $(head -c 120 \"$f\")\"; done\n"
                           "echo @@DONE@@", timeout=40)
    if "@@DONE@@" not in out:
        raise team.TeamError(f"could not read the reservations: {(err or out).strip()[-200:]}")
    names = [n for n in re.findall(r"@@S@@ (\S+)", out) if team.INSTALL_RE.match(n) and n != team.install_id()]
    recs = []
    for n in range(0, len(names), team.BATCH):
        recs += team._fetch_remote(names[n:n + team.BATCH], "reservations", team.INSTALL_RE)
    others = [i for r in recs for i in _clean(r)]
    team._store("reservations.json", {"at": time.time(), "others": others,
                                      "released": {i: w.strip() for i, w in re.findall(r"@@X@@ ([0-9a-f]{12})(.*)", out)}})
    t = re.search(r"@@T@@ (\d+)", out)
    at = float(t.group(1)) if t else time.time()
    return max([at] + [i["since"] + .001 for i in others if i["since"] < at + 1])


def _push(items, at):
    """Publish my reservations; the ones that get there for the first time count from `at` (time on the Master)."""
    now = time.time()
    sent = [dict(i, since=i.get("since") or at) for i in items if i["to"] > now - KEEP]
    team._write_remote(f"{_folder()}/{team.install_id()}.json",
                       {"id": team.install_id(), "by": team._me(), "host": team._host(), "updated": now, "items": sent})
    return sent


def refresh(max_age=0):
    """Bring the reservations of the Master, and send what is waiting here. False when it is off. Raises AwsError or
    TeamError when it does not answer."""
    with _lock:
        if time.time() - _cache()["at"] < max_age and not waiting():
            return True
        if not settings.aws_mode() or not team.master_ready()[0]:
            return False
        at = _pull()
        mine = _mine()
        if mine["free"]:
            free, d = mine["free"], team.q(_folder() + "/released.d")
            lines = "\n".join(f"printf %s {team.q(who)} > {d}/{i}" for i, who in free.items() if ID_RE.match(i))
            rc, out, err = aws.run(aws.cfg()["master"], f"umask 022; mkdir -p {d} && chmod 755 {d}\n{lines}\necho @@OK@@", timeout=40)
            if "@@OK@@" not in out:
                raise team.TeamError("could not free the reservation on the Master")
            cache = _cache()
            cache["released"].update(free)
            team._store("reservations.json", cache)
            mine["free"] = {}
            team._store("my_reservations.json", mine)
        if mine.get("dirty"):
            mine["items"] = _push(mine["items"], at)
            mine.pop("dirty")
            team._store("my_reservations.json", mine)
            _pull()      # somebody may have published at the same moment
        if _tell_owner():
            mine = _mine()
            mine["items"] = _push(mine["items"], at)
            mine.pop("dirty", None)
            team._store("my_reservations.json", mine)
        return True


def _tell_owner():
    """A notification (once) when a reservation of this computer stopped being valid and its owner did not do it. One that
    lost is written down as lost, so it does not come back by itself. True when there is something new to publish."""
    from . import notifications
    mine = _mine()
    ids, new = {i["id"]: i for i in mine["items"]}, False
    for i in everything():
        if i["id"] in ids and i["to"] > time.time() and i["state"] in ("released", "lost"):
            what = f"{i['other']} freed your reservation" if i["state"] == "released" else f"Your reservation is not valid: {i['other']} reserved first"
            notifications.add("reservation", f"reservation:{i['id']}:{i['state']}", what, when(i), "/servers#reservations", "warn")
            if i["state"] == "lost" and not ids[i["id"]].get("lost"):
                ids[i["id"]]["lost"], new = i["other"] or "?", True
    if new:
        mine["dirty"] = True
        team._store("my_reservations.json", mine)
    return new


def refresh_quietly(max_age=0):
    """refresh() for the places that can go on with what was known before. Returns the problem, or ''."""
    try:
        return "" if refresh(max_age) else "the Master is off"
    except (aws.AwsError, team.TeamError, OSError, ValueError) as exc:   # OSError: Windows refuses to replace a file in use
        return str(exc)


def waiting():
    mine = _mine()
    return bool(mine.get("dirty") or mine["free"])


_tried = {"at": 0}


def tick():
    """Called by the scheduler thread: send what was reserved with the servers off as soon as they are on, and see from
    time to time whether a reservation made here is still valid."""
    now = time.time()
    every = 120 if waiting() else 600 if any(i["to"] > now for i in _mine()["items"]) else 0
    if every and settings.aws_mode() and now - _tried["at"] > every:
        _tried["at"] = time.time()
        refresh_quietly()


# --------------------------------------------------------------------------- actions
def window(date, start, end):
    """(from, to) in epoch seconds of 'YYYY-MM-DD', 'HH:MM', 'HH:MM' in the time zone of the app. An end before the
    start is the next day."""
    from . import scheduler
    z = scheduler.now().tzinfo
    try:
        a = datetime.strptime(f"{date} {start}", "%Y-%m-%d %H:%M").replace(tzinfo=z)
        b = datetime.strptime(f"{date} {end}", "%Y-%m-%d %H:%M").replace(tzinfo=z)
    except (TypeError, ValueError):
        raise ReservationError("Write the date and both times")
    if a == b:
        raise ReservationError("The start and the end are the same time")
    if b < a:
        b += timedelta(days=1)
    return a.timestamp(), b.timestamp()


def create(start, end, scope="master", note=""):
    """Returns (item, shared): shared is False when the Master is off and the team cannot see it yet."""
    now = time.time()
    if scope not in SCOPES:
        raise ReservationError("Choose what to reserve")
    if end <= now:
        raise ReservationError("That time has already passed")
    if end - start > MAX_HOURS * 3600 + 60:
        raise ReservationError(f"A reservation lasts {MAX_HOURS} hours at most")
    if start > now + MAX_DAYS * 86400:
        raise ReservationError(f"Reserve at most {MAX_DAYS} days ahead")
    note = re.sub(r"\s+", " ", note or "").strip()[:200]
    with _lock:
        on = refresh()
        item = {"id": uuid.uuid4().hex[:12], "scope": scope, "from": start, "to": end, "note": note, "since": None}
        known = everything()
        taken = next((i for i in known if not i["mine"] and i["state"] == "ok" and _clash(i, item)), None)
        if taken:
            raise ReservationError(f"{taken['by']} already reserved {NAMES[taken['scope']]}: {when(taken)}")
        if any(i["mine"] and i["state"] in ("ok", "pending") and _clash(i, item) for i in known):
            raise ReservationError("You already have a reservation at that time")
        mine = _mine()
        if sum(i["mine"] and i["state"] in ("ok", "pending") and i["to"] > now for i in known) >= MAX_OPEN:
            raise ReservationError(f"You already have {MAX_OPEN} reservations: free one first")
        mine["items"].append(item)
        mine["dirty"] = True
        team._store("my_reservations.json", mine)
        if on:
            try:
                refresh()
            except (aws.AwsError, team.TeamError):
                on = False
        saved = next((i for i in everything() if i["id"] == item["id"]), None)
        if saved and saved["state"] == "lost":
            _forget(item["id"])
            refresh_quietly()
            raise ReservationError(f"{saved['other']} reserved at the same moment and was first")
        return item, bool(on and saved and saved["state"] == "ok")


def _forget(rid):
    mine = _mine()
    mine["items"] = [i for i in mine["items"] if i["id"] != rid]
    mine["dirty"] = True
    team._store("my_reservations.json", mine)


def release(rid):
    """Free a reservation, mine or of somebody else (its owner sees who did it). Returns (item, shared)."""
    with _lock:
        item = next((i for i in everything() if i["id"] == rid), None)
        if not item:
            raise ReservationError("That reservation no longer exists")
        if any(i["id"] == rid for i in _mine()["items"]):
            _forget(rid)
        else:
            mine = _mine()
            mine["free"][rid] = re.sub(r"\s+", " ", team._me() or team._host())[:120]
            team._store("my_reservations.json", mine)
        return item, not refresh_quietly()


# --------------------------------------------------------------------------- questions
NAMES = {"master": "the Master", "slaves": "the Slaves"}


def when(item):
    from . import scheduler
    z = scheduler.now().tzinfo
    a, b = (datetime.fromtimestamp(item[k], z) for k in ("from", "to"))
    return f"{a:%d/%m/%Y %H:%M} – {b:%H:%M}" if a.date() == b.date() else f"{a:%d/%m/%Y %H:%M} – {b:%d/%m/%Y %H:%M}"


def _against(distributed, any_scope=False):
    return [i for i in everything() if not i["mine"] and i["state"] == "ok"
            and (i["scope"] == "master" or distributed or any_scope)]


def blocking(distributed, at=None, any_scope=False, margin=0):
    """The reservation of somebody else that forbids a test at this moment, or None."""
    at = at or time.time()
    return next((i for i in _against(distributed, any_scope) if i["from"] - margin <= at < i["to"]), None)


def upcoming(distributed, hours=24):
    """The next reservation of somebody else that a test started now could run into, or None."""
    now = time.time()
    return next((i for i in _against(distributed) if now < i["from"] < now + hours * 3600), None)


def refusal(item):
    return (f"{item['by']} reserved {NAMES[item['scope']]} ({when(item)})" + (f": {item['note']}" if item["note"] else "")
            + ". Wait, agree with them, or free it in Servers → Reservations")


def outlook(distributed, seconds):
    """What a test started now would find: {level, text} or None. seconds = how long it lasts, None when unknown."""
    now = blocking(distributed)
    if now:
        return {"level": "error", "text": refusal(now)}
    nxt = upcoming(distributed)
    if not nxt:
        return None
    who, left = f"{nxt['by']} reserved {NAMES[nxt['scope']]} ({when(nxt)})", nxt["from"] - time.time()
    if seconds is None:
        return {"level": "warn", "text": f"{who}. The app cannot know how long this script lasts: make sure it ends before"}
    if seconds + 120 > left:      # 2 min: copying the scripts and writing the report
        return {"level": "warn", "text": f"{who} and this test lasts about {max(1, round(seconds / 60))} min: it would still be running"}
    return None


def schedules_inside(start, end, scope):
    """Schedules of the others (as the team published them) that this reservation would stop: ['ana · LOGIN · 21:00']."""
    from . import scheduler
    out = []
    for t in team.team_schedules():
        if t.get("enabled") and t["by"] != team._me() and (scope == "master" or t.get("distributed")):
            if t.get("at"):
                slots = scheduler.slots_between(t, start, end, t.get("tz"))
            else:       # published by an older version: only its next run is known
                slots = [t["next_dt"]] if t["next_dt"] and start <= t["next_dt"].timestamp() < end else []
            out += [f"{t['by']} · {t['tag']} · {s:%d/%m %H:%M}" for s in slots]
    return out


def conflict(s):
    """Note for one of my schedules: its first run that falls inside a reservation of somebody else, or ''."""
    from . import scheduler
    if not s.get("enabled"):
        return ""
    for i in _against(s.get("distributed")):
        slots = scheduler.slots_between(s, max(i["from"], time.time()), i["to"])
        if slots:
            return f"It will not start on {slots[0]:%d/%m} at {slots[0]:%H:%M}: {i['by']} reserved {NAMES[i['scope']]}: {when(i)}"
    return ""
