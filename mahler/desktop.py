"""The desktop gate (DESIGN D40): GUI-driving work runs only when the Mac mini is free.

`mahler desktop` is an advisory check; `mahler desktop run -- <cmd>` is the
authoritative launch path. The wrapper takes one host-wide flock, then makes a
single fresh idle, console-session (unlocked) and, with --scheduled,
preferred-window check, then runs the command in the foreground. The wrapper
holds the lock itself and never passes the descriptor to the child (close_fds),
so a daemon the command leaves behind (adb) cannot keep the lock after the
wrapper exits. It holds a display-awake assertion for the command's whole life
and polls the session; a shield or an unusable session stops the command and
reports `GATE-DENIED phase=running`. A busy lock with no live wrapper holder is reported by PID and
command and pinged once. An orphaned (ppid 1) allow-listed GUI-test daemon that
holds it is released (`adb kill-server`, or SIGTERM) and the lock re-taken; any
other holder that persists past STRAY_LOCK_ESCALATE_HOURS becomes a needs-you
item with its one-line fix (mahler#2057).
"""

import argparse
import fcntl
import glob
import hashlib
import json
import os
import plistlib
import re
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import time
from datetime import datetime, time as dtime, timezone

from . import config, notify, runner

EX_OK = 0
EX_INVALID = 2
EX_DEFERRED = 75   # EX_TEMPFAIL: the gate deferred the command (before or during it)
# Printed with every denial. A child that itself exits 75 never prints it, so a
# run's BLOCKED reason can prove that the gate deferred it (mahler#1172).
DENIED_MARKER = "GATE-DENIED"
# Follows the marker when the command had started and was stopped (mahler#2579).
RUNNING_PHASE = "phase=running"
MONITOR_INTERVAL = 1.0
STOP_GRACE = 10.0
IOREG_TIMEOUT = 5
AUTOMATION_TIMEOUT = 5
AUTOMATION_OUTPUT_LIMIT = 4096  # maximum combined stdout/stderr bytes
AUTOMATION_STOP_GRACE = 0.5
AUTOMATION_REASON = "automation-system-events"
AUTOMATION_SUCCESS = b"mahler-automation-ok"
LOCK_NAME = "desktop.lock"
STRAY_LOCK_ESCALATE_HOURS = 2
RECLAIM_WAIT = 2.0  # seconds to wait for a released daemon to drop the lock
# Known GUI-test daemons the gate may release when orphaned (ppid 1) holding the
# lock: executable basename -> how. Anything else is only reported (mahler#2057).
RECLAIMABLE = {"adb": "adb kill-server", "simctl": "SIGTERM", "emulator": "SIGTERM",
               "qemu-system-aarch64": "SIGTERM", "qemu-system-x86_64": "SIGTERM"}
_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\S+)')


class Deferred(Exception):
    """The gate is closed; the message is the one-line reason."""


def _launcher_argv(argv):
    wrapped = runner.under_launcher("run", argv)
    if sys.platform != "darwin" or wrapped == list(argv):
        raise Deferred(f"{AUTOMATION_REASON}: installed mahler-run wrapper missing; "
                       "cannot check Automation access to System Events")
    return wrapped


def _stop_automation(child):
    """Terminate the probe's whole process group and bound both reap waits."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=AUTOMATION_STOP_GRACE)
        except subprocess.TimeoutExpired:
            continue
        # Even if the leader exited, its descendants may still be alive.
    try:
        child.wait(timeout=AUTOMATION_STOP_GRACE)
    except subprocess.TimeoutExpired:
        pass


def probe_automation():
    """Check System Events under mahler-run, with a five-second, 4 KiB limit."""
    if sys.platform != "darwin":
        raise Deferred("unsupported host: Automation access is only available on macOS")
    executable = shutil.which("osascript")
    if not executable:
        raise Deferred(f"{AUTOMATION_REASON}: osascript missing; mahler-run cannot check "
                       "Automation access to System Events")
    argv = _launcher_argv([executable, "-e",
                           'tell application "System Events" to get count of processes\n'
                           'return "mahler-automation-ok"'])
    child = None
    complete = False
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, close_fds=True,
                                 start_new_session=True)
        deadline = time.monotonic() + AUTOMATION_TIMEOUT
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access "
                                   "to System Events timed out")
                chunk = os.read(child.stdout.fileno(), AUTOMATION_OUTPUT_LIMIT + 1 - len(output))
                if not chunk:
                    selector.unregister(child.stdout)
                else:
                    output.extend(chunk)
                    if len(output) > AUTOMATION_OUTPUT_LIMIT:
                        raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access "
                                       "to System Events returned excessive output")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, AUTOMATION_TIMEOUT)
        status = child.wait(timeout=remaining)
        complete = True
        if status:
            raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access to "
                           f"System Events denied or failed (exit {status})")
        if bytes(output).strip() != AUTOMATION_SUCCESS:
            raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access to "
                           "System Events returned a malformed response")
    except subprocess.TimeoutExpired:
        raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access "
                       "to System Events timed out") from None
    except OSError as exc:
        raise Deferred(f"{AUTOMATION_REASON}: mahler-run Automation access to "
                       f"System Events probe failed ({exc.strerror or exc})") from None
    finally:
        if child is not None:
            if not complete:
                _stop_automation(child)
            if child.stdout is not None:
                child.stdout.close()


def lock_path():
    return os.path.join(config.STATE, LOCK_NAME)


def probe_idle_ns():
    """HIDIdleTime in nanoseconds from `ioreg -c IOHIDSystem`; raises Deferred
    for every failure so that a missing reading never grants permission."""
    if sys.platform != "darwin":
        raise Deferred("unsupported host: HID idle time is only readable on macOS")
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True,
                             timeout=IOREG_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Deferred(f"idle unknown: ioreg timed out after {IOREG_TIMEOUT}s") from None
    except OSError as e:
        raise Deferred(f"idle unknown: ioreg failed to run ({e.strerror or e})") from None
    if out.returncode != 0:
        raise Deferred(f"idle unknown: ioreg exited {out.returncode}")
    return parse_idle_ns(out.stdout)


def parse_idle_ns(text):
    values = set()
    for raw in _IDLE_RE.findall(text or ""):
        if not raw.isascii() or not raw.isdigit():
            raise Deferred("idle unknown: malformed HIDIdleTime reading")
        values.add(int(raw))
    if not values:
        raise Deferred("idle unknown: no HIDIdleTime reading")
    if len(values) > 1:
        raise Deferred("idle unknown: ambiguous HIDIdleTime readings")
    return values.pop()


def probe_session():
    """Raise Deferred unless this user owns the console GUI session, read from
    `ioreg -n Root -d1 -a` (mahler#1172); return True when the screen is
    shielded (locked) and False when it is open. A locked screen passes the
    idle check, so without this a GUI run starts and fails on the lock screen."""
    if sys.platform != "darwin":
        raise Deferred("unsupported host: the console session is only readable on macOS")
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True,
                             timeout=IOREG_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Deferred(f"session unknown: ioreg timed out after {IOREG_TIMEOUT}s") from None
    except OSError as e:
        raise Deferred(f"session unknown: ioreg failed to run ({e.strerror or e})") from None
    if out.returncode != 0:
        raise Deferred(f"session unknown: ioreg exited {out.returncode}")
    try:
        root = plistlib.loads(out.stdout)
    except Exception:                           # noqa: BLE001 — any bad plist denies
        raise Deferred("session unknown: malformed ioreg output") from None
    return parse_session(root, os.getuid())


def parse_session(root, uid):
    if not isinstance(root, dict) or not isinstance(root.get("IOConsoleUsers", []), list):
        raise Deferred("session unknown: malformed console session reading")
    on_console = [u for u in root.get("IOConsoleUsers", [])
                  if isinstance(u, dict) and u.get("kCGSSessionOnConsoleKey") is True]
    if not on_console:
        raise Deferred("no GUI session: nobody is logged in at the console")
    if len(on_console) > 1:
        raise Deferred("session unknown: ambiguous console sessions")
    user = on_console[0]
    if user.get("kCGSSessionUserIDKey") != uid:
        raise Deferred("no GUI session: the console belongs to another user")
    if user.get("kCGSessionLoginDoneKey") is not True:
        raise Deferred("no GUI session: console login has not finished")
    # IOConsoleLocked is always present; CGSSessionScreenIsLocked only while locked.
    console_locked, screen_locked = root.get("IOConsoleLocked"), user.get("CGSSessionScreenIsLocked")
    if not isinstance(console_locked, bool) or screen_locked not in (None, True, False):
        raise Deferred("session unknown: missing or malformed screen-lock reading")
    return console_locked or screen_locked is True


def probe_password_free():
    """True when waking needs no password (`sysadminctl -screenLock status`
    says off). A sleeping display still raises the lock shield then, and any
    user activity lifts it. Every failure reads as False (a password needed)."""
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.run(["sysadminctl", "-screenLock", "status"], capture_output=True,
                             text=True, timeout=IOREG_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(re.search(r"\bscreenLock is off\b", (out.stdout or "") + (out.stderr or "")))


def wake_display():
    """Best effort: declare user activity so a sleeping display wakes and a
    password-free lock shield lifts before the GUI run starts."""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["caffeinate", "-u", "-t", "2"], timeout=IOREG_TIMEOUT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def keep_awake():
    """Hold a display-idle assertion until release_awake(). `-w` ends the helper
    with this wrapper even if the wrapper is killed; its own session keeps a
    terminal's group signals from dropping the assertion early."""
    if sys.platform != "darwin":
        return None
    try:
        return subprocess.Popen(["caffeinate", "-d", "-w", str(os.getpid())],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True,
                                start_new_session=True)
    except OSError as e:
        raise Deferred(f"display: cannot hold it awake ({e.strerror or e})") from None


def release_awake(helper):
    if helper is None:
        return
    if helper.poll() is None:
        helper.terminate()
        try:
            helper.wait(timeout=IOREG_TIMEOUT)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()


def _session_lost(helper):
    """-> why the running command can no longer rely on the console, or None.
    No idle test: the command's own input resets HIDIdleTime."""
    if helper is not None and helper.poll() is not None:
        return "display: the display-awake assertion ended early"
    try:
        if probe_session():
            return "locked: the screen was shielded"
    except Deferred as e:
        return str(e)
    return None


def _descendants(pid):
    """PIDs below `pid`. A daemon that re-parented to launchd (adb) is not one."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
                             timeout=IOREG_TIMEOUT).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    kids = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and all(f.isdigit() for f in fields):
            kids.setdefault(int(fields[1]), []).append(int(fields[0]))
    found, todo = [], [pid]
    while todo:
        new = kids.get(todo.pop(), [])
        found += new
        todo += new
    return found


def _signal_pids(pids, sig):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _stop_tree(child):
    """SIGTERM the command and its descendants, SIGKILL survivors, reap it."""
    if child.poll() is not None:
        return
    pids = _descendants(child.pid)      # before the parent exits and they re-parent
    child.terminate()
    _signal_pids(pids, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE
    while time.monotonic() < deadline:
        if child.poll() is not None and not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.1)
    if child.poll() is None:
        pids += _descendants(child.pid)
        child.kill()
    _signal_pids([p for p in pids if _pid_alive(p)], signal.SIGKILL)
    child.wait()


def _match_single_window(win, dt):
    days, start, end = (None, win[0], win[1]) if len(win) == 2 else win
    t = dt.time() if isinstance(dt, datetime) else dt
    weekday = dt.weekday() if isinstance(dt, datetime) else None

    if start < end:
        if not (start <= t < end):
            return False
        return days is None or (weekday is not None and weekday in days)
    else:  # cross-midnight: start > end
        if t >= start:
            start_day = weekday
            return days is None or (start_day is not None and start_day in days)
        if t < end:
            start_day = (weekday - 1) % 7 if weekday is not None else None
            return days is None or (start_day is not None and start_day in days)
        return False


def in_window(windows, dt):
    """True if dt falls inside any range in windows.
    windows is a tuple/list of (days, start, end) tuples (or a single window tuple).
    Cross-midnight ranges with weekday filters are judged by the start day."""
    if not windows:
        return False
    if isinstance(windows, tuple) and len(windows) in (2, 3) and isinstance(windows[-1], (datetime, dtime)):
        windows = (windows,)
    for win in windows:
        if _match_single_window(win, dt):
            return True
    return False


def _fmt_idle(seconds):
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.1f}m"


def _check(minutes, window, scheduled, probe, now, session, password_free):
    """-> (reason, shielded); raises Deferred."""
    probe = probe or probe_idle_ns
    session = session or probe_session
    password_free = password_free or probe_password_free
    if scheduled and window:
        dt = now() if callable(now) else (now or datetime.now())
        if not in_window(window, dt):
            raise Deferred(f"outside preferred windows {config.format_gui_window(window)} "
                           f"(now {config._DAY_ABBR[dt.weekday()]} {dt:%H:%M})")
    idle = probe() / 1e9
    need = minutes * 60
    if idle < need:
        raise Deferred(f"in use: idle {_fmt_idle(idle)} < {minutes:g}m")
    reason = f"free: idle {_fmt_idle(idle)} >= {minutes:g}m"
    if not session():
        return reason, False
    if not password_free():
        raise Deferred("locked: the screen is locked and waking it needs a password")
    return reason + " (display asleep; the lock shield lifts on wake)", True


def check(minutes, window, scheduled=False, probe=None, now=None, session=None,
          password_free=None):
    """Return a one-line 'ok' reason, or raise Deferred. Reads the clock and
    each probe at most once. A shielded screen that needs no password counts as
    open: it is only a sleeping display, and `run` wakes it before launching."""
    return _check(minutes, window, scheduled, probe, now, session, password_free)[0]


WAKE_SETTLE = 3     # seconds for loginwindow to lift the shield after a wake


def settings(cfg, project=None):
    """(minutes, window) after resolving --project, MAHLER_PROJECT, then globals.
    Raises ValueError for an unknown project."""
    name = project or os.environ.get("MAHLER_PROJECT")
    if name:
        if name not in cfg["projects"]:
            raise ValueError(f"unknown project {name!r}")
        pol = config.project_policy(cfg, name)
    else:
        pol = cfg["defaults"]
    return pol["gui_idle_minutes"], config.parse_gui_window(pol["gui_window"])


def _open_lock():
    config.ensure_private_dir(config.STATE)
    fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    # Record the wrapper's PID so a busy lock can be attributed: a holder whose
    # PID differs is a stray process that inherited the fd.
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass
    return fd


def _lock_busy(holder_pid=None, holder_cmd=None):
    """Deferred for lock contention; names a non-wrapper holder when known."""
    if holder_pid is not None:
        return Deferred(f"busy: PID {holder_pid} ({holder_cmd}) holds the desktop lock "
                        "but is not a `mahler desktop run` wrapper")
    return Deferred("busy: another GUI run holds the desktop lock")


def _lock_holders_lsof(path):
    """Return [(pid, cmd), ...] holding `path` via lsof, or None if lsof failed/missing."""
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if not lsof:
        return None
    try:
        proc = subprocess.run([lsof, "-F", "pc", "--", path],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in (0, 1):
        return None
    holders, pid = [], None
    for line in proc.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
            holders.append([pid, ""])
        elif line.startswith("c") and holders:
            holders[-1][1] = line[1:]
    return [(hpid, cmd) for hpid, cmd in holders]


def _lock_holders_proc(path, proc_root="/proc"):
    """Linux /proc fallback returning holders, or None if unavailable."""
    if not os.path.isdir(proc_root):
        return None
    target = os.path.realpath(path)
    holders = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.path.realpath(os.path.join(fd_dir, fd)) == target:
                    try:
                        with open(os.path.join(proc_root, entry, "comm")) as cf:
                            cmd = cf.read().strip()
                    except OSError:
                        cmd = ""
                    holders.append((pid, cmd))
                    break
            except OSError:
                continue
    return holders


def _lock_holders(path):
    """Return holders, or None when neither lookup is available."""
    holders = _lock_holders_lsof(path)
    if not holders:
        proc_holders = _lock_holders_proc(path)
        if proc_holders or holders is None:
            holders = proc_holders
    return holders


def _who_holds_lock():
    """(pid, cmd) of a holder that is NOT a live `mahler desktop run` wrapper,
    else (None, None). Uses `lsof -F pc` on the lock file, or /proc on Linux."""
    path = lock_path()
    holders = _lock_holders(path)
    if not holders:
        return None, None
    try:
        with open(path) as lf:
            wrapper_pid = int(lf.read().strip())
    except (OSError, ValueError):
        wrapper_pid = None
    for hpid, cmd in holders:
        if hpid != wrapper_pid and hpid != os.getpid():
            return hpid, cmd
    return None, None


def _alert_marker(pid, cmd):
    key = hashlib.sha256(f"{pid}:{cmd}".encode()).hexdigest()[:16]
    return os.path.join(config.STATE, f"desktop.lock.alert.{key}")


def _lock_fix(pid, cmd):
    """The exact one-line command that frees the lock from this holder."""
    name = os.path.basename((cmd or "").split()[0]) if cmd else ""
    return "adb kill-server" if name == "adb" else f"kill {pid}"


def _read_marker(path):
    """-> dict(pid, cmd, first_seen, pinged) from an alert marker, or None.
    Pre-#2057 markers hold "pid cmd"; their mtime stands in for first_seen."""
    try:
        with open(path) as mf:
            raw = mf.read()
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("pid"), int):
            data.setdefault("first_seen", mtime)
            return data
    except ValueError:
        pass
    pid, _, cmd = raw.strip().partition(" ")
    if not pid.isdigit():
        return None
    return {"pid": int(pid), "cmd": cmd, "first_seen": mtime, "pinged": True}


def _send_lock_alert(cfg, pid, cmd):
    """Ping once per stray holder; a marker file dedupes until the lock frees
    and records when the holder was first seen, for escalation."""
    marker = _alert_marker(pid, cmd)
    rec = _read_marker(marker) if os.path.exists(marker) else None
    if rec is None:
        rec = {"pid": pid, "cmd": cmd, "first_seen": time.time(),
               "fix": _lock_fix(pid, cmd), "pinged": False}
    if not rec.get("pinged"):
        try:
            sent = notify.send(cfg, f"Desktop lock held by PID {pid}",
                               message=f"{cmd} (PID {pid}) holds the desktop lock and is not a "
                                       "GUI run wrapper; GUI runs are denied until it exits. "
                                       f"Fix: {_lock_fix(pid, cmd)}")
            rec["pinged"] = sent is not False
        except Exception:
            pass
    try:
        with open(marker, "w") as mf:
            json.dump(rec, mf)
    except OSError:
        pass


def _clear_lock_alert_markers():
    for mf in glob.glob(os.path.join(config.STATE, "desktop.lock.alert.*")):
        try:
            os.unlink(mf)
        except OSError:
            pass


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_is_held():
    """Inspect the existing lock without acquiring it or changing its contents."""
    path = lock_path()
    if sys.platform == "darwin":
        fd = os.open(path, os.O_RDONLY)
        try:
            layout = "@qqihh"  # macOS struct flock
            query = struct.pack(layout, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
            result = fcntl.fcntl(fd, fcntl.F_GETLK, query)
            _, _, _pid, kind, _ = struct.unpack(layout, result)
            # On macOS, F_GETLK reports both flock() (l_pid == -1) and fcntl() locks.
            return kind != fcntl.F_UNLCK
        finally:
            os.close(fd)
    if sys.platform.startswith("linux"):
        st = os.stat(path)
        target = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        with open("/proc/locks") as locks:
            for line in locks:
                fields = line.split()
                if len(fields) < 6 or fields[1] != "FLOCK":
                    continue
                device = fields[5].split(":")
                if len(device) == 3 and (int(device[0], 16), int(device[1], 16),
                                         int(device[2])) == target:
                    return True
    return False


def stray_lock_escalation(now=None, min_hours=STRAY_LOCK_ESCALATE_HOURS):
    """Read-only: the longest-standing stray lock holder that is still alive
    and has held the lock for at least `min_hours`, as dict(pid, cmd, hours,
    first_seen, fix), else None. Never raises."""
    try:
        ts = now.timestamp() if now is not None else time.time()
        markers = glob.glob(os.path.join(config.STATE, "desktop.lock.alert.*"))
        if not markers or not os.path.exists(lock_path()) or not _lock_is_held():
            return None
        holder_pid, _ = _who_holds_lock()
        if holder_pid is None:
            return None
        best = None
        for path in markers:
            rec = _read_marker(path)
            if not rec or rec["pid"] != holder_pid or not _pid_alive(rec["pid"]):
                continue
            hours = (ts - float(rec["first_seen"])) / 3600
            if hours < min_hours or (best and best["hours"] >= hours):
                continue
            best = {"pid": rec["pid"], "cmd": rec.get("cmd") or "", "hours": round(hours, 1),
                    "first_seen": datetime.fromtimestamp(float(rec["first_seen"]),
                                                         tz=timezone.utc).isoformat(),
                    "fix": rec.get("fix") or _lock_fix(rec["pid"], rec.get("cmd"))}
        return best
    except Exception:
        return None


def stray_lock_text(holder):
    """Owner-facing sentence for a stray_lock_escalation() result."""
    return (f"PID {holder['pid']} ({holder['cmd'] or 'unknown'}) has held the desktop lock "
            f"for {holder['hours']:g}h, so every GUI run and smoke test is denied. "
            f"Fix on the Mac mini: {holder['fix']}")


def _proc_info(pid):
    """-> (ppid, executable) for `pid`, or (None, None) if unknown."""
    try:
        proc = subprocess.run(["ps", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
                              capture_output=True, text=True, timeout=5)
        ppid, _, comm = proc.stdout.strip().partition(" ")
        if proc.returncode == 0 and ppid.isdigit():
            return int(ppid), comm.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        with open(f"/proc/{pid}/stat") as sf:
            stat = sf.read()
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        return int(stat[stat.rindex(")") + 2:].split()[1]), comm
    except (OSError, ValueError, IndexError):
        return None, None


def _reclaimable(pid):
    """-> (how, executable) when `pid` is an orphaned allow-listed GUI daemon."""
    ppid, exe = _proc_info(pid)
    how = RECLAIMABLE.get(os.path.basename(exe or ""))
    if ppid != 1 or how is None:
        return None, None
    return how, exe


def _reclaim(pid, cmd, led=None):
    """Release the lock from an orphaned allow-listed GUI daemon and re-take it.
    -> the locked fd, or None (holder not eligible, or it kept the lock)."""
    how, exe = _reclaimable(pid)
    if how is None:
        return None
    if how == "adb kill-server":
        adb = exe if os.path.isabs(exe) else (shutil.which("adb") or exe)
        try:
            subprocess.run([adb, "kill-server"], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    fd = _wait_for_lock(RECLAIM_WAIT if how != "SIGTERM" else 0)
    if fd is None and _reclaimable(pid)[0] is not None:   # re-verify before signalling
        how = how + " + SIGTERM" if how != "SIGTERM" else how
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        fd = _wait_for_lock(RECLAIM_WAIT)
    if fd is None:
        return None
    _clear_lock_alert_markers()
    if led is not None:
        try:
            led.event("desktop_lock_reclaimed",
                      detail={"pid": pid, "cmd": cmd, "exe": exe, "how": how})
        except Exception:
            pass
    return fd


def _wait_for_lock(seconds):
    deadline = time.monotonic() + seconds
    while True:
        fd = _open_lock()
        if fd is not None or time.monotonic() >= deadline:
            return fd
        time.sleep(0.1)


class _StateLedger:
    """Opens the state ledger only when an event is logged (CLI reclaims)."""

    def event(self, kind, **kw):
        from .ledger import Ledger
        led = Ledger(config.DB_PATH)
        try:
            led.event(kind, **kw)
        finally:
            led.close()


def _acquire(cfg, led=None):
    """Take the lock, reclaiming it from an orphaned GUI daemon if needed;
    raise Deferred naming any other holder."""
    fd = _open_lock()
    if fd is not None:
        return fd
    pid, cmd = _who_holds_lock()
    if pid is None:
        raise _lock_busy()
    fd = _reclaim(pid, cmd, led)
    if fd is not None:
        return fd
    _send_lock_alert(cfg if cfg is not None else config.load(), pid, cmd)
    raise _lock_busy(pid, cmd)


def run_check(minutes, window, scheduled=False, probe=None, now=None, cfg=None, led=None):
    """Advisory: lock available + gate open; reserves nothing. May reclaim the
    lock from an orphaned GUI daemon (logged to `led` when given)."""
    os.close(_acquire(cfg, led))
    _clear_lock_alert_markers()
    return check(minutes, window, scheduled, probe, now)


def run_command(argv, minutes, window, scheduled=False, probe=None, now=None, cfg=None,
                led=None):
    """Lock, check, run `argv` in the foreground with the display held awake and
    the session monitored, return its exit status."""
    fd = _acquire(cfg, led)
    child = helper = None
    old = {}

    def on_signal(n, _frame):
        if child is None:
            raise SystemExit(128 + n)
        if child.poll() is None:
            child.send_signal(n)

    try:
        _clear_lock_alert_markers()
        _check(minutes, window, scheduled, probe, now, None, None)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            old[s] = signal.signal(s, on_signal)
        helper = keep_awake()
        wake_display()
        time.sleep(WAKE_SETTLE)
        if probe_session():
            raise Deferred("locked: the screen stayed locked after waking the display")
        probe_automation()
        command = _launcher_argv(argv)
        # The wrapper alone holds the lock; the child gets no copy of the fd, so
        # a daemon it starts (adb) cannot keep the lock after we exit.
        try:
            child = subprocess.Popen(command, close_fds=True)
        except OSError as e:
            code = 127 if isinstance(e, FileNotFoundError) else 126
            print(f"mahler desktop: failed to launch {argv[0]!r}: {e.strerror or e}",
                  file=sys.stderr)
            return code
        status = None
        while status is None:
            try:
                status = child.wait(timeout=MONITOR_INTERVAL)
            except subprocess.TimeoutExpired:
                pass
            except InterruptedError:
                continue
            # Also after exit: the shield may have returned since the last poll.
            lost = _session_lost(helper)
            if lost:
                _stop_tree(child)
                raise Deferred(f"{RUNNING_PHASE} {lost} during the command; "
                               "it did not complete under the gate")
        code = 128 - status if status < 0 else status
        if code:
            print(f"mahler desktop: command ran and exited {code}", file=sys.stderr)
        return code
    finally:
        try:
            if child is not None:
                _stop_tree(child)
            release_awake(helper)
        finally:
            for s, h in old.items():
                signal.signal(s, h)
            os.close(fd)


def main(argv, cfg=None, probe=None, now=None):
    """Entry for `mahler desktop ...`; returns the process exit status."""
    argv = list(argv)
    command = None
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="mahler desktop", add_help=True,
                                 description="gate GUI-driving work on the mini being idle (D40)")
    ap.add_argument("mode", nargs="?", choices=("run",), help="run: lock, check, then run -- CMD")
    ap.add_argument("--project")
    ap.add_argument("--scheduled", action="store_true",
                    help="also require the preferred window (gui_window)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return EX_OK if e.code in (0, None) else EX_INVALID
    if a.mode == "run":
        if not command:
            print("mahler desktop: run needs a command after --", file=sys.stderr)
            return EX_INVALID
    elif command is not None:
        print("mahler desktop: a command needs `run`", file=sys.stderr)
        return EX_INVALID
    try:
        minutes, window = settings(cfg if cfg is not None else config.load(), a.project)
    except ValueError as e:
        print(f"mahler desktop: {e}", file=sys.stderr)
        return EX_INVALID
    try:
        if a.mode == "run":
            return run_command(command, minutes, window, a.scheduled, probe, now, cfg,
                               _StateLedger())
        print(run_check(minutes, window, a.scheduled, probe, now, cfg, _StateLedger()))
        return EX_OK
    except Deferred as e:
        print(f"mahler desktop: {DENIED_MARKER} {e}", file=sys.stderr)
        return EX_DEFERRED
