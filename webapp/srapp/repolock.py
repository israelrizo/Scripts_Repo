"""One lock for everything that writes to this computer's clone: tags, uploads, folders, commits and pulls.

A pull puts the uncommitted edits aside and back; a tag saved in between would be lost. Re-entrant, because a commit
whose push is rejected pulls. Imported by projects, gitops and runner: no imports from the app here.
"""
import functools
import threading
from contextlib import contextmanager

WAIT = 60            # seconds an edit waits for a pull or commit to finish (the download itself is outside the lock)
_lock = threading.RLock()


class RepoBusy(RuntimeError):
    pass


@contextmanager
def hold(wait=WAIT):
    if not _lock.acquire(timeout=wait):
        raise RepoBusy("The scripts of this computer are being updated from the team's repository. Nothing was saved: "
                       "try again in a minute.")
    try:
        yield
    finally:
        _lock.release()


def edits_repo(fn):
    """Decorator: the whole read-change-write of `fn` waits for a pull or commit in progress."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with hold():
            return fn(*args, **kwargs)
    return wrapper
