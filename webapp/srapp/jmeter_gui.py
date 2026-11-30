"""Open a project's .jmx in the JMeter GUI installed on the engineer's computer (per-user JMeter path)."""
import glob
import os
import shutil
import subprocess
from pathlib import Path

from . import projects, users
from .config import Config


class GuiError(RuntimeError):
    pass


def _exe_in(home):
    b = Path(home) / "bin"
    for name in (("jmeter.bat", "jmeter.cmd") if os.name == "nt" else ("jmeter", "jmeter.sh")):
        if (b / name).is_file():
            return str(b / name)
    return None


def resolve(path):
    """Accept a JMeter home folder or the jmeter executable; return the executable or raise."""
    path = (path or "").strip().strip('"')
    if not path:
        raise GuiError("Set your JMeter path first (Account → JMeter)")
    p = Path(os.path.expanduser(path))
    if p.is_dir():
        exe = _exe_in(p) or (_exe_in(p.parent) if p.name == "bin" else None)
        if not exe:
            raise GuiError(f"No bin/jmeter{'.bat' if os.name == 'nt' else ''} under {p}")
        return exe
    if p.is_file():
        if os.name != "nt" and not os.access(p, os.X_OK):
            raise GuiError(f"{p} is not executable")
        return str(p)
    raise GuiError(f"{p} does not exist on this computer")


def detect():
    """Best-effort guesses for the JMeter installation on this computer."""
    found = []
    w = shutil.which("jmeter.bat" if os.name == "nt" else "jmeter")
    if w:
        found.append(os.path.realpath(w))
    pats = ([r"C:\apache-jmeter*", r"C:\Program Files\apache-jmeter*", r"C:\tools\apache-jmeter*",
             os.path.expanduser(r"~\apache-jmeter*"), os.path.expanduser(r"~\Downloads\apache-jmeter*")]
            if os.name == "nt" else
            ["/opt/apache-jmeter*", "/opt/homebrew/Cellar/jmeter/*/libexec", "/usr/local/Cellar/jmeter/*/libexec",
             os.path.expanduser("~/apache-jmeter*"), os.path.expanduser("~/Applications/apache-jmeter*"),
             os.path.expanduser("~/Downloads/apache-jmeter*")])
    for pat in pats:
        for home in sorted(glob.glob(pat), reverse=True):
            exe = _exe_in(home)
            if exe and exe not in found:
                found.append(exe)
    return found


# --------------------------------------------------------------------------- Windows: JMETER_HOME, PATH, .jmx
JMX_PROGID = "JMeterControlCenter.jmx"
EARLY_EXIT_S = 4


def _reg_get(key, name):
    import winreg
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def _broadcast_env():
    """Tell Explorer and new consoles that the user environment changed (no log-off needed)."""
    import ctypes
    from ctypes import wintypes
    res = wintypes.DWORD()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 3000, ctypes.byref(res))


def ensure_windows_env(exe):
    """With the engineer's JMeter path known, declare it for Windows when it is missing, for the current user only
    (no admin rights): JMETER_HOME, its bin folder on the user PATH and a .jmx file association, so `jmeter` works in
    any console and a .jmx opens in JMeter wherever it is. Settings the engineer already has are left alone.
    Returns the list of changes made ([] when nothing was needed or not on Windows)."""
    if os.name != "nt":
        return []
    import ctypes
    import winreg
    bin_dir = Path(exe).resolve().parent
    home = bin_dir.parent
    changes = []
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        cur = _reg_get(k, "JMETER_HOME") or os.environ.get("JMETER_HOME") or ""
        if not cur or not _exe_in(os.path.expandvars(cur)):
            winreg.SetValueEx(k, "JMETER_HOME", 0, winreg.REG_SZ, str(home))
            changes.append(f"JMETER_HOME={home}")
            cur = str(home)
        os.environ["JMETER_HOME"] = os.path.expandvars(cur)
        user_path = _reg_get(k, "Path") or ""
        entries = [e for e in user_path.split(";") if e.strip()]
        on_path = (any("%JMETER_HOME%" in e.upper() or _exe_in(Path(os.path.expandvars(e)).parent) for e in entries)
                   or shutil.which("jmeter.bat"))
        if not on_path:
            same = Path(os.path.expandvars(cur)).resolve() == home
            entries.append(r"%JMETER_HOME%\bin" if same else str(bin_dir))
            winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, ";".join(entries))
            changes.append(f"PATH += {entries[-1]}")
    try:   # file association, only when .jmx is not associated with anything yet
        assoc = None
        try:
            assoc = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, ".jmx")
        except OSError:
            pass
        if not assoc or assoc == JMX_PROGID:
            cmd = f'"{bin_dir / "jmeter.bat"}" -t "%1"'
            cls = r"Software\Classes"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cls + r"\.jmx") as k:
                winreg.SetValue(k, "", winreg.REG_SZ, JMX_PROGID)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cls + "\\" + JMX_PROGID) as k:
                winreg.SetValue(k, "", winreg.REG_SZ, "JMeter test plan")
            prev = None
            try:
                prev = winreg.QueryValue(winreg.HKEY_CURRENT_USER, cls + "\\" + JMX_PROGID + r"\shell\open\command")
            except OSError:
                pass
            if prev != cmd:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cls + "\\" + JMX_PROGID + r"\shell\open\command") as k:
                    winreg.SetValue(k, "", winreg.REG_SZ, cmd)
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
                changes.append(".jmx files open with JMeter")
    except OSError:
        pass
    if changes:
        try:
            _broadcast_env()
        except OSError:
            pass
    return changes


def java_exe(gui=True):
    """java(w).exe that jmeter.bat would use: JAVA_HOME first, then the PATH (Windows only)."""
    if os.name != "nt":
        return None
    names = ("javaw.exe", "java.exe") if gui else ("java.exe",)
    jh = os.environ.get("JAVA_HOME", "").strip().strip('"')
    for n in names:
        if jh and (Path(jh) / "bin" / n).is_file():
            return str(Path(jh) / "bin" / n)
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    return None


def java_problem():
    """jmeter.bat needs java.exe on the PATH or JAVA_HOME; say so plainly instead of a silent failure."""
    if os.name != "nt" or java_exe():
        return None
    return ("Java was not found on this computer (no java.exe on the PATH and no JAVA_HOME). Install Java 8+ "
            "(17 recommended) or set JAVA_HOME, then try again.")


HEAP = ["-Xms1g", "-Xmx1g", "-XX:MaxMetaspaceSize=256m"]


def _windows_command(exe, jmx_args, log_dir):
    """Start the JMeter GUI on Windows without jmeter.bat: run in the background (no console) the batch file
    opens and closes, and some corporate policies block batch files started by other programs. Same thing
    jmeter.bat does: javaw -jar bin/ApacheJMeter.jar, from the bin folder."""
    bin_dir = Path(exe).resolve().parent
    jar = bin_dir / "ApacheJMeter.jar"
    java = java_exe()
    if not jar.is_file() or not java:
        return [exe, *jmx_args], None
    return [java, *HEAP, "-jar", str(jar), "-j", str(log_dir / "jmeter.log"), *jmx_args], str(bin_dir)


def open_script(username, project, script, extra_args=""):
    u = users.get(username) or {}
    exe = resolve(u.get("jmeter_path") or next(iter(detect()), ""))
    try:
        ensure_windows_env(exe)
    except OSError:
        pass
    problem = java_problem()
    if problem:
        raise GuiError(problem)
    base = projects.project_dir(project)
    jmx = projects.safe_path(project, script)
    if jmx.suffix != ".jmx" or not jmx.is_file():
        raise GuiError("Script not found")
    jmx_args = ["-t", str(jmx), f"-Jdata_dir={(base / 'data').as_posix()}"]
    jmx_args += [a for a in projects.validate_prop_args(extra_args)]
    log_dir = Config.INSTANCE_DIR / "gui"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "jmeter-gui.log"
    start = log_file.stat().st_size if log_file.exists() else 0
    log = open(log_file, "ab")
    try:
        if os.name == "nt":
            args, cwd = _windows_command(exe, jmx_args, log_dir)
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
            env = dict(os.environ, JMETER_HOME=str(Path(exe).resolve().parent.parent))
            proc = subprocess.Popen(args, cwd=cwd or str(base), stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=flags, env=env)
        else:
            proc = subprocess.Popen([exe, *jmx_args], cwd=str(base), stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise GuiError(f"Could not start JMeter: {exc}")
    finally:
        log.close()
    try:   # a JMeter that dies right away (bad Java, blocked, broken install) must not fail silently
        rc = proc.wait(timeout=EARLY_EXIT_S)
    except subprocess.TimeoutExpired:
        return exe
    if rc != 0:
        try:
            with open(log_file, "rb") as fh:
                fh.seek(start)
                tail = fh.read().decode("utf-8", "replace").strip().splitlines()[-6:]
        except OSError:
            tail = []
        raise GuiError(f"JMeter closed right after starting (exit {rc})"
                       + (": " + " · ".join(tail)[-500:] if tail else "")
                       + f". Full output in {log_file}.")
    return exe
