"""Deliver files to the engineer's Google Drive through Google Drive for desktop (the synced "My Drive" folder on
this computer): no Google API credentials are needed, Drive uploads the file by itself.

Detected locations (first match wins, a path saved in Account → Google Drive overrides them):
  Windows  <letter>:\\My Drive  or  <letter>:\\Mi unidad   (streaming, usually G:)   ·  %USERPROFILE%\\My Drive (mirror)
  macOS    ~/Library/CloudStorage/GoogleDrive-<account>/My Drive (or Mi unidad)  ·  /Volumes/GoogleDrive/My Drive
"""
import glob
import os
import string
from pathlib import Path

from . import users

NAMES = ("My Drive", "Mi unidad", "Mon Drive", "Meine Ablage", "Meu Drive")
SUBFOLDER = Path("JMeter Control Center") / "Reportes semanales"


class DriveError(RuntimeError):
    pass


def candidates(email=""):
    found = []
    if os.name == "nt":
        for letter in string.ascii_uppercase[3:]:
            for n in NAMES:
                found.append(Path(f"{letter}:\\") / n)
        home = Path(os.path.expanduser("~"))
        found += [home / n for n in NAMES] + [home / "Google Drive"]
    else:
        roots = sorted(glob.glob(os.path.expanduser("~/Library/CloudStorage/GoogleDrive-*")))
        if email:   # several accounts signed in: the engineer's own first
            roots.sort(key=lambda r: email.lower() not in r.lower())
        for r in roots:
            found += [Path(r) / n for n in NAMES]
        found += [Path("/Volumes/GoogleDrive") / n for n in NAMES]
        found += [Path(os.path.expanduser("~/Google Drive")) / n for n in NAMES]
    return found


def detect(email=""):
    for p in candidates(email):
        try:
            if p.is_dir():
                return p
        except OSError:
            continue
    return None


def folder_for(username):
    u = users.get(username) or {}
    custom = (u.get("drive_path") or "").strip().strip('"')
    if custom:
        p = Path(os.path.expanduser(custom))
        if not p.is_dir():
            raise DriveError(f"The Google Drive folder saved in your account does not exist: {p}")
        return p
    return detect(u.get("email", ""))


def save(username, filename, data):
    """Write the file into My Drive/JMeter Control Center/Reportes semanales; returns the local path."""
    root = folder_for(username)
    if not root:
        raise DriveError("Google Drive for desktop was not found on this computer. Install it and sign in with "
                         "your account, or set your Drive folder in Account → Google Drive. Meanwhile, download the "
                         "presentation and upload it to Drive.")
    dest = root / SUBFOLDER
    dest.mkdir(parents=True, exist_ok=True)
    f = dest / Path(filename).name
    f.write_bytes(data)
    return f
