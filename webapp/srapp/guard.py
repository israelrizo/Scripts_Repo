"""Stops a test that goes over its limits for too long. Runs ON THE MASTER, next to the test, so it works with the
engineer's computer asleep. remote_run._launch copies it there and starts it:  python3 guard.py '<json arguments>' <pid>

It reads the .jtl JMeter is writing (every request, also those of the Slaves), so the percentile is exact and does not
depend on InfluxDB. Every CHECK seconds it looks at the last WINDOW seconds; when every look of `sustain` seconds is
over the limit it asks JMeter for an orderly shutdown (the HTML report is still generated).
Only the standard library and no imports from the app: it must work as a plain script, Python 3.6+.
"""
import csv
import glob
import json
import os
import subprocess
import sys
import time
from collections import deque

CHECK = 10          # seconds between looks
WINDOW = 30         # seconds of requests in each look
MIN_SAMPLES = 20    # fewer requests than this in a look say nothing, unless FEW or more are all over the limit
FEW = 5
QUIET = 90          # at least this long without a finished request: Slaves may send theirs once a minute
FIELDS = ["timeStamp", "elapsed", "label", "responseCode", "responseMessage", "threadName", "dataType", "success"]


class Watch:
    """The rule, without files or clocks: feed() the requests, check() the last window."""

    def __init__(self, p95=None, err=None, sustain=60, grace=60):
        self.p95, self.err, self.sustain, self.grace = p95, err, sustain, grace
        self.rows = deque()                     # (end ms, elapsed, failed, is a transaction controller)
        self.first = self.newest = self.since = self.looked = None
        self.began = self.heard = None          # clock of this server: first and last time new requests were seen
        self.gap, self.busy = 0, 0         # longest pause, looks with enough requests

    def feed(self, start, elapsed, failed, controller=False):
        end = start + elapsed
        self.rows.append((end, elapsed, failed, controller))
        self.first = start if self.first is None else min(self.first, start)
        self.newest = end if self.newest is None else max(self.newest, end)

    def _silence(self, now):
        """A test that had requests and no longer finishes any: the system hangs and JMeter waits for it."""
        quiet = now - self.heard
        # JMeter writes in blocks and some scripts pause: longer than any pause seen so far
        if self.busy < 3 or now - self.began < self.grace or quiet < max(self.sustain, QUIET, 3 * self.gap):
            return None
        return {"state": "stop", "n": 0, "over_s": int(quiet), "silent": True, "reason": "no request finished"}

    def check(self, now=None):
        """{state: waiting | ok | over | stop, p95, err, n, over_s, reason}. now: clock in seconds, to notice silence."""
        if self.newest is None:
            return None
        if self.newest == self.looked:          # nothing new since the last look
            return None if now is None else self._silence(now)
        self.looked = self.newest
        if now is not None:
            self.began = now if self.began is None else self.began
            self.gap = max(self.gap, now - self.heard) if self.heard is not None else 0
            self.heard = now
        low = self.newest - WINDOW * 1000
        self.rows = deque(r for r in self.rows if r[0] >= low)
        # a transaction controller repeats the time of its requests: count it only when there is nothing else
        rows = [r for r in self.rows if not r[3]] or list(self.rows)
        out = {"state": "waiting", "n": len(rows), "over_s": 0}
        few = len(rows) < MIN_SAMPLES
        self.busy += not few
        if few and (len(rows) < FEW or not all(r[2] and self.err is not None or self.p95 and r[1] > self.p95 for r in rows)):
            self.since = None
            return out
        times = sorted(r[1] for r in rows)
        out["p95"] = times[max(0, -(-len(times) * 95 // 100) - 1)]
        out["err"] = round(sum(1 for r in rows if r[2]) * 100.0 / len(rows), 2)
        if self.newest - self.first < self.grace * 1000:
            return out
        over = []
        if self.p95 and out["p95"] > self.p95:
            over.append("p95 %s ms > %g ms" % (format(out["p95"], ","), self.p95))
        if self.err is not None and out["err"] > self.err:
            over.append("errors %g %% > %g %%" % (out["err"], self.err))
        if not over:
            self.since = None
            return dict(out, state="ok")
        if self.since is None:
            self.since = self.newest
        out.update(state="over", over_s=int((self.newest - self.since) / 1000), reason=" and ".join(over))
        if out["over_s"] >= self.sustain:
            out["state"] = "stop"
        return out


class Jtl:
    """Follows the .jtl while JMeter writes it."""

    def __init__(self, path):
        self.path, self.pos, self.rest, self.cols = path, 0, b"", None

    def read(self):
        """New requests: (start ms, elapsed, failed, controller)."""
        with open(self.path, "rb") as fh:
            fh.seek(self.pos)
            data = fh.read(32 * 1024 * 1024)
        self.pos += len(data)
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()
        text = [x.decode("utf-8", "replace").rstrip("\r") for x in lines]
        if self.cols is None and text:
            if text[0].lstrip().startswith("<"):
                raise ValueError("the .jtl is XML: only the CSV format can be watched")
            head = text[0].split(",")
            self.cols = {n: i for i, n in enumerate(head if "elapsed" in head else FIELDS)}
            if "elapsed" in head:
                text = text[1:]
        for row in csv.reader(text):
            try:
                msg = row[self.cols["responseMessage"]] if "responseMessage" in self.cols else ""
                yield (int(row[self.cols["timeStamp"]]), int(row[self.cols["elapsed"]]),
                       row[self.cols["success"]].lower() != "true", msg.startswith("Number of samples in transaction"))
            except (ValueError, IndexError, KeyError):
                continue                        # a message with line breaks, a line cut by a crash


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def main(args):
    began, path, state = time.time(), args["state"], {}

    def save(**kw):
        state.update(kw, at=int(time.time()))
        with open(path + ".tmp", "w") as fh:
            json.dump(state, fh)
        os.replace(path + ".tmp", path)

    watch = Watch(args.get("p95"), args.get("err"), args.get("sustain", 60), args.get("grace", 60))
    jtl = None
    save(state="waiting")
    def ended():
        """JMeter already finished the test and is writing the report: silence is normal."""
        try:
            with open(args["log"], "rb") as fh:
                fh.seek(max(0, os.path.getsize(args["log"]) - 65536))
                return b"Tidying up" in fh.read()
        except (KeyError, OSError):
            return False

    while alive(args["pid"]):
        time.sleep(args.get("check", CHECK))
        try:
            if jtl is None:
                new = [f for f in glob.glob(os.path.join(args["dir"], "results", "*", "*.jtl"))
                       if os.path.getmtime(f) >= began - 30]
                if not new:
                    continue
                jtl = Jtl(max(new, key=os.path.getmtime))
            for row in jtl.read():
                watch.feed(*row)
            seen = watch.check(time.monotonic())
            if seen is None:
                continue
            if seen.pop("silent", False):
                if ended():
                    return
                # an orderly shutdown waits for the answers that are not coming: interrupt them
                stop = args["stop"].replace('"Shutdown"', '"StopTestNow"')
            else:
                stop = args["stop"]
            state.pop("reason", None)
            if seen["state"] != "stop":
                save(**seen)
                continue
            out = subprocess.run(["bash", "-c", stop], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 universal_newlines=True).stdout
            if "@@SENT@@" in out:
                save(**dict(seen, state="stopped"))
                return
            if "@@GONE@@" in out:
                return
            save(**dict(seen, state="over", problem="JMeter's shutdown port was not found"))   # tries again next look
        except ValueError as exc:
            save(state="error", problem=str(exc)[:200])
            return
        except Exception as exc:  # noqa: BLE001 - watching must never disturb the test
            save(problem=("%s: %s" % (type(exc).__name__, exc))[:200])


if __name__ == "__main__":
    try:
        os.unlink(__file__)      # one copy per run: nothing is left behind
    except OSError:
        pass
    main(dict(json.loads(sys.argv[1].replace("@PID@", sys.argv[2])), pid=int(sys.argv[2])))
