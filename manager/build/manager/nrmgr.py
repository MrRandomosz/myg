#!/usr/bin/env python3
"""nrmgr: ATL WebOS without root - the manager's web server (stdlib only, runs jailed as the manager app's user).

While the manager app is open it serves a page on port 8792 (phone or PC on the same network, PIN on the TV screen):
add an Android app (APK by URL or file upload), list and remove the installed ones. Each Android app becomes its own
webOS developer app (io.github.sarahahzub.webosatl.app.<name>): the APK, its icon and a bin/run that starts the manager's shared
runtime (<manager>/rt). The IPK is built here and installed with appInstallService/dev/install through luna-send-pub
(a developer app may install and remove developer apps). Status lines for the TV window go to run/status.txt.
Problem reports (report.py): each app's card has "Get report" (a zip of its last 3 runs' logs, private details
blanked), "Copy summary" and an "Extra logging" switch (stays on until turned off); the TV window shows a QR code of the page (run/qr.png).
"""
import glob
import hashlib
import http.server
import io
import json
import os
import random
import re
import secrets
import shlex
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request

D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the manager app folder
sys.path.insert(0, os.path.join(D, "bin"))
import apkinfo  # noqa: E402
import bundleapk  # noqa: E402
import report  # noqa: E402

MANAGER_ID = os.path.basename(D)
APPS = os.path.dirname(D)
PREFIX = "io.github.sarahahzub.webosatl.app."
# the earlier IDs (org.webosatl.nr*, then io.github.sarahahzub.webosatl.nr*): this manager can't run their apps, so
# they are listed as leftovers
LEGACY_PREFIXES = ("org.webosatl.nrapp.", "io.github.sarahahzub.webosatl.nrapp.")
LEGACY_MANAGER_IDS = ("org.webosatl.nr", "io.github.sarahahzub.webosatl.nr")
RUN = os.path.join(D, "run")
WORK = os.path.join(RUN, "work")
STATUS = os.path.join(RUN, "status.txt")
LOG = os.path.join(RUN, "nrmgr.log")
PORT = int(os.environ.get("NRMGR_PORT", "8792"))
MAX_APK = 400 << 20
# The page is plain HTTP on the home network, so what a listener there could pick up is kept short-lived: the PIN
# is new at every start of the manager (shown on the TV), and the login cookie is valid only until the manager
# closes. PIN lockout: the PIN is 4 digits, so 5 wrong PINs in a row lock PIN entry for 10 minutes. The counter is
# kept in run/pin-fails (count and time of the last failure) so a restart doesn't reset it; a correct PIN does.
PIN_MAX_FAILS = 5
PIN_LOCK_SECONDS = 600
PIN_FAILS_FILE = os.path.join(RUN, "pin-fails")
_pin_lock = threading.Lock()
lock = threading.Lock()
busy = {"what": ""}
NAMES = {"from_url": "installing from a link", "from_upload": "installing an uploaded APK", "remove_app": "removing an app", "rebuild_app": "updating an app", "storage_move": "moving storage", "claim_usb_drive": "claiming a USB drive", "install_runtime_to_usb": "installing the ATL runtime on USB", "remove_all_apps": "removing all apps", "remove_legacy": "removing a leftover"}


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > (1 << 20):  # keep it bounded: 1 MB + the previous 1 MB
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def status(msg):
    log("status:", msg)
    try:
        lines = open(STATUS).read().splitlines()[-5:] if os.path.exists(STATUS) else []
    except OSError:
        lines = []
    lines.append(time.strftime("%H:%M ") + msg)
    tmp = STATUS + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write("\n".join(lines[-6:]) + "\n")
        os.replace(tmp, STATUS)
    except OSError as e:  # flash full: the page must still work
        log("status not written:", e)


def tv_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "?"


_pin = {"v": None}


def pin():
    """this run's PIN: a new one at the first call of each manager start, written to run/pin for the TV screen"""
    if _pin["v"] is None:
        v = "%04d" % random.SystemRandom().randrange(10000)
        p = os.path.join(RUN, "pin")
        with open(p + ".tmp", "w") as f:
            f.write(v)
        os.replace(p + ".tmp", p)
        _pin["v"] = v
    return _pin["v"]


def pin_fail_state():
    """(fails, locked_until_epoch): consecutive wrong PINs and when the lock ends (0 when not locked)"""
    try:
        n, last = open(PIN_FAILS_FILE).read().strip().split()
        n = int(n)
        last = float(last)
    except (OSError, ValueError):
        return 0, 0
    if n >= PIN_MAX_FAILS and time.time() - last < PIN_LOCK_SECONDS:
        return n, last + PIN_LOCK_SECONDS
    if n >= PIN_MAX_FAILS:  # lock expired: the next wrong PIN starts a fresh count
        return 0, 0
    return n, 0


def pin_fail_record(ok):
    """record a PIN attempt: a correct PIN clears the counter, a wrong one counts up"""
    with _pin_lock:
        n, _ = pin_fail_state()
        if ok:
            try:
                os.remove(PIN_FAILS_FILE)
            except OSError:
                pass
            return 0
        n += 1
        try:
            with open(PIN_FAILS_FILE, "w") as f:
                f.write("%d %d" % (n, int(time.time())))
        except OSError:
            pass
        return n


def lunapub_until(uri, payload, done, timeout=300, poll=None):
    """subscribe and read replies until done(text so far) is true (the install/remove finished), poll() is true
    (checked every 2 s: luna-send-pub may not flush its replies into a pipe) or the timeout"""
    args = ["luna-send-pub", "-n", "200", "-w", str(int(timeout * 1000)), uri, json.dumps(payload)]
    out = []
    try:
        pr = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, start_new_session=True)
    except Exception as e:
        return "error: %r" % (e,)

    def kill():
        try:
            os.killpg(pr.pid, 9)
        except OSError:
            pass
    t = threading.Timer(timeout, kill)
    t.start()
    if poll:
        def watch():
            hit = None
            while pr.poll() is None:
                time.sleep(2)
                if poll():
                    hit = hit or time.time()
                    if time.time() - hit >= 6:  # files are there; give appinstalld a moment to register the app
                        kill()
                        return
        threading.Thread(target=watch, daemon=True).start()
    try:
        for line in pr.stdout:
            out.append(line)
            if done("".join(out)):
                break
    finally:
        t.cancel()
        kill()
        pr.wait()
    return "".join(out)


def lunapub(uri, payload, n=1, wait_ms=0, timeout=60):
    args = ["luna-send-pub", "-n", str(n)]
    if wait_ms:
        args += ["-w", str(wait_ms)]
    args += [uri, json.dumps(payload)]
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, universal_newlines=True)
        return r.stdout
    except Exception as e:
        return "error: %r" % (e,)


# ------------------------------------------------------------------ apps
def installed():
    out = []
    for d in sorted(os.listdir(APPS)):
        if not d.startswith(PREFIX):
            continue
        conf = {}
        try:
            for line in open(os.path.join(APPS, d, "apk.conf")):
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    conf[k] = v
        except OSError:
            pass
        try:
            title = json.load(open(os.path.join(APPS, d, "appinfo.json"))).get("title", d)
        except (OSError, ValueError):
            title = d
        st = read_settings(d)
        try:
            size = os.path.getsize(os.path.join(APPS, d, "app.apk"))
        except OSError:
            size = 0
        out.append({"id": d, "title": title, "pkg": conf.get("PKG", ""), "leanback": conf.get("LEANBACK") == "1",
                    "dpad": st.get("DPAD") or ("keys" if conf.get("DPAD") == "keys" else "mouse"),
                    "scroll": st.get("DPADSCROLL") if st.get("DPADSCROLL") in ("1", "3", "5") else "3",
                    "root_sched": st.get("ROOT_SCHED") if st.get("ROOT_SCHED") in ("system", "performance", "balanced", "eco", "adaptive") else "system",
                    "background": st.get("BACKGROUND") if st.get("BACKGROUND") in ("close", "keep", "auto") else "close",
                    "timing": st.get("TIMING", "1") != "0",
                    "profile": st.get("PROFILE") if st.get("PROFILE") in ("tv", "phone", "compat", "custom") else "auto",
                    "cursor": st.get("SOFTCURSOR", "1") != "0", "hw": st.get("HWDEC", "1") != "0", "skia": {"0": "off", "1": "on"}.get(st.get("SKIA"), "gpu"),
                    "av": "old" if st.get("ENV_ATL_AV_MODE", "B").upper() != "B" else "new",
                    "mb": round(size / 1048576.0, 1),
                    "ver": app_version(d) or "",
                    "xl": report.extra_requested(os.path.join(APPS, d, "run")),
                    "xl_once": not launcher_keeps_extra(d),
                    "usb": app_usb_state(d),
                    "usb_cache_bad": _usb_cache_has_zero_bytes(os.path.join(APPS, d))})
    return out



_perf_lock = threading.Lock()
_perf_cpu_prev = {}
_perf_pid_prev = {}


def _proc_cpu_ticks(proc_root):
    try:
        with open(os.path.join(proc_root, "stat"), "r") as f:
            fields = f.readline().split()
        if not fields or fields[0] != "cpu":
            return None
        # user, nice, system, idle, iowait, irq, softirq and steal; guest is already in user/nice.
        values = [int(x) for x in fields[1:9]]
        if len(values) < 4:
            return None
        return sum(values), values[3] + (values[4] if len(values) > 4 else 0)
    except (OSError, ValueError, IndexError):
        return None


def _proc_memory(proc_root):
    values = {}
    try:
        with open(os.path.join(proc_root, "meminfo"), "r") as f:
            for line in f:
                m = re.match(r"^(MemTotal|MemAvailable|MemFree|Buffers|Cached|SwapTotal|SwapFree):\s+(\d+)\s+kB", line)
                if m:
                    values[m.group(1)] = int(m.group(2))
    except OSError:
        return {"total_mb": None, "available_mb": None, "used_mb": None, "used_percent": None,
                "swap_total_mb": None, "swap_used_mb": None}
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if available is None:
        available = sum(values.get(k, 0) for k in ("MemFree", "Buffers", "Cached"))
    if not total:
        return {"total_mb": None, "available_mb": None, "used_mb": None, "used_percent": None,
                "swap_total_mb": None, "swap_used_mb": None}
    used = max(0, total - available)
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    return {"total_mb": round(total / 1024), "available_mb": round(available / 1024),
            "used_mb": round(used / 1024), "used_percent": round(used * 100.0 / total, 1),
            "swap_total_mb": round(swap_total / 1024),
            "swap_used_mb": round(max(0, swap_total - swap_free) / 1024)}


def _memory_pressure(proc_root):
    """Linux PSI memory pressure, when the TV kernel exports it; absent is not treated as zero."""
    result = {"available": False, "some_avg10": None, "some_avg60": None, "some_avg300": None,
              "full_avg10": None, "full_avg60": None, "full_avg300": None}
    try:
        with open(os.path.join(proc_root, "pressure", "memory"), "r") as f:
            for line in f:
                fields = line.split()
                if not fields or fields[0] not in ("some", "full"):
                    continue
                prefix = fields[0]
                for token in fields[1:]:
                    if "=" not in token:
                        continue
                    key, value = token.split("=", 1)
                    if key in ("avg10", "avg60", "avg300"):
                        try:
                            result[prefix + "_" + key] = float(value)
                            result["available"] = True
                        except ValueError:
                            pass
    except OSError:
        pass
    return result


def _read_proc_process(proc_root, pid, total_cpu_ticks=None):
    """Read a single process snapshot without invoking ps/top or walking smaps."""
    base = os.path.join(proc_root, str(pid))
    try:
        with open(os.path.join(base, "status"), "r", errors="replace") as f:
            values = {}
            for line in f:
                if ":" in line:
                    key, value = line.split(":", 1)
                    values[key] = value.strip()
        def kb(name):
            m = re.match(r"(\d+)\s+kB", values.get(name, ""))
            return round(int(m.group(1)) / 1024, 1) if m else None
        with open(os.path.join(base, "stat"), "r") as f:
            statline = f.read()
        stat_fields = statline[statline.rfind(")") + 2:].split() if ")" in statline else []
        nice = int(stat_fields[16]) if len(stat_fields) > 16 and stat_fields[16].lstrip("-").isdigit() else None
        cpu_ticks = None
        if len(stat_fields) > 12:
            try:
                cpu_ticks = int(stat_fields[11]) + int(stat_fields[12])
            except ValueError:
                pass
        cpu_percent = None
        if cpu_ticks is not None and total_cpu_ticks is not None:
            with _perf_lock:
                previous = _perf_pid_prev.get(os.path.abspath(proc_root) + ":" + str(pid))
                _perf_pid_prev[os.path.abspath(proc_root) + ":" + str(pid)] = (cpu_ticks, total_cpu_ticks)
            if previous and total_cpu_ticks > previous[1] and cpu_ticks >= previous[0]:
                cpu_percent = round((cpu_ticks - previous[0]) * 100.0 / (total_cpu_ticks - previous[1]), 1)
        return {"pid": int(pid), "rss_mb": kb("VmRSS"), "vsize_mb": kb("VmSize"),
                "threads": int(values["Threads"]) if values.get("Threads", "").isdigit() else None,
                "state": values.get("State", "?").split()[0], "nice": nice,
                "cpu_percent": cpu_percent}
    except (OSError, ValueError):
        return None


def _read_recent_log(run_dir, filename, limit=32768):
    try:
        path = os.path.join(run_dir, filename)
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - limit))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _log_pid(log_text, pattern):
    found = None
    for line in log_text.splitlines():
        m = re.search(pattern, line)
        if m:
            try:
                found = int(m.group(1))
            except ValueError:
                pass
    return found


def _video_diagnostics(run_dir):
    """Parse atlvdec's periodic frame-pacing counters; no extra work is done by the decoder."""
    log_text = _read_recent_log(run_dir, "vdec.log", 65536)
    result = {"running_log": bool(log_text), "codec": None, "fps": None, "feeds": None,
              "avg_frame_gap_ms": None, "max_frame_gap_ms": None, "gaps_over_50ms": None,
              "late_frames_over_10ms": None, "frames_without_due_time": None}
    for line in log_text.splitlines():
        if "OPEN codec=" in line:
            m = re.search(r"OPEN codec=([^ ]+).*? fps ([0-9.]+)", line)
            if m:
                result["codec"] = m.group(1)
                try:
                    result["fps"] = float(m.group(2))
                except ValueError:
                    pass
        if "pacing:" in line:
            m = re.search(r"pacing:\s+(\d+) feeds, gap avg ([0-9.]+) max ([0-9.]+) ms, (\d+) gaps > 50 ms;.*?, (\d+) late > 10 ms, (\d+) without due", line)
            if m:
                result.update({"feeds": int(m.group(1)), "avg_frame_gap_ms": float(m.group(2)),
                               "max_frame_gap_ms": float(m.group(3)), "gaps_over_50ms": int(m.group(4)),
                               "late_frames_over_10ms": int(m.group(5)),
                               "frames_without_due_time": int(m.group(6))})
    return result


def _app_process_metrics(app, proc_root, total_cpu_ticks=None):
    """Track ATL plus its per-app video helper; process RSS is reported separately from system memory."""
    run_dir = os.path.join(APPS, app["id"], "run")
    app_dir = os.path.join(APPS, app["id"])
    nr_log = _read_recent_log(run_dir, "nr.log", 32768)
    main_pid = _log_pid(nr_log, r"\bATL pid (\d+)\b")
    if not main_pid:
        return {"id": app["id"], "title": app.get("title", app["id"]), "running": False}
    base = os.path.join(proc_root, str(main_pid))
    try:
        with open(os.path.join(base, "cmdline"), "rb") as f:
            argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        expected_apk = os.path.realpath(os.path.join(app_dir, "app.apk"))
        if not any(arg.endswith(".apk") and os.path.realpath(arg) == expected_apk for arg in argv):
            return {"id": app["id"], "title": app.get("title", app["id"]), "running": False}
    except OSError:
        return {"id": app["id"], "title": app.get("title", app["id"]), "running": False}
    main = _read_proc_process(proc_root, main_pid, total_cpu_ticks)
    if not main:
        return {"id": app["id"], "title": app.get("title", app["id"]), "running": False}
    helpers = []
    helper_specs = (
        ("window helper", r"\bwindow helper pid (\d+)\b", os.path.realpath(os.path.join(D, "bin", "xdgshim"))),
        ("video decoder", r"\bhardware video helper pid (\d+)\b", os.path.realpath(os.path.join(app_dir, "bin", "run"))),
    )
    for label, pattern, expected_exe in helper_specs:
        pid = _log_pid(nr_log, pattern)
        if not pid or pid == main_pid:
            continue
        try:
            exe = os.path.realpath(os.path.join(proc_root, str(pid), "exe"))
            with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
            if exe != expected_exe and expected_exe not in argv:
                continue
        except OSError:
            continue
        metrics = _read_proc_process(proc_root, pid, total_cpu_ticks)
        if metrics:
            metrics["role"] = label
            helpers.append(metrics)
    helper_rss = sum(p.get("rss_mb") or 0 for p in helpers)
    helper_cpu = sum(p.get("cpu_percent") or 0 for p in helpers) if helpers else None
    shown_text = _read_recent_log(run_dir, "window.shown", 1024) or _read_recent_log(run_dir, "cbe/owner.shown", 1024)
    shown_match = re.search(r"shown\s+([0-9]+(?:\.[0-9]+)?)", shown_text)
    begin_match = re.search(r"startup benchmark: launch begin uptime=([0-9]+(?:\.[0-9]+)?)", nr_log)
    first_focus_ms = None
    timing_enabled = app.get("timing", True)
    if timing_enabled and shown_match and begin_match:
        first_focus_ms = max(0.0, round((float(shown_match.group(1)) - float(begin_match.group(1))) * 1000.0, 1))
    launch_parts = {}
    if timing_enabled:
        for name in ("wayland socket ready", "ATL process spawned"):
            m = re.search(r"startup benchmark: " + re.escape(name) + r" ms=(\d+(?:\.\d+)?)", nr_log)
            if m:
                launch_parts[name.replace(" ", "_")] = float(m.group(1))
    cpu_all = main.get("cpu_percent")
    if helper_cpu is not None:
        cpu_all = round((cpu_all or 0) + helper_cpu, 1)
    return {"id": app["id"], "title": app.get("title", app["id"]), "running": True,
            "rss_mb": main.get("rss_mb"), "helper_rss_mb": round(helper_rss, 1),
            "process_rss_mb": round((main.get("rss_mb") or 0) + helper_rss, 1),
            "vsize_mb": main.get("vsize_mb"), "threads": main.get("threads"),
            "total_threads": main.get("threads", 0) + sum(p.get("threads") or 0 for p in helpers),
            "state": main.get("state"), "nice": main.get("nice"),
            "cpu_percent": cpu_all, "helper_processes": helpers, "helper_process_count": len(helpers),
            "first_focus_ms": first_focus_ms, "launch_phases_ms": launch_parts,
            "video": _video_diagnostics(run_dir)}


def performance_status(apps=None, proc_root="/proc"):
    """Low-cost TV snapshot with per-app decoder RSS, memory PSI and hardware-video pacing telemetry."""
    apps = installed() if apps is None else apps
    cpu = _proc_cpu_ticks(proc_root)
    cpu_percent = None
    if cpu is not None:
        with _perf_lock:
            previous = _perf_cpu_prev.get(proc_root)
            _perf_cpu_prev[proc_root] = cpu
        if previous and cpu[0] > previous[0]:
            total_delta = cpu[0] - previous[0]
            idle_delta = max(0, cpu[1] - previous[1])
            cpu_percent = round(max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta)), 1)
    mem = _proc_memory(proc_root)
    total_ticks = cpu[0] if cpu is not None else None
    processes = [_app_process_metrics(a, proc_root, total_ticks) for a in apps]
    active = [a for a in processes if a.get("running")]
    return {"cpu_percent": cpu_percent, "memory": mem, "memory_pressure": _memory_pressure(proc_root),
            "running_apps": active, "running_count": len(active), "sampled_at": int(time.time())}

# Optional Root Edition bridge. Homebrew Channel owns the privilege boundary; ATL invokes only a fixed,
# allow-listed helper action. Android application processes are never launched as root.
ROOT_ACTIONS = frozenset(("status", "install", "enable", "disable", "uninstall", "usb-exec"))


def root_control(action, value=None):
    if action not in ROOT_ACTIONS:
        return False, "unknown root action", {}
    if action == "usb-exec":
        if not isinstance(value, str) or not re.fullmatch(r"/tmp/usb/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", value):
            return False, "invalid USB mount point", {}
    script = os.path.join(D, "bin", "atl-root-agent.sh")
    if not os.path.isfile(script):
        return False, "Root Edition helper is missing; reinstall the ATL manager package", {"available": "0"}
    command = "/bin/sh %s %s%s" % (shlex.quote(script), action,
                                      (" " + shlex.quote(value)) if action == "usb-exec" else "")
    raw = lunapub("luna://org.webosbrew.hbchannel.service/exec", {"command": command}, n=1,
                  wait_ms=12000, timeout=15)
    response = None
    decoder = json.JSONDecoder()
    for pos, char in enumerate(raw):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(raw[pos:])
        except ValueError:
            continue
        if isinstance(candidate, dict) and any(k in candidate for k in ("stdoutString", "stderrString", "error", "returnValue")):
            response = candidate
    if response is None:
        return False, (raw.strip() or "Homebrew Channel root execution service did not respond")[-500:], {"available": "0"}
    stdout = str(response.get("stdoutString") or "")
    stderr = str(response.get("stderrString") or "")
    details = {}
    for line in stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if re.fullmatch(r"[A-Za-z0-9_]+", key):
            details[key] = value[:300]
    service_error = str(response.get("error") or "")
    success = details.get("ATLROOT_OK") == "1" and not service_error and response.get("returnValue") is not False
    message = details.get("message") or stderr.strip() or service_error or ("Root operation completed" if success else "Root operation failed")
    if success and action in ("disable", "uninstall"):
        changed = _reset_auto_backgrounds()
        if changed:
            message = (message + "; Auto background settings reset to Close")
    return success, message[:500], details


def app_version(appid):
    try:
        return json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("version")
    except (OSError, ValueError):
        return None


def read_settings(appid):
    st = {}
    try:
        for line in open(os.path.join(APPS, appid, "run", "settings.conf")):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                st[k] = v
    except OSError:
        pass
    return st


def _reset_auto_backgrounds():
    """Turn Auto retention off when its root supervisor is disabled or removed."""
    changed = 0
    try:
        app_ids = os.listdir(APPS)
    except OSError:
        return changed
    for appid in app_ids:
        if not appid.startswith(PREFIX) or "/" in appid:
            continue
        if read_settings(appid).get("BACKGROUND") == "auto":
            ok, _ = set_settings(appid, background="close")
            changed += int(ok)
    return changed


def _timing_setting(value):
    """Normalize the UI/API startup-timing switch without treating arbitrary strings as 'off'."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if value in ("on", "1", "true"):
        return "1"
    if value in ("off", "0", "false"):
        return "0"
    return None


def set_settings(appid, dpad=None, cursor=None, hw=None, skia=None, av=None, scroll=None, root_sched=None, background=None, timing=None):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    if background == "auto":
        root_ok, _, root_details = root_control("status")
        if not root_ok or root_details.get("agent") != "running":
            return False, "Auto reclaim requires the Root Edition supervisor to be running"
    st = read_settings(appid)
    if dpad in ("keys", "mouse"):
        st["DPAD"] = dpad
    if scroll in ("1", "3", "5"):
        st["DPADSCROLL"] = scroll
    if root_sched in ("system", "performance", "balanced", "eco", "adaptive"):
        st["ROOT_SCHED"] = root_sched
    if background in ("close", "keep", "auto"):
        st["BACKGROUND"] = background
    timing_value = _timing_setting(timing)
    if timing_value is not None:
        st["TIMING"] = timing_value
    if cursor is not None:
        st["SOFTCURSOR"] = "1" if cursor else "0"
    if hw is not None:
        st["HWDEC"] = "1" if hw else "0"
    if skia is not None:  # "off", "on" (Skia on the CPU), "gpu" (Skia on the GPU when GTK renders with GL); a bool from older pages
        st["SKIA"] = "gpu" if skia == "gpu" else ("1" if skia in (True, "on") else "0")
    # the A/V pipeline: "new" sends the app's sound into the hardware video's pipeline, one clock for both
    # (ATL_AV_MODE=B, atlvdec's Mode B); "old" plays it through PulseAudio beside the video (Mode A). New is the
    # default (general.conf); both are written out, so an app whose launcher predates general.conf gets its choice
    if av == "new":
        st["ENV_ATL_AV_MODE"] = "B"
    elif av == "old":
        st["ENV_ATL_AV_MODE"] = "A"
    if (dpad in ("keys", "mouse") or scroll in ("1", "3", "5") or
            cursor is not None or hw is not None or skia is not None or av in ("old", "new")):
        st["PROFILE"] = "custom"
    st.pop("WEBVIEW", None)  # the old per-app WebView setting: WebViews always run on the TV's engine now
    p = os.path.join(APPS, appid, "run", "settings.conf")
    try:
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            f.write("".join("%s=%s\n" % kv for kv in sorted(st.items())))
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if root_sched in ("system", "performance", "balanced", "eco", "adaptive"):
        return True, "saved: app launch settings apply next start; Root Edition applies CPU priority on its next scan"
    return True, "saved: applies the next time the app starts"


PROFILE_PRESETS = {
    # Lean-back TV apps: native D-pad focus and the standard ATL GPU/video paths.
    "tv": {"DPAD": "keys", "SOFTCURSOR": "0", "HWDEC": "1", "SKIA": "gpu",
           "ENV_ATL_AV_MODE": "B", "DPADSCROLL": "3"},
    # Phone-style apps: Magic Remote pointer, while retaining GPU drawing and hardware video.
    "phone": {"DPAD": "mouse", "SOFTCURSOR": "1", "HWDEC": "1", "SKIA": "gpu",
              "ENV_ATL_AV_MODE": "B", "DPADSCROLL": "3"},
    # Compatibility: keep movement as configured, use GTK drawing and the older A/V route.
    "compat": {"HWDEC": "1", "SKIA": "0", "ENV_ATL_AV_MODE": "A"},
}


def set_profile(appid, profile):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    if profile not in PROFILE_PRESETS:
        return False, "unknown performance profile"
    st = read_settings(appid)
    st.update(PROFILE_PRESETS[profile])
    st["PROFILE"] = profile
    p = os.path.join(APPS, appid, "run", "settings.conf")
    try:
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            f.write("".join("%s=%s\n" % kv for kv in sorted(st.items())))
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except OSError as e:
        return False, "cannot save (%s)" % e
    return True, "profile saved: applies the next time the app starts"


# ---------------------------------------------------------------- general settings (all apps)
# run/general.conf: the page's General settings. Every app's launcher reads its ENV_ lines before those of the app's
# apk.conf and settings.conf, so an app's own setting wins. Written at the manager's start (defaults) and by the page.
GENERAL = os.path.join(RUN, "general.conf")
# memguard: ATLMemoryGuard closes an app when the TV is about to run out of memory (below 10 MB free, or falling fast
# towards it), before webOS restarts the TV. On by default, at 10 MB (the runtime's own level is 20 MB): low enough
# that an app with a burst of memory (4K video) keeps running, still a margin before the TV restarts.
MEMGUARD_MB = 10
GENERAL_DEFAULTS = {"memguard": "on"}


def read_general():
    g = dict(GENERAL_DEFAULTS)
    try:
        for line in open(GENERAL):
            if line.startswith("MEMGUARD="):
                g["memguard"] = "on" if line.strip().endswith("=1") else "off"
    except OSError:
        pass
    return g


def _general_text(g):
    on = g.get("memguard") == "on"
    return ("# written by the ATL WebOS manager (General settings); every app's launcher reads the ENV_ lines\n"
            "# before the app's own settings, so a setting made on an app wins\n"
            "MEMGUARD=%d\n"
            "# the new A/V pipeline (Mode B) for every app; an app set to Old has ENV_ATL_AV_MODE=A of its own\n"
            "ENV_ATL_AV_MODE=B\n"
            "# memory guard: close an app below this many MB free on the TV (0 = never)\n"
            "ENV_ATL_LOWMEM_EXIT_MB=%d\n" % (1 if on else 0, MEMGUARD_MB if on else 0))


def write_general(g):
    text = _general_text(g)
    try:
        if open(GENERAL).read() == text:
            return True
    except OSError:
        pass
    try:
        tmp = GENERAL + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)  # read by the apps (other users)
        os.replace(tmp, GENERAL)
        return True
    except OSError as e:
        log("general settings not saved:", repr(e))
        return False


def set_general(memguard=None):
    g = read_general()
    if memguard in ("on", "off"):
        g["memguard"] = memguard
    if not write_general(g):
        return False, "cannot save the general settings"
    return True, "saved: applies the next time each app starts"


def rebuild_app(appid):
    """build the app's IPK again from its installed APK (new launcher script, icon, splash). The APK is read in
    place: it is in the IPK before the install replaces the app folder. A rebuild invalidates the ART cache
    (new APK), so an app on USB moves home first (rule 2): ART would otherwise recompile onto the USB drive
    and write 0-byte cache files. After the rebuild, launch once and offer the move again."""
    apk = os.path.join(APPS, appid, "app.apk")
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.exists(apk):
        return False, "unknown app"
    on_usb, ok, drive = app_usb_state(appid)
    if on_usb and not ok:
        return False, "this app's data is on the USB drive %s, which is not connected — reconnect it to reinstall" % (drive or "?")
    if on_usb:
        good, msg = move_app_to_internal(appid)
        if not good:
            return False, "cannot rebuild: the app's data could not be moved back from USB (%s)" % msg
    os.makedirs(WORK, exist_ok=True)
    # Reinstall gives the GPU another try: run/gpu-off (set when the app ended within a minute on the GPU) stayed
    # after a reinstall, and only removing the app (and its data) cleared it (issue #17)
    gpu_off = os.path.join(APPS, appid, "run", "gpu-off")
    if os.path.exists(gpu_off):
        try:
            os.remove(gpu_off)
            log("rebuild %s: GPU on again (run/gpu-off removed)" % appid)
        except OSError:
            pass
    return install_apk(apk, appid)


def free_mb():
    try:
        st = os.statvfs(RUN)
        return st.f_bavail * st.f_frsize >> 20
    except OSError:
        return None


def room_for(apk_path, apk_external=False):
    """None if the TV has room to build, install and prepare this APK, else the message for the page. Counted: the
    IPK in run/work and the app folder (twice the APK), the native libraries and the verified dex the preparation
    writes (prepare_app: what the first start used to add), the shared runtime cache once, and a margin."""
    apk = os.path.getsize(apk_path)
    try:
        _libs, nlib, ndex = _apk_parts(apk_path)
    except Exception:
        nlib, ndex = 0, apk
    shared = 0 if _shared_dir_ok(os.path.join(SHARED, _stamp_key(prep_stamp()))) else 10 << 20
    # USB-first mode keeps app.apk on the same external drive as the ART runtime. The TV still needs room
    # for unpacked native libraries, prepared DEX, shared caches and the small wrapper IPK.
    need = (((0 if apk_external else 2 * apk) + nlib + ndex + shared) >> 20) + 20
    free = free_mb()
    if free is not None and free < need:
        return ("not enough free space on the TV: this app needs about %d MB once installed and prepared, %d MB free. "
                "Uninstall an app first" % (need, free))
    return None


# ------------------------------------------------------------------ install-time preparation
# An app's first start used to add about its APK's size again: the native libraries unpacked from the APK
# (run/data/app.apk_/lib) and ART's verified dex (run/home/.cache/art/arm: the app's classes.vdex and one copy of the
# runtime's own api-impl/ghax/gstub per app; SimpMusic 53 -> 105 MB). A full flash then failed the start, and a
# library cut short by it (SmartTube libj2v8.so) crashed every later start with SIGBUS. The install now does this
# work, so the space check above sees the real size: the libraries are written under a temporary name and renamed,
# the app's dex is compiled with the same dex2oat-nr call ART makes, and the runtime's jars are compiled once into
# run/artshared/<stamp> and linked from each app's cache. The cache keeps the runtime it was made for in .atl-prep;
# the app's run.sh drops prepared files of another runtime (after a manager update), and ART compiles them again
# as before. Apps installed by an older manager keep their own caches.
RT_JARS = ("api-impl.jar", "ghax.jar", "gstub.jar")
ATLNR = "/tmp/atlnr/atl"
RT_DEX_DIR = ATLNR + "/lib/art/../java/dex/android_translation_layer"
DEX2OAT_ARGS = ["--instruction-set=arm", "--instruction-set-features=-div,-atomic_ldrd_strd,-armv8a", "--host",
                "--boot-image=" + ATLNR + "/lib/art/../java/dex/art/oat/boot.art"]
SHARED = os.path.join(RUN, "artshared")
# run/data/app.apk_/.atl-libs: "<app.apk size> <app.apk mtime> <libraries>", written once every native library is
# unpacked. While it matches, the app's run.sh sets ATL_SKIP_NATIVES_EXTRACTION=1 (ATL otherwise opens the APK and
# walks all of its entries at every start to find libraries to copy).
LIBS_MARKER = ".atl-libs"


def prep_stamp():
    """the runtime a prepared cache belongs to, as the app's run.sh computes it: IMAGE name and boot image sizes"""
    def sz(rel):
        try:
            return str(os.path.getsize(os.path.join(D, "rt", "atl", "lib", "java", "dex", "art", "oat", "arm", rel)))
        except OSError:
            return ""
    try:
        name = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        name = ""
    return "%s %s %s" % (name, sz("boot.art"), sz("boot.oat"))


def _stamp_key(stamp):
    return hashlib.sha256(stamp.encode()).hexdigest()[:16]


def _art_name(dex_path, ext):
    """ART's cache file name for a dex location: the path without the leading /, / -> @, then @classes.<ext>"""
    return dex_path.lstrip("/").replace("/", "@") + "@classes." + ext


def _apk_parts(apk_path):
    """the native libraries ATL unpacks from the APK as (zip entry, target under the data dir) - armeabi-v7a, then
    armeabi ones not already there, as main.c's two extract_from_apk calls - and the bytes of those libraries and
    of the APK's dex files (a verify-only vdex holds about the dex)"""
    import zipfile
    libs, seen, nlib = [], set(), 0
    with zipfile.ZipFile(apk_path) as z:
        infos = z.infolist()
        for pre in ("lib/armeabi-v7a/", "lib/armeabi/"):
            for i in infos:
                if i.filename.startswith(pre) and not i.filename.endswith("/"):
                    t = "lib/" + i.filename[len(pre):]
                    if t not in seen:
                        seen.add(t)
                        libs.append((i.filename, t))
                        nlib += i.file_size
        ndex = sum(i.file_size for i in infos if re.match(r"classes\d*\.dex$", i.filename))
    return libs, nlib, ndex


def _mkdirs_world(path):
    """create path and its missing parents 0777: the app (another uid) adds its own files in them"""
    todo = []
    p = path
    while p and not os.path.isdir(p):
        todo.append(p)
        p = os.path.dirname(p)
    for p in reversed(todo):
        os.mkdir(p)
        os.chmod(p, 0o777)


def _atlnr_ours():
    """True if /tmp/atlnr/atl is (or now is) this manager's runtime: dex2oat-nr and the boot image are found there"""
    rt = os.path.realpath(os.path.join(D, "rt", "atl"))
    try:
        if not os.path.lexists(ATLNR):
            os.makedirs(os.path.dirname(ATLNR), exist_ok=True)
            os.symlink(os.path.join(D, "rt", "atl"), ATLNR)
    except OSError:
        pass
    return os.path.realpath(ATLNR) == rt


def _baseline_profile(apk_path):
    """the APK's baseline profile (assets/dexopt/baseline.prof, AGP 7+: the classes and methods its start runs)
    unpacked into WORK, or None"""
    import zipfile
    try:
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("assets/dexopt/baseline.prof")
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    if not data.startswith(b"pro\0") or len(data) > (16 << 20):
        return None
    os.makedirs(WORK, exist_ok=True)
    p = os.path.join(WORK, "baseline-%d.prof" % threading.get_ident())
    with open(p, "wb") as f:
        f.write(data)
    return p


def _dex2oat(dex_path, out_dir, profile=None):
    """compile one dex location into out_dir the way ART does at the first start (dex2oat-nr: verify filter; with
    a profile, speed-profile: the profile's methods are compiled to machine code, the rest is verified);
    True when both files are there, else nothing is left behind"""
    oat = os.path.join(out_dir, _art_name(dex_path, "dex"))
    vdex = os.path.join(out_dir, _art_name(dex_path, "vdex"))
    try:
        r = subprocess.run(["sh", ATLNR + "/bin/dex2oat-nr", "--dex-file=" + dex_path, "--oat-file=" + oat] + DEX2OAT_ARGS +
                           (["--profile-file=" + profile] if profile else []),
                           env={"PATH": "/usr/bin:/bin", "HOME": WORK}, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=600)
        ok = r.returncode == 0 and os.path.getsize(oat) > 0 and os.path.getsize(vdex) > 0
        if not ok:
            log("dex2oat", dex_path, "rc", r.returncode, r.stdout.decode("utf-8", "replace")[-400:])
    except (OSError, subprocess.SubprocessError) as e:
        log("dex2oat", dex_path, repr(e))
        ok = False
    if not ok:
        for f in (oat, vdex):
            try:
                os.remove(f)
            except OSError:
                pass
        return False
    for f in (oat, vdex):
        os.chmod(f, 0o644)
    return True


def _shared_dir_ok(d):
    try:
        return all(os.path.getsize(os.path.join(d, _art_name(RT_DEX_DIR + "/" + j, e))) > 0
                   for j in RT_JARS for e in ("dex", "vdex"))
    except OSError:
        return False


def _shared_rt(stamp):
    """run/artshared/<stamp key>: the runtime's jars compiled once for every app prepared under this runtime (older
    stamps are removed: their apps' run.sh drops the links and ART compiles again). None if it cannot be made."""
    key = _stamp_key(stamp)
    d = os.path.join(SHARED, key)
    if _shared_dir_ok(d):
        return d
    try:
        os.makedirs(SHARED, exist_ok=True)
        for n in os.listdir(SHARED):
            if n != key:
                _remove_tree(os.path.join(SHARED, n))
        tmp = d + ".tmp"
        _remove_tree(tmp)
        os.makedirs(tmp)
        for j in RT_JARS:
            if not _dex2oat(RT_DEX_DIR + "/" + j, tmp):
                _remove_tree(tmp)
                return None
        os.chmod(tmp, 0o755)
        os.rename(tmp, d)
        return d
    except OSError as e:
        log("shared runtime cache:", repr(e))
        return None


def _drop_stale_cache(cache):
    """prepare_app runs right after an install wrote app.apk, so a cache already there belongs to the previous
    app.apk (or runtime): ART would compile it again at the next start, verify-only. It goes now and is compiled
    here (with the baseline profile). A cache on USB (a symlink) is left alone. True if it was removed."""
    if os.path.islink(cache) or not os.path.isdir(cache):
        return False
    try:
        for n in os.listdir(cache):
            p = os.path.join(cache, n)
            if os.path.islink(p) or os.path.isfile(p):
                os.remove(p)
        os.rmdir(cache)
    except OSError as e:
        log("prepare: stale ART cache", cache, repr(e))
    return not os.path.lexists(cache)


def prepare_app(appid):
    """do the first start's disk work at install: native libraries, the app's verified dex, links to the shared
    runtime cache. Returns a short report; best effort (whatever is left, ART does at the first start as before)."""
    d = os.path.join(APPS, appid)
    apk = os.path.join(d, "app.apk")
    if os.path.islink(apk) or not os.path.isfile(apk):
        return "skipped (app.apk is not in the app folder)"
    t0 = time.time()
    done = []
    try:
        libs, nlib, _ndex = _apk_parts(apk)
        data = os.path.join(d, "run", "data", "app.apk_")
        marker = os.path.join(data, LIBS_MARKER)
        try:
            os.remove(marker)
        except OSError:
            pass
        n = 0
        if libs:
            import zipfile
            with zipfile.ZipFile(apk) as z:
                for name, target in libs:
                    dst = os.path.join(data, target)
                    # a library of an earlier version of the app (same folder, new app.apk) is written again
                    if os.path.isfile(dst) and not os.path.islink(dst) and os.path.getsize(dst) == z.getinfo(name).file_size:
                        continue
                    _mkdirs_world(os.path.dirname(dst))
                    tmp = dst + ".atl-tmp"
                    with z.open(name) as src, open(tmp, "wb") as out:
                        shutil.copyfileobj(src, out, 1 << 20)
                    os.chmod(tmp, 0o755)
                    os.replace(tmp, dst)
                    n += 1
        # every library is there: run.sh then starts ATL with ATL_SKIP_NATIVES_EXTRACTION=1 while app.apk is this one
        _mkdirs_world(data)
        st = os.stat(apk)
        with open(marker + ".atl-tmp", "w") as f:
            f.write("%d %d %d\n" % (st.st_size, int(st.st_mtime), len(libs)))
        os.chmod(marker + ".atl-tmp", 0o644)
        os.replace(marker + ".atl-tmp", marker)
        done.append("%d libraries (%d MB)" % (n, nlib >> 20))
    except Exception as e:
        log("prepare", appid, "libraries:", repr(e))
        done.append("libraries failed (%s)" % e)
    cache = os.path.join(d, ART_CACHE)
    if _drop_stale_cache(cache):
        done.append("ART cache of another runtime removed")
    if os.path.lexists(cache):
        done.append("ART cache already there")
    elif not _atlnr_ours():
        done.append("ART cache left to the first start (/tmp/atlnr/atl is another runtime)")
    else:
        try:
            stamp = prep_stamp()
            _mkdirs_world(cache)
            # the start's code compiled ahead (baseline profile): Flow's main thread ran its start 12 s in the
            # interpreter on a 1.2 GB TV. Without a profile, or if dex2oat rejects it, verify-only as before.
            prof = _baseline_profile(apk)
            try:
                if prof and _dex2oat(apk, cache, prof):
                    done.append("app dex compiled (start code from its baseline profile)")
                elif _dex2oat(apk, cache):
                    done.append("app dex compiled")
            finally:
                if prof:
                    try:
                        os.remove(prof)
                    except OSError:
                        pass
            shared = _shared_rt(stamp)
            if shared:
                for j in RT_JARS:
                    for e in ("dex", "vdex"):
                        n = _art_name(RT_DEX_DIR + "/" + j, e)
                        os.symlink(os.path.join(shared, n), os.path.join(cache, n))
                done.append("runtime cache shared")
            with open(os.path.join(cache, ".atl-prep"), "w") as f:
                f.write(stamp)
            os.chmod(os.path.join(cache, ".atl-prep"), 0o644)
        except Exception as e:
            log("prepare", appid, "ART cache:", repr(e))
            done.append("ART cache failed (%s)" % e)
    msg = ", ".join(done) + " in %.0f s" % (time.time() - t0)
    log("prepare", appid, msg)
    return msg


def _app_running(appid):
    """True while the app's last start in run/runs.log has no end line (the launcher writes both)"""
    try:
        with open(os.path.join(APPS, appid, "run", "runs.log")) as f:
            last = [l for l in f.read().splitlines() if l.strip()][-1]
        return '"ev": "start"' in last
    except (OSError, IndexError):
        return False


def _cache_stale(appid, stamp):
    """an app's ART cache that is not the manager's prepared one for this runtime: missing, made by ART itself at a
    start (no .atl-prep: verify-only, its own copy of the runtime's jars), or prepared for another runtime"""
    cache = os.path.join(APPS, appid, ART_CACHE)
    if os.path.islink(cache):
        return False  # on USB: moved as it is
    try:
        return open(os.path.join(cache, ".atl-prep")).read() != stamp
    except OSError:
        return True


def refresh_stale_caches():
    """after a manager update (a new runtime) every app's compiled code is stale: ART compiled it again at the app's
    next start, verify-only, 10-15 s more on that start (SmartTube 20.5 s instead of 7.4 s on a 1.2 GB TV). The
    manager does that work instead, one app at a time while it is open and idle, the way an install does (start
    code from the baseline profile, the runtime's jars shared). Apps that are running are left for later."""
    time.sleep(20)
    try:
        apps = installed()
        up = [a["id"] for a in apps if upgrade_launcher_stamp(a["id"])]
        if up:
            log("launchers updated (boot image size check, decoder capabilities, general settings):", " ".join(up))
        root_up = [a["id"] for a in apps if upgrade_launcher_root(a["id"])]
        if root_up:
            log("launchers updated (startup timing and background retention settings):", " ".join(root_up))
    except Exception as e:  # noqa: BLE001 - never stops the cache refresh
        log("launchers:", repr(e))
    try:
        up = ["%s (%s)" % (a["id"], ", ".join(h)) for a in installed() for h in [upgrade_app_helpers(a["id"])] if h]
        if up:
            log("helpers updated from the manager:", " ".join(up))
    except Exception as e:  # noqa: BLE001 - never stops the cache refresh
        log("helpers:", repr(e))
    if not _atlnr_ours():
        log("refresh: /tmp/atlnr/atl is another runtime; compiled code left to the apps' starts")
        return
    stamp = prep_stamp()
    for a in installed():
        appid = a["id"]
        if not _cache_stale(appid, stamp) or _app_running(appid):
            continue
        if not lock.acquire(timeout=600):
            return
        try:
            busy["what"] = "preparing %s after the update" % a.get("title", appid)
            status("preparing %s after the update (compiling its code)" % a.get("title", appid))
            cache = os.path.join(APPS, appid, ART_CACHE)
            if os.path.isdir(cache) and not os.path.islink(cache):
                for n in os.listdir(cache):
                    p = os.path.join(cache, n)
                    try:
                        if os.path.islink(p) or os.path.isfile(p):
                            os.remove(p)
                    except OSError:
                        pass
                try:
                    os.rmdir(cache)
                except OSError:
                    pass
            if os.path.lexists(cache):
                log("refresh", appid, "old ART cache could not be removed; left to the app's start")
                continue
            msg = prepare_app(appid)
            status("prepared %s: %s" % (a.get("title", appid), msg))
        except Exception as e:
            log("refresh", appid, repr(e))
        finally:
            busy["what"] = ""
            lock.release()
    status("ready: %d apps installed" % len(installed()))


# ------------------------------------------------------------------ USB storage
# A FAT32/exFAT/NTFS USB stick that webOS mounts itself under USB_ROOT (<dev>/<part>, default
# /tmp/usb) is visible inside a dev-app jail only when the app ships LG's signed jail config
# (jail_app.conf + jail_app.conf.sig, with mountusbdir on) in its own folder — see jail_files()
# below. Only app.apk and the built ART cache (run/home/.cache/art/arm) move: plain files, read
# only once built. run/home, run/data and the runtime rt/ stay internal — they need symlinks,
# FIFOs and permissions these filesystems cannot hold, and ART writing straight onto USB makes
# 0-byte cache files. Data lives in <drive>/webosatl/<appid>/, identified by
# webosatl/.webosatl-id. The manager can't mount anything itself (no CAP_SYS_ADMIN in the jail).
# If the drive is missing the links dangle, and the manager refuses to start or rebuild the app
# rather than run it on an empty data dir.
USB_ROOT = "/tmp/usb"
# the ART cache inside an app folder (relative to the app dir)
ART_CACHE = os.path.join("run", "home", ".cache", "art", "arm")
USB_DIR = "webosatl"
USB_ID_FILE = ".webosatl-id"
USB_CONF = os.path.join(RUN, "usb.conf")
USB_RUNTIME_BUNDLE = "atl-runtime32.tar.gz"
USB_RUNTIME_CHECKSUM = USB_RUNTIME_BUNDLE + ".sha256"
USB_RUNTIME_DIR = "runtime"
USB_RUNTIME_MAX_BYTES = 1 << 30
_usb_cache = {"at": 0, "drives": []}


def _usb_probe(mount):
    """True if plain files can be written here (write, read back, rename, delete). FAT32/exFAT/NTFS
    hold no symlinks or FIFOs, so those are not probed — only app.apk and the built ART cache move,
    and both are plain files. Probes in a temp dir and cleans up."""
    probe = os.path.join(mount, ".webosatl-probe-%d" % os.getpid())
    try:
        os.mkdir(probe)
        p = os.path.join(probe, "w")
        with open(p, "w") as f:
            f.write("webosatl")
        if open(p).read() != "webosatl":
            return False
        q = os.path.join(probe, "r")
        os.rename(p, q)
        if open(q).read() != "webosatl":
            return False
        os.remove(q)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def _usb_fstype(mount):
    """filesystem type of a mount point, from /proc/mounts (best effort)"""
    try:
        for line in open("/proc/mounts"):
            parts = line.split()
            if len(parts) >= 3 and parts[1] == mount:
                return parts[2]
    except OSError:
        pass
    return None


def _usb_free_mb(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize >> 20
    except OSError:
        return None


def detect_usb_drives(fresh=False):
    """partitions under USB_ROOT, with writability, fs, free MB and marker id.
    Cached 30 s (the page polls every 3 s); move actions call with fresh=True."""
    if not fresh and time.time() - _usb_cache["at"] < 30:
        return _usb_cache["drives"]
    drives = []
    try:
        devs = sorted(os.listdir(USB_ROOT))
    except OSError:
        devs = []
    for dev in devs:
        devpath = os.path.join(USB_ROOT, dev)
        if not os.path.isdir(devpath):
            continue
        try:
            parts = sorted(os.listdir(devpath))
        except OSError:
            continue
        for part in parts:
            mount = os.path.join(devpath, part)
            if not os.path.isdir(mount):
                continue
            fstype = _usb_fstype(mount)
            free = _usb_free_mb(mount)
            try:
                mounted = os.stat(mount).st_dev != os.stat(os.path.dirname(mount)).st_dev
            except OSError:
                mounted = False
            try:
                marker = open(os.path.join(mount, USB_DIR, USB_ID_FILE)).read().strip()
            except OSError:
                marker = None
            usable, reason = False, ""
            if free is None:
                reason = "not a mount / not readable"
            elif _usb_probe(mount):
                usable = True
            else:
                reason = "cannot write here (is the drive mounted?)"
            bundle = os.path.join(mount, USB_DIR, USB_RUNTIME_BUNDLE)
            drives.append({"dev": dev, "part": part, "mount": mount, "fstype": fstype or "?",
                           "free_mb": free, "usable": usable, "reason": reason, "id": marker,
                           "mounted": mounted, "runtime_bundle": os.path.isfile(bundle)})
    _usb_cache.update({"at": time.time(), "drives": drives})
    return drives


def _usb_conf_id():
    try:
        for line in open(USB_CONF):
            if line.startswith("ID="):
                return line.strip()[3:]
    except OSError:
        pass
    return None


def _usb_write_conf(drive_id):
    tmp = USB_CONF + ".tmp"
    with open(tmp, "w") as f:
        f.write("ID=%s\n" % drive_id)
    os.chmod(tmp, 0o644)
    os.replace(tmp, USB_CONF)


def atl_usb_drive(fresh=False):
    """the USB drive the manager uses for app data: the one whose marker id is in run/usb.conf, else the only
    usable drive, else the first usable drive that already has a marker. None if there is no usable drive or the
    claimed drive is not connected (several usable drives with no claim need the user to pick one)."""
    drives = detect_usb_drives(fresh=fresh)
    usable = [d for d in drives if d["usable"]]
    if not usable:
        return None
    want = _usb_conf_id()
    if want:
        for d in usable:
            if d["id"] == want:
                return d
        return None
    if len(usable) == 1:
        return usable[0]
    for d in usable:
        if d["id"]:
            return d
    return None


def _chmod_best_effort(path, mode):
    """chmod a path on a USB drive, best-effort (D2): FAT32/exFAT/NTFS have no permission
    bits to set, and the unprivileged manager (uid 6107) gets EPERM trying — so try it,
    log at debug level when the filesystem refuses it, and CONTINUE. Never fail a move
    or a claim because a chmod failed. Harmless where the filesystem supports chmod."""
    try:
        os.chmod(path, mode)
    except OSError as e:
        log("usb: chmod %s %o not supported (%s) — continuing" % (path, mode, e))


def claim_usb_drive(mount):
    """make a drive the ATL drive: write the marker (a random id) under <mount>/webosatl/ and record it in
    run/usb.conf, so the drive is found again under any USB_ROOT path."""
    drives = detect_usb_drives(fresh=True)
    d = next((x for x in drives if x["mount"] == mount), None)
    if not d:
        return False, "no such USB drive"
    if not d["usable"]:
        return False, "that drive cannot be used: %s" % (d["reason"] or "not usable")
    udir = os.path.join(mount, USB_DIR)
    try:
        os.makedirs(udir, exist_ok=True)
    except OSError as e:
        return False, "cannot use %s (%s)" % (mount, e)
    _chmod_best_effort(udir, 0o777)
    drive_id = d["id"]
    if not drive_id:
        drive_id = secrets.token_hex(8)
        try:
            with open(os.path.join(udir, USB_ID_FILE), "w") as f:
                f.write(drive_id + "\n")
            _chmod_best_effort(os.path.join(udir, USB_ID_FILE), 0o644)
        except OSError as e:
            return False, "cannot write the marker (%s)" % e
    try:
        _usb_write_conf(drive_id)
    except OSError as e:
        return False, "cannot save (%s)" % e
    status("USB drive %s is now the app-data drive" % mount)
    cleanup_helper_sync()  # the uninstall helper now expects USB data
    return True, "USB drive %s is now used for app data" % mount

# LG's signed jail configs (developer.lge.com, the files Developer Mode apps use), per webOS major.minor release:
# (size in bytes, md5). Every one carries mountusbdir (USB sticks in the app jail). Taken from LG on 2026-12-05 for
# webOS 3.0 to 12.9, each signature verified (openssl smime); releases with the same file share a row's values.
# A pair is used only when it matches its release's row: never edit the files, any change breaks LG's signature.
KNOWN_JAIL_FILES = {
    "3.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.1": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.2": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.3": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.4": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.5": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.6": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.7": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.8": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.9": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.1": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.2": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.3": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.4": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.5": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.6": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.7": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.8": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.9": (12711, "410cb71a593449bcaccf000134592c87"),
    "5.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "5.1": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.2": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.3": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.4": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.5": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.6": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.7": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.8": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.9": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "6.0": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "6.1": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.2": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.3": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.4": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.5": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.6": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.7": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.8": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.9": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "7.0": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "7.1": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.2": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.3": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.4": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.5": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.6": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.7": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.8": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.9": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.0": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.1": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.2": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.3": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.4": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.5": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.6": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.7": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.8": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.9": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "9.0": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "9.1": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.2": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.3": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.4": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.5": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.6": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.7": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.8": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.9": (13755, "2458053fabeb8110a066951fd254f975"),
    "10.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "10.1": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.2": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.3": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.4": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.5": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.6": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.7": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.8": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.9": (14199, "46922cc48f679ff69b49a34978279570"),
    "11.0": (14199, "46922cc48f679ff69b49a34978279570"),
    "11.1": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.2": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.3": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.4": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.5": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.6": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.7": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.8": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.9": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "12.0": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "12.1": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.2": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.3": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.4": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.5": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.6": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.7": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.8": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.9": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
}


def jail_key(release):
    """the KNOWN_JAIL_FILES key of a webOS release ("5.6.2" -> "5.6", "10.3.2" -> "10.3"), or None"""
    parts = (release or "").split(".")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    k = "%d.%d" % (int(parts[0]), int(parts[1]))
    return k if k in KNOWN_JAIL_FILES else None


JAIL_URL = "https://developer.lge.com/common/file/DownloadFile.dev?sdkVersion=%s&fileType=%s"
_jail_cache = {"at": 0.0}


NYX_OS_INFO = "/var/run/nyx/os_info.json"
OS_RELEASE = "/etc/os-release"


def webos_release():
    """this TV's webOS release (e.g. "10.3.2"): /var/run/nyx/os_info.json first, falling back to
    /etc/os-release VERSION_ID (twin2 has no nyx file, but os-release says 10.3.1; a real TV has
    both). None only when neither source can be read — jail_files() then keeps the move feature
    off and the page says why."""
    try:
        info = json.load(open(NYX_OS_INFO))
        rel = info.get("webos_release") or info.get("webos_version") or ""
        if rel.strip():
            return rel.strip()
    except (OSError, ValueError):
        pass
    try:
        for line in open(OS_RELEASE):
            key, _sep, val = line.strip().partition("=")
            if key == "VERSION_ID":
                val = val.strip().strip('"').strip("'")
                if val:
                    return val
    except OSError:
        pass
    return None


def _file_md5(path):
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _jail_sig_ok(conf_path, sig_path):
    """openssl smime check of LG's PKCS#7 signature. True/False when openssl runs, None when it
    cannot (no openssl in the jail): the caller then relies on the size+md5 check alone."""
    try:
        r = subprocess.run(["openssl", "smime", "-verify", "-noverify", "-inform", "pem",
                            "-in", sig_path, "-content", conf_path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def _jail_pair_ok(conf_path, sig_path, release):
    """True if the pair is LG's known signed file for this release (size + md5), and its signature
    also verifies when openssl is available to check it. Never edit the files: any change breaks
    the signature and jailer ignores them."""
    known = KNOWN_JAIL_FILES.get(jail_key(release) or "")
    if not known:
        return False
    try:
        if os.path.getsize(conf_path) != known[0]:
            return False
        if _file_md5(conf_path) != known[1]:
            return False
        if not os.path.isfile(sig_path):
            return False
    except OSError:
        return False
    return _jail_sig_ok(conf_path, sig_path) is not False


# The jail files ATL apps were tested with on a TV (LG's file for webOS 10.0 to 11.0). Every other release's file
# stays out of the apps until it is tested: webOS 11.2's made LG's jailer fail ("SETUP_JAIL_FAIL copyFile failed",
# issue #10), so the app went back to Home at once and never started. Without the files an app runs, only the move
# to USB is off.
TESTED_JAIL_MD5 = ("46922cc48f679ff69b49a34978279570",)


def jail_files():
    """(conf_path, sig_path) of LG's signed jail config for this TV's webOS release when ATL apps were tested with
    that file (TESTED_JAIL_MD5), or (None, reason)"""
    conf, sig = lg_jail_files()
    if conf and _file_md5(conf) not in TESTED_JAIL_MD5:
        return None, ("LG's jail file for webOS %s is not tested with ATL apps yet (on webOS 11.2 it stopped apps "
                      "from starting), so apps are built without it" % webos_release())
    return conf, sig


def lg_jail_files():
    """(conf_path, sig_path) of LG's signed jail config for this TV's webOS release, or (None, reason).
    Order: the cached pair in run/ (verified), else the pair build.sh shipped in the manager's own
    folder (LG's 10.3 file) when it is this release's file, else a fresh download from LG
    (verified, throttled to once an hour). A pair that cannot be verified is never used: the move
    feature stays off and the page says why."""
    release = webos_release()
    cached_conf = os.path.join(RUN, "jail_app.conf")
    cached_sig = os.path.join(RUN, "jail_app.conf.sig")
    if os.path.isfile(cached_conf) and os.path.isfile(cached_sig) and _jail_pair_ok(cached_conf, cached_sig, release):
        return cached_conf, cached_sig
    bundled_conf = os.path.join(D, "jail_app.conf")
    bundled_sig = os.path.join(D, "jail_app.conf.sig")
    if jail_key(release) and _jail_pair_ok(bundled_conf, bundled_sig, release):
        return bundled_conf, bundled_sig
    if release and time.time() - _jail_cache["at"] > 3600:
        _jail_cache["at"] = time.time()
        try:
            for kind, path in (("conf", cached_conf), ("sig", cached_sig)):
                req = urllib.request.Request(JAIL_URL % (urllib.parse.quote(release), kind),
                                            headers={"User-Agent": "webOS-ATL"})
                with urllib.request.urlopen(req, timeout=20) as r, open(path + ".tmp", "wb") as f:
                    shutil.copyfileobj(r, f)
                os.replace(path + ".tmp", path)
            if _jail_pair_ok(cached_conf, cached_sig, release):
                return cached_conf, cached_sig
            log("jail files: download for", release, "did not match the known file; ignoring it")
        except Exception as e:
            log("jail files: download for", release, "failed:", repr(e))
    if not release:
        return None, "cannot read this TV's webOS release, so no jail files can be checked"
    if not jail_key(release):
        return None, "no known LG jail files for webOS %s" % release
    return None, "no verified jail files for webOS %s (the LG download failed; tried again within an hour)" % release


def _rt_identity():
    """the shared runtime's identity: the rt/IMAGE name plus the sha256 of the boot image
    (rt/atl/lib/java/dex/art/oat/arm/boot.art and boot.oat). Two builds can share the IMAGE
    name while differing in boot.art/boot.oat, and that difference invalidates every ART
    cache (D3: the broken and fixed 0.2.100 slims shared a name but differed in exactly
    those two files, and the startup move-home check stayed silent). A boot file that is
    absent or unreadable contributes an empty slot (name-only for that file) — the
    identity never fails. Old name-only records won't match, which safely triggers one
    move-home. "" if the IMAGE name itself is unreadable."""
    try:
        name = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        return ""
    parts = [name]
    for rel in ("atl/lib/java/dex/art/oat/arm/boot.art",
                "atl/lib/java/dex/art/oat/arm/boot.oat"):
        try:
            parts.append(_file_sha256(os.path.join(D, "rt", rel)))
        except OSError:
            parts.append("")
    return "|".join(parts)


def _art_cache_complete(d):
    """True if the app folder d holds a complete ART cache that is safe to move (rule 1): the app has
    launched at least once since its last install or rebuild (run/runs.log exists), classes.vdex for
    app.apk exists and is not empty, and no cache file is 0 bytes (ART writing straight onto USB
    makes 0-byte files — never move that). A cache that is already a symlink is not complete here.
    ART names the vdex with the full @-escaped APK path
    (media@developer@apps@usr@palm@applications@<appid>@app.apk@classes.vdex); the literal
    "app.apk@classes.vdex" never exists, so matching it refused every real cache (D1)."""
    cache = os.path.join(d, ART_CACHE)
    if os.path.islink(cache) or not os.path.isdir(cache):
        return False
    # the vdex file is <full-@-escaped-apk-path>@app.apk@classes.vdex; match *@app.apk@classes.vdex
    # (the glob also matches the bare literal name) and require the match to be non-empty
    try:
        vdex = [n for n in os.listdir(cache) if n.endswith("@app.apk@classes.vdex")]
    except OSError:
        return False
    if not vdex:
        return False
    try:
        if any(os.path.getsize(os.path.join(cache, n)) <= 0 for n in vdex):
            return False
    except OSError:
        return False
    try:
        if os.path.getsize(os.path.join(d, "run", "runs.log")) <= 0:
            return False
    except OSError:
        return False
    for root, _dirs, files in os.walk(cache):
        for name in files:
            try:
                if os.path.getsize(os.path.join(root, name)) == 0:
                    return False
            except OSError:
                return False
    return True


def _usb_cache_has_zero_bytes(d):
    """True if the app folder d has its ART cache on USB (a symlink) and any file in it is 0 bytes:
    the cache ART wrote straight onto the drive, unusable (rule 2 safety net)."""
    cache = os.path.join(d, ART_CACHE)
    if not os.path.islink(cache):
        return False
    target = os.path.realpath(cache)
    for root, _dirs, files in os.walk(target):
        for name in files:
            try:
                if os.path.getsize(os.path.join(root, name)) == 0:
                    return True
            except OSError:
                pass
    return False


def _tree_stats(path):
    """(file count, total bytes) under a path (a single file counts as 1)"""
    if os.path.isfile(path) and not os.path.islink(path):
        return 1, os.path.getsize(path)
    n = total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
                n += 1
            except OSError:
                pass
    return n, total


def _file_sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _copy_file_best_effort(src, dst):
    """copy one file's content to dst, mode best-effort (D2, second half): shutil.copy
    is copyfile + copymode, and copymode's chmod EPERMs on FAT32/exFAT/NTFS for the
    unprivileged manager (proven live on twin2 as uid 6107) — so a plain shutil.copy
    to USB raises even though the content copied fine, and the caller records the entry
    as skipped and aborts the move. Content is what the move verifies, not metadata."""
    shutil.copyfile(src, dst)
    try:
        shutil.copymode(src, dst)
    except OSError:
        pass


def _copytree_tolerant(src, dst, skipped):
    """copytree that never dies on one unreadable entry: entries the manager cannot read (e.g. an app-owned
    0700 tree under run/home) are skipped and recorded in `skipped` as (path, reason) instead of aborting the
    whole copy with a bare EACCES. Symlinks are re-created as symlinks, FIFOs are re-created, sockets and
    device nodes are skipped (they cannot live on the drive). The caller must NOT treat a copy with skipped
    entries as complete — _move_one refuses to switch to it (see below); the list exists so the failure can
    name the exact paths and the remedy instead of failing blind."""
    try:
        os.makedirs(dst, exist_ok=True)
    except OSError as e:
        skipped.append((src, str(e)))
        return
    try:
        names = os.listdir(src)
    except OSError as e:
        skipped.append((src, str(e)))
        return
    for name in names:
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        try:
            st = os.lstat(s)
        except OSError as e:
            skipped.append((s, str(e)))
            continue
        try:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(s), d)
            elif stat.S_ISDIR(st.st_mode):
                _copytree_tolerant(s, d, skipped)
            elif stat.S_ISREG(st.st_mode):
                # copy content, not copy2: FAT/exFAT/NTFS cannot take ownership or
                # timestamps, and copystat fails there; the mode copy is best-effort
                # (shutil.copy's copymode chmod EPERMs on these filesystems — D2)
                _copy_file_best_effort(s, d)
            elif stat.S_ISFIFO(st.st_mode):
                os.mkfifo(d)
            else:
                skipped.append((s, "unsupported file type"))
        except OSError as e:
            skipped.append((s, str(e)))


def _copy_to_usb(src, dst):
    """copy a file or dir to dst (which must not exist yet); returns (file count, bytes, skipped).
    `skipped` lists entries that could not be read (see _copytree_tolerant) — a non-empty list means the
    copy is partial and the caller must not switch to it. Never raises for an unreadable entry."""
    skipped = []
    if os.path.isdir(src) and not os.path.islink(src):
        _copytree_tolerant(src, dst, skipped)
    elif os.path.islink(src):
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.symlink(os.readlink(src), dst)
        except OSError as e:
            skipped.append((src, str(e)))
    else:
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _copy_file_best_effort(src, dst)  # copy, not copy2: see _copytree_tolerant
        except OSError as e:
            skipped.append((src, str(e)))
    return _tree_stats(dst) + (skipped,)


def _remove_tree(path):
    """best-effort removal of a file, symlink or dir tree (a partial USB copy left by a failed move, or the
    renamed-aside backup after a successful switch). Retries an entry after chmod'ing it writable: a tree the
    manager itself copied can hold mode-000 files, which rmtree would otherwise fail to unlink. Entries
    owned by another uid stay behind (only the owner can chmod them) — callers must not assume success."""
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.remove(path)
        except OSError:
            pass
        return

    def _onerr(fn, p, _exc):
        try:
            os.chmod(p, 0o700)
            fn(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onerror=_onerr)
    except OSError:
        pass


def _chmod_tree_world(path):
    """make a USB tree usable by every app user (each wrapper runs as its own uid): dirs 0777, files keep their
    execute bits and gain read+write for everyone"""
    if os.path.isfile(path) and not os.path.islink(path):
        try:
            mode = os.stat(path).st_mode
            os.chmod(path, (mode & 0o777) | 0o666)
        except OSError:
            pass
        return
    for root, _dirs, files in os.walk(path):
        try:
            os.chmod(root, 0o777)
        except OSError:
            pass
        for name in files:
            p = os.path.join(root, name)
            try:
                mode = os.stat(p).st_mode
                os.chmod(p, (mode & 0o777) | 0o666)
            except OSError:
                pass


def _move_one(src, dst):
    """move one file/dir to dst (on USB) and leave a symlink at src: copy, verify, switch, delete the old copy.
    Returns (ok, message). Never deletes the original before the copy is verified, and never leaves a partial
    USB copy behind: any failure after the copy removes dst, so a retry can work (0.1.8 left the copy and the
    retry died on "already exists on the USB drive"). A symlink whose target is gone is reported as missing,
    not as "already on USB" (0.1.8 compared realpaths without checking the target exists)."""
    if os.path.islink(src):
        if os.path.realpath(src) == os.path.realpath(dst):
            if os.path.exists(dst):
                return True, "already on USB"
            return False, ("%s is already on USB but its USB copy is missing — "
                           "reinstall the app to repair it" % os.path.basename(src))
        return False, "%s is already a symlink somewhere else" % os.path.basename(src)
    if not os.path.exists(src) and not os.path.islink(src):
        # a previous switch died after renaming src aside and before restoring it: the data sits in the
        # leftover .usb-bak — put it back instead of reporting "nothing to move". The newest backup holds
        # the data (an older one is a stale duplicate snapshot from a switch whose cleanup failed).
        bak0 = src + ".usb-bak"
        cands = [c for c in [bak0] + sorted(glob.glob(bak0 + ".*")) if os.path.lexists(c)]
        if cands:
            cands.sort(key=lambda p: os.path.getmtime(p))
            try:
                os.rename(cands[-1], src)
                log("move: restored leftover", cands[-1])
            except OSError:
                pass
    if not os.path.exists(src):
        return True, "nothing to move"
    if os.path.lexists(dst):
        # a stale copy from an earlier failed move: the original is intact at src, so drop it and retry
        log("move: removing stale USB copy", dst)
        _remove_tree(dst)
    n0, b0 = _tree_stats(src)
    sha0 = _file_sha256(src) if os.path.isfile(src) else None
    try:
        n1, b1, skipped = _copy_to_usb(src, dst)
    except OSError as e:
        return False, "copy failed (%s)" % e
    if skipped:
        _remove_tree(dst)
        shown = ", ".join(p for p, _e in skipped[:3])
        if len(skipped) > 3:
            shown += " (+%d more)" % (len(skipped) - 3)
        return False, ("copy skipped %d unreadable entries (%s): the app made them private to itself — "
                       "launch the app once so its launcher can make its data readable, then retry"
                       % (len(skipped), shown))
    if (n0, b0) != (n1, b1) or (sha0 and _file_sha256(dst) != sha0):
        _remove_tree(dst)
        return False, "copy did not verify (%d files/%d bytes -> %d files/%d bytes)" % (n0, b0, n1, b1)
    bak = src + ".usb-bak"
    if os.path.lexists(bak):
        # a stale backup from a switch whose cleanup failed (its tree holds dirs the manager could not
        # write): drop it if possible; if it cannot be dropped, use a fresh name so the switch cannot
        # fail with ENOTEMPTY — the stale copy is a duplicate snapshot, src is the live data
        _remove_tree(bak)
        if os.path.lexists(bak):
            bak = "%s.%d" % (bak, os.getpid())
    try:
        os.rename(src, bak)
        os.symlink(dst, src)
        if not os.path.exists(src):
            raise OSError("symlink does not resolve")
        _chmod_tree_world(dst)
    except OSError as e:
        try:
            if os.path.islink(src):
                os.remove(src)
            os.rename(bak, src)
        except OSError:
            pass
        _remove_tree(dst)
        return False, "switch failed (%s); the original is back" % e
    _remove_tree(bak)
    return True, "moved (%d files, %.1f MB)" % (n1, b1 / 1048576.0)


def _move_back(link, target):
    """reverse of _move_one: copy the USB content back to link's location and remove the USB copy.
    Like _move_one, a failed attempt leaves nothing behind: a stale .usb-back temp is dropped at entry and
    the temp is removed on copy/verify/switch failure, so a retry can work."""
    tmp = link + ".usb-back"
    if os.path.lexists(tmp):
        # a stale temp from an earlier failed move-back: link and target are intact, so dropping it is safe
        log("move-back: removing stale temp", tmp)
        _remove_tree(tmp)
    n0, b0 = _tree_stats(target)
    sha0 = _file_sha256(target) if os.path.isfile(target) else None
    try:
        n1, b1, skipped = _copy_to_usb(target, tmp)
    except OSError as e:
        return False, "copy failed (%s)" % e
    if skipped:
        _remove_tree(tmp)
        shown = ", ".join(p for p, _e in skipped[:3])
        if len(skipped) > 3:
            shown += " (+%d more)" % (len(skipped) - 3)
        return False, ("copy skipped %d unreadable entries (%s): the USB copy has entries the manager "
                       "cannot read — the copy stays on the USB drive" % (len(skipped), shown))
    if (n0, b0) != (n1, b1) or (sha0 and _file_sha256(tmp) != sha0):
        _remove_tree(tmp)
        return False, "copy did not verify"
    linkbak = link + ".usb-link"
    try:
        os.rename(link, linkbak)  # the symlink aside (rename works on symlinks, target untouched)
        os.rename(tmp, link)
    except OSError as e:
        try:
            os.rename(linkbak, link)
        except OSError:
            pass
        _remove_tree(tmp)
        return False, "switch failed (%s)" % e
    try:
        os.remove(linkbak)
    except OSError:
        pass
    _remove_tree(target)
    return True, "moved back (%d files, %.1f MB)" % (n1, b1 / 1048576.0)


def _usb_app_dir(drive, appid):
    return os.path.join(drive["mount"], USB_DIR, appid)


def app_usb_state(appid):
    """(on_usb, ok, drive) for one app: on_usb if its APK or its ART cache is a symlink under USB_ROOT,
    ok if every such symlink still resolves (the drive is connected), drive is the
    <USB_ROOT>/<dev>/<part> mount or None."""
    d = os.path.join(APPS, appid)
    on_usb, ok, drive = False, True, None
    root_parts = [p for p in USB_ROOT.split(os.sep) if p]
    for p in (os.path.join(d, "app.apk"), os.path.join(d, ART_CACHE)):
        if os.path.islink(p):
            on_usb = True
            target = os.path.realpath(p)
            if not os.path.exists(target):
                ok = False
            parts = target.split(os.sep)
            if len(parts) >= len(root_parts) + 3 and parts[1:1 + len(root_parts)] == root_parts:
                drive = "/" + "/".join(parts[1:1 + len(root_parts) + 2])
    return on_usb, ok, drive


def move_app_to_usb(appid):
    """move a wrapper app's APK and its built ART cache (run/home/.cache/art/arm) to the USB drive,
    leaving symlinks. Only a complete cache moves (rule 1): the app must have launched at least once
    since its last install or rebuild, and classes.vdex must exist and not be empty. The APK is the
    big one; the cache is read-only once built. run/home, run/data and the runtime stay internal."""
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    drive = atl_usb_drive(fresh=True)
    if not drive:
        return False, "no USB drive is connected (plug in a USB stick and pick it in Storage)"
    _jail, jail_reason = jail_files()
    if not _jail:
        return False, "cannot move to USB: %s" % jail_reason
    d = os.path.join(APPS, appid)
    if not os.access(d, os.W_OK):
        # apps installed by old managers have a root-owned 0755 folder, so app.apk can't be renamed into
        # place. Rebuilding the app (Rebuild on its card) fixes the folder. Refuse now rather than fail
        # halfway through the move.
        return False, ("cannot move: this app's folder is not writable by the manager (installed before "
                       "0.1.9) — rebuild the app from its card first, then retry the move")
    if not _art_cache_complete(d):
        return False, ("cannot move yet: launch the app once first so its ART cache is built on internal "
                       "storage (the cache must hold a non-empty classes.vdex)")
    udir = _usb_app_dir(drive, appid)
    try:
        os.makedirs(udir, exist_ok=True)
    except OSError as e:
        return False, "cannot use the USB drive (%s)" % e
    _chmod_best_effort(udir, 0o777)
    need = 0
    apk = os.path.join(d, "app.apk")
    if os.path.isfile(apk) and not os.path.islink(apk):
        need += os.path.getsize(apk)
    cache = os.path.join(d, ART_CACHE)
    if os.path.isdir(cache) and not os.path.islink(cache):
        need += _tree_stats(cache)[1]
    free = _usb_free_mb(drive["mount"])
    if free is not None and (need >> 20) + 5 > free:
        return False, "not enough room on the USB drive (needs about %d MB, %d MB free)" % ((need >> 20) + 5, free)
    msgs, ok = [], True
    for label, srcp, dst in (("app.apk", apk, os.path.join(udir, "app.apk")),
                             ("ART cache", cache, os.path.join(udir, "art-arm"))):
        good, msg = _move_one(srcp, dst)
        msgs.append("%s: %s" % (label, msg))
        if not good:
            ok = False
            break
    if ok:
        # record which runtime this cache was built against: a manager update replaces rt/ and
        # invalidates it, and the startup check moves the app home first (rule 2)
        try:
            ident = _rt_identity()
            if ident:
                with open(os.path.join(d, "run", "usb-rt-identity"), "w") as f:
                    f.write(ident + "\n")
        except OSError:
            pass
        status("moved %s to the USB drive" % appid)
        cleanup_helper_sync()
        return True, "moved to the USB drive (%s)" % "; ".join(msgs)
    return False, "; ".join(msgs)


def _app_uid(d):
    """the uid the wrapper app runs as, read off a file the app itself created: ART's cache parent
    (run/home/.cache/art), its start log (run/runs.log, written by the launcher as the app uid), or
    its home/data dirs (created by the launcher). The manager does NOT know the app uid from the
    install path — build_ipk only records the manager's own uid — so these app-created files are
    the only in-tree evidence. None when no such file exists, or every candidate is owned by the
    manager itself or root (an installer-owned tree the app never wrote to): the caller must then
    say so loudly instead of chowning blind."""
    mgr_uid = os.getuid()
    for rel in (os.path.join("run", "home", ".cache", "art"),
                os.path.join("run", "runs.log"),
                os.path.join("run", "home"),
                os.path.join("run", "data")):
        try:
            uid = os.stat(os.path.join(d, rel)).st_uid
        except OSError:
            continue
        if uid not in (0, mgr_uid):
            return uid
    return None


def _chown_app_tree(path, uid, appid):
    """chown a file restored by move-back (or a dir tree, recursively) to the app's uid, so ART
    running as the app can chmod and recompile its own cache afterwards. True on success. On
    failure logs LOUDLY and returns False (the manager is unprivileged, so this can EPERM — the
    files stay manager-owned). move_app_to_internal then repairs the restored ART cache
    instead (see _repair_restored_cache): the old delete-and-relaunch remedy does NOT
    work as stated, because the app cannot create files in a 0755
    manager-owned directory (C2 proved it live, 3/3 compiles failing either way).
    Never raises."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            for root, _dirs, files in os.walk(path):
                os.chown(root, uid, -1)
                for name in files:
                    os.chown(os.path.join(root, name), uid, -1)
        else:
            os.chown(path, uid, -1)
        return True
    except OSError as e:
        log("move-back: WARNING cannot chown %s to the app uid %d for %s (%s) — restored files stay "
            "owned by the manager (uid %d); move-back repairs the restored ART cache instead "
            "(recompile outputs removed, cache directories made writable — see _repair_restored_cache)"
            % (path, uid, appid, e, os.getuid()))
        return False


def _repair_restored_cache(cache_dir, appid):
    """Repair a restored ART cache the manager could not chown to the app uid (7b): the
    manager-owned cache can never recompile as-is — dex2oat fails on chmod of an existing
    manager-owned .dex (EPERM, leaving 0-byte files), and fails on create once they are
    deleted (the cache dir is 0755 manager-owned, the app is a different uid). So:
    (a) delete any 0-byte files in the restored cache; (b) delete the regenerable *.dex
    outputs — NOT *.vdex, which are inputs dex2oat reuses (deleting them would force full
    re-verification); only a fresh file created by the app itself can be chmodded by
    dex2oat, proven by C1's privileged-chown recovery (3 compiles, 0 fails, exact sizes)
    and by first-launch cache builds as the app uid; (c) chmod the restored cache
    DIRECTORIES 0777 via the tolerant _chmod_tree_world so the app uid can create the
    fresh files. Returns (n_zero, n_dex) removed. Never raises."""
    n_zero = n_dex = 0
    for root, _dirs, files in os.walk(cache_dir):
        for name in files:
            p = os.path.join(root, name)
            try:
                if os.path.getsize(p) == 0:
                    os.remove(p)
                    n_zero += 1
                    continue
                if name.endswith(".dex"):
                    os.remove(p)
                    n_dex += 1
            except OSError:
                pass
    _chmod_tree_world(cache_dir)
    log("move-back: repaired restored ART cache %s for %s (removed %d 0-byte files and %d .dex "
        "outputs; .vdex files kept; cache directories made world-writable so ART rebuilds the "
        "outputs as the app on next launch)" % (cache_dir, appid, n_zero, n_dex))
    return n_zero, n_dex


def move_app_to_internal(appid):
    """move a wrapper app's APK and ART cache back from the USB drive to flash, then hand the
    restored files to the app's uid (see _app_uid/_chown_app_tree): a move-back that leaves
    manager-owned files makes the app's next ART recompile fail with EPERM (C's stale-cache
    finding (c)). When the chown fails (or the app uid is unknown, so no chown was
    attempted), the restored ART cache is repaired instead (_repair_restored_cache):
    its regenerable .dex outputs are removed and its directories made writable, so ART
    rebuilds them as the app on next launch. When the chown succeeds the .dex files are
    kept — no deletion, no forced recompile. app.apk is never touched by the repair
    (world-readable; ART maps it read-only)."""
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    d = os.path.join(APPS, appid)
    app_uid = _app_uid(d)
    if app_uid is None:
        log("move-back: cannot tell %s's uid (no file the app itself created under run/) — restored "
            "files stay owned by the manager; the restored ART cache is repaired on move-back "
            "instead (recompile outputs removed, cache directories made writable — see "
            "_repair_restored_cache)" % appid)
    msgs, ok = [], True
    for label, srcp in (("app.apk", os.path.join(d, "app.apk")),
                        ("ART cache", os.path.join(d, ART_CACHE))):
        if not os.path.islink(srcp):
            msgs.append("%s: already internal" % label)
            continue
        target = os.path.realpath(srcp)
        if not os.path.exists(target):
            msgs.append("%s: the USB copy is gone (is the drive connected?)" % label)
            ok = False
            continue
        good, msg = _move_back(srcp, target)
        msgs.append("%s: %s" % (label, msg))
        if not good:
            ok = False
            break
        # the manager copied the files back as itself; ART runs as the app, so hand the restored
        # files to the app's uid or the next recompile fails with EPERM (C's stale-cache finding (c))
        if app_uid is None:
            if label == "ART cache":
                n_zero, n_dex = _repair_restored_cache(srcp, appid)
                msgs.append("%s: restored but the app uid is unknown (no chown attempted) — "
                            "recompile outputs removed (%d .dex + %d 0-byte files); ART will "
                            "rebuild them as the app on next launch" % (label, n_dex, n_zero))
            else:
                msgs.append("%s: restored but the app uid is unknown (no chown attempted) — "
                            "see nrmgr.log" % label)
        elif not _chown_app_tree(srcp, app_uid, appid):
            if label == "ART cache":
                n_zero, n_dex = _repair_restored_cache(srcp, appid)
                msgs.append("%s: restored but could not be chowned to the app uid %d — "
                            "recompile outputs removed (%d .dex + %d 0-byte files); ART will "
                            "rebuild them as the app on next launch (see nrmgr.log)"
                            % (label, app_uid, n_dex, n_zero))
            else:
                msgs.append("%s: restored but could not be chowned to the app uid %d — see "
                            "nrmgr.log; the restored ART cache is repaired instead (recompile "
                            "outputs removed, cache directories made world-writable) and ART "
                            "rebuilds them as the app on next launch"
                            % (label, app_uid))
    if ok:
        # the app is fully back on flash: drop its (now empty) folder on the drive, if it is empty
        try:
            _on, _okk, _drv = app_usb_state(appid)
            if not _on:
                drive = atl_usb_drive()
                if drive:
                    os.rmdir(_usb_app_dir(drive, appid))
        except OSError:
            pass
        try:
            os.remove(os.path.join(d, "run", "usb-rt-identity"))
        except OSError:
            pass
        status("moved %s back to internal storage" % appid)
        return True, "moved back to internal storage (%s)" % "; ".join(msgs)
    return False, "; ".join(msgs)


def runtime_on_usb():
    """(on_usb, target) for the shared runtime: rt/ is a symlink (target is the resolved path, or None)"""
    rt = os.path.join(D, "rt")
    if os.path.islink(rt):
        return True, os.path.realpath(rt)
    return False, None


def runtime_available():
    """True if the runtime can start (rt/AppRun is executable through any symlink)."""
    p = os.path.join(D, "rt", "AppRun")
    return os.path.isfile(p) and os.access(p, os.X_OK)


def runtime_usb_drive(fresh=True):
    """Return the mounted drive containing the active shared runtime, or None."""
    on_usb, target = runtime_on_usb()
    if not on_usb or not target:
        return None
    for drive in detect_usb_drives(fresh=fresh):
        try:
            if os.path.commonpath((os.path.realpath(drive["mount"]), os.path.realpath(target))) == os.path.realpath(drive["mount"]):
                return drive
        except (OSError, ValueError):
            continue
    return None


def _external_app_dir(appid, drive=None):
    drive = drive or runtime_usb_drive()
    if not drive:
        return None
    return os.path.join(drive["mount"], USB_DIR, appid)


def _upload_temp_path(name):
    """Stage large APK uploads/URL downloads on the external runtime drive when available."""
    drive = runtime_usb_drive()
    if drive and drive.get("usable"):
        root = os.path.join(drive["mount"], USB_DIR, ".incoming")
        os.makedirs(root, exist_ok=True)
        _chmod_best_effort(root, 0o777)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "upload.apk"))[:80]
        return os.path.join(root, "%d-%d-%s" % (os.getpid(), threading.get_ident(), safe))
    os.makedirs(WORK, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "upload.apk"))[:80]
    return os.path.join(WORK, "%d-%d-%s" % (os.getpid(), threading.get_ident(), safe))


def _usb_exec_test(mount):
    """Execute the small, statically linked ARM probe from the actual USB mount."""
    source = os.path.join(D, "bin", "usb-exec-probe")
    probe = os.path.join(mount, USB_DIR, ".atl-usb-exec-probe-%d" % os.getpid())
    try:
        os.makedirs(os.path.dirname(probe), exist_ok=True)
        shutil.copyfile(source, probe)
        _chmod_best_effort(probe, 0o755)
        result = subprocess.run([probe], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=8)
        return result.returncode == 0, (result.stderr.decode("utf-8", "replace")[-240:] if result.stderr else "")
    except Exception as e:
        return False, str(e)
    finally:
        try: os.remove(probe)
        except OSError: pass


def _runtime_archive_check(archive_path, mount):
    """Validate bundle checksum, member types, traversal, count, size and required ATL runtime files."""
    checksum_path = os.path.join(os.path.dirname(archive_path), USB_RUNTIME_CHECKSUM)
    try:
        expected = open(checksum_path, "r", encoding="ascii").read().strip().split()[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            return False, "runtime checksum file is malformed", 0
        actual = _file_sha256(archive_path)
        if actual != expected:
            return False, "runtime bundle checksum does not match; copy it to the USB drive again", 0
        count = total = 0
        seen = set()
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf:
                name = member.name.replace("\\", "/")
                while name.startswith("./"):
                    name = name[2:]
                # tarfile preserves the conventional trailing slash on directory entries.
                if member.isdir():
                    name = name.rstrip("/")
                parts = name.split("/")
                if not name or name.startswith("/") or any(x in ("", ".", "..") for x in parts):
                    return False, "runtime archive contains an unsafe path", 0
                if parts[0] != USB_RUNTIME_DIR:
                    return False, "runtime archive does not contain the expected runtime/ folder", 0
                if member.issym() or member.islnk() or member.isdev() or member.isfifo() or not (member.isdir() or member.isfile()):
                    return False, "runtime archive contains a link or unsupported file type", 0
                if name in seen and not member.isdir():
                    return False, "runtime archive contains duplicate file paths", 0
                seen.add(name)
                count += 1
                if count > 150000:
                    return False, "runtime archive contains too many files", 0
                if member.isfile():
                    total += member.size
                    if member.size < 0 or total > USB_RUNTIME_MAX_BYTES:
                        return False, "runtime archive is larger than the supported 1 GB limit", 0
            required = {"runtime/AppRun", "runtime/IMAGE", "runtime/atl/bin/dex2oat-nr",
                        "runtime/atl/sys/lib/libc.so.6"}
            if not required.issubset(seen):
                return False, "runtime bundle is incomplete (required ART/runtime files are missing)", 0
        free = _usb_free_mb(mount)
        if free is not None and free * (1 << 20) < total + (32 << 20):
            return False, "not enough free space on the USB drive for the runtime plus a safety margin", total
        return True, "runtime archive verified", total
    except (OSError, ValueError, tarfile.TarError, IndexError) as e:
        return False, "cannot verify runtime archive (%s)" % e, 0


def _extract_runtime_archive(archive_path, staging):
    """Extract only regular files/directories into a fresh, non-symlink staging tree."""
    os.makedirs(staging, mode=0o755)
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf:
            name = member.name.replace("\\", "/")
            while name.startswith("./"):
                name = name[2:]
            if member.isdir():
                name = name.rstrip("/")
            parts = name.split("/")
            if not name or not parts or parts[0] != USB_RUNTIME_DIR or any(x in ("", ".", "..") for x in parts):
                raise ValueError("unsafe runtime archive path")
            rel = os.path.join(*parts[1:]) if len(parts) > 1 else ""
            dest = os.path.join(staging, rel) if rel else staging
            if os.path.commonpath((os.path.realpath(staging), os.path.abspath(dest))) != os.path.realpath(staging):
                raise ValueError("runtime archive path escaped staging directory")
            if member.isdir():
                os.makedirs(dest, exist_ok=True)
                _chmod_best_effort(dest, 0o755)
            elif member.isfile():
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                source = tf.extractfile(member)
                if source is None:
                    raise ValueError("runtime archive entry has no contents")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(dest, flags, 0o755 if member.mode & 0o111 else 0o644)
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(source, out, 1 << 20)
                _chmod_best_effort(dest, 0o755 if member.mode & 0o111 else 0o644)
            else:
                raise ValueError("runtime archive contains an unsupported entry")
    required = (os.path.join(staging, "AppRun"), os.path.join(staging, "IMAGE"),
                os.path.join(staging, "atl", "bin", "dex2oat-nr"),
                os.path.join(staging, "atl", "sys", "lib", "libc.so.6"))
    if not all(os.path.isfile(x) for x in required):
        raise ValueError("runtime extraction is incomplete")
    _chmod_best_effort(staging, 0o755)
    _chmod_best_effort(os.path.join(staging, "AppRun"), 0o755)


def install_runtime_to_usb(mount):
    """Verify and atomically activate the runtime bundle on a selected USB drive."""
    drives = detect_usb_drives(fresh=True)
    drive = next((d for d in drives if d["mount"] == mount and d.get("usable")), None)
    if not drive:
        return False, "select a mounted, writable USB drive first"
    bundle_dir = os.path.join(mount, USB_DIR)
    archive_path = os.path.join(bundle_dir, USB_RUNTIME_BUNDLE)
    if not os.path.isfile(archive_path) or not os.path.isfile(archive_path + ".sha256"):
        return False, "copy atl-runtime32.tar.gz and atl-runtime32.tar.gz.sha256 into the USB drive's webosatl folder first"
    ok, why, total = _runtime_archive_check(archive_path, mount)
    if not ok:
        return False, why
    ok, msg = claim_usb_drive(mount)
    if not ok:
        return False, msg
    exec_ok, exec_msg = _usb_exec_test(mount)
    if not exec_ok:
        root_ok, root_msg, _details = root_control("usb-exec", mount)
        if not root_ok:
            return False, ("this USB drive is mounted no-exec and Root Edition could not enable execution (%s). "
                           "Enable Root Edition in ATL settings, then retry" % (root_msg or exec_msg))
        exec_ok, exec_msg = _usb_exec_test(mount)
        if not exec_ok:
            return False, ("the TV still cannot execute ARM binaries from this USB drive (%s). "
                           "The runtime was not activated; try another USB port/drive" % (exec_msg or "exec test failed"))
    final = os.path.join(bundle_dir, USB_RUNTIME_DIR)
    staging = os.path.join(bundle_dir, ".runtime-installing-%d" % os.getpid())
    backup = os.path.join(bundle_dir, ".runtime-previous-%d" % os.getpid())
    old_rt = os.path.join(D, "rt")
    old_backup = os.path.join(D, ".rt-internal-backup-%d" % os.getpid())
    try:
        _remove_tree(staging)
        _extract_runtime_archive(archive_path, staging)
        # The only directory switch is on the USB filesystem; previous runtime is kept until the new tree verifies.
        if os.path.lexists(final):
            if os.path.lexists(backup):
                _remove_tree(backup)
            os.rename(final, backup)
        os.rename(staging, final)
        link_tmp = old_rt + ".usb-new"
        try:
            if os.path.lexists(link_tmp):
                _remove_tree(link_tmp)
            os.symlink(final, link_tmp)
            if os.path.lexists(old_rt):
                if os.path.isdir(old_rt) and not os.path.islink(old_rt):
                    os.rename(old_rt, old_backup)
                else:
                    os.rename(old_rt, old_backup)
            os.replace(link_tmp, old_rt)
            if not runtime_available():
                raise OSError("the activated USB runtime is not executable")
        except Exception:
            try:
                if os.path.lexists(old_rt) and os.path.islink(old_rt):
                    os.unlink(old_rt)
                if os.path.lexists(old_backup):
                    os.rename(old_backup, old_rt)
            except OSError:
                pass
            raise
        # Keep rollback until the active link is known good. Cleanup failure must never roll back a working link.
        if os.path.lexists(old_backup):
            try:
                _remove_tree(old_backup)
            except OSError as cleanup_error:
                log("USB runtime: could not remove old internal runtime backup:", repr(cleanup_error))
        if os.path.lexists(backup):
            try:
                _remove_tree(backup)
            except OSError as cleanup_error:
                log("USB runtime: previous USB runtime backup remains:", repr(cleanup_error))
        _usb_cache["at"] = 0
        status("ATL runtime activated from USB: %s (%.1f MB unpacked)" % (mount, total / 1048576.0))
        return True, "runtime installed on USB and activated. The manager will restart its TV window; Android apps can now be added."
    except Exception as e:
        _remove_tree(staging)
        if os.path.lexists(backup):
            if os.path.lexists(final):
                _remove_tree(final)
            try: os.rename(backup, final)
            except OSError: pass
        log("USB runtime install failed:", repr(e))
        return False, "runtime install failed safely (%s); the previous runtime was kept" % e


def storage_move(appid, to):
    """the /api/storage/move handler: appid is a wrapper id, to is "usb" or "internal".
    The shared runtime uses the separate verified USB-first activation flow."""
    if to not in ("usb", "internal"):
        return False, "need to=usb|internal"
    if appid == "runtime":
        return False, "the shared runtime cannot move to a USB drive (it holds symlinks)"
    return move_app_to_usb(appid) if to == "usb" else move_app_to_internal(appid)


def storage_status():
    """everything the Storage card needs: internal free, the USB drives, which drive is the ATL drive,
    the jail files (the move feature is off without them), and per-app USB state (also the
    absent-drive guard's view, and whether the USB ART cache holds 0-byte files)"""
    # The Storage page must notice a bundle copied moments ago, not wait for the 30-second probe cache.
    drives = detect_usb_drives(fresh=True)
    drive = atl_usb_drive()
    jail_conf, jail_reason = jail_files()
    apps = []
    for a in installed():
        on_usb, ok, drv = app_usb_state(a["id"])
        apps.append({"id": a["id"], "title": a["title"], "on_usb": on_usb, "usb_ok": ok, "usb_drive": drv,
                     "usb_cache_bad": _usb_cache_has_zero_bytes(os.path.join(APPS, a["id"]))})
    on_usb, rt_target = runtime_on_usb()
    active_drive = runtime_usb_drive(fresh=False) if on_usb else None
    for item in drives:
        item["runtime_active"] = bool(active_drive and item["mount"] == active_drive["mount"])
    return {"internal_free_mb": free_mb(), "drives": drives,
            "atl_drive": drive["mount"] if drive else None,
            "runtime": {"ready": runtime_available(), "on_usb": on_usb,
                        "target": rt_target, "drive": active_drive["mount"] if active_drive else None},
            "jail": {"ok": jail_conf is not None, "reason": jail_reason or ""},
            "apps": apps}


def _log_tail(path, n):
    """the last n bytes of a file (from a line start), or None"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            data = f.read()
    except OSError:
        return None
    if size > n and b"\n" in data:
        data = b"[... start left out ...]\n" + data.split(b"\n", 1)[1]
    return data


def problem_report(appid):
    """(zip, summary, file name) for one app, or for the manager and all apps (appid "all")"""
    try:
        mv = json.load(open(os.path.join(D, "appinfo.json"))).get("version", "?")
    except (OSError, ValueError):
        mv = "?"
    try:
        rtv = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        rtv = "?"
    fields = [("Build", "ATL WebOS Non-Rooted, manager %s" % mv), ("Runtime", rtv)] + gpu_fields()
    if appid == "all":
        apps = [(a["id"], os.path.join(APPS, a["id"])) for a in installed()]
        files = [("manager/%s" % n, os.path.join(RUN, n))
                 for n in ("manager.log", "nrmgr.log", "nrmgr.out", "nrui.log", "shim.log")]
        files.append(("manager/gpu.txt", gpu_check().get("_raw", "").encode()))
        # each app's last run too (the end of each log), so one report covers every app
        for a in installed():
            r = os.path.join(APPS, a["id"], "run")
            for n in ("nr.log", "app.log", "shim.log", "vdec.log"):
                data = _log_tail(os.path.join(r, n), 393216)
                if data:
                    files.append(("apps/%s/%s" % (report.safe_name(a["title"]), n), data))
            files += webview_files(r, "apps/%s/" % report.safe_name(a["title"]))
        lay = engine_layout() if os.path.isfile("/usr/lib/libcbe.so") else None
        if lay:
            files.append(("webview-engine-layout.txt", lay))
        return report.tv_report(apps, fields, files)
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        raise ValueError("unknown app")
    d = os.path.join(APPS, appid)
    r = os.path.join(d, "run")
    logs = [("app.log", r + "/app.log"), ("shim.log", r + "/shim.log"), ("vdec.log", r + "/vdec.log"),
            ("launcher.log", r + "/nr.log")]
    # the TV web engine of the app's WebViews: the helper's own log (steps, crash report), the engine's output and,
    # once the app has used it, the engine's class layouts read from this TV's libraries (engdump.py)
    files = [("manager-activity.log", report.lines_about(LOG, appid))] + webview_files(r)
    return report.app_report(appid, d, logs, fields, files, settings=read_settings(appid))


def engine_layout():
    """this TV's web engine vtables (engdump.py, cached in run/), or None; never raises"""
    try:
        import engdump
        return engdump.cached(RUN)
    except Exception as e:
        return ("# engdump failed: %r\n" % e).encode()


def webview_files(rundir, prefix=""):
    """[(name in the report, bytes)] of an app's TV web engine files, when it used the engine"""
    c = os.path.join(rundir, "cbe")
    if not os.path.isdir(c):
        return []
    out = [(prefix + "webview-helper.log", _log_tail(os.path.join(c, "atlcbe.log"), 131072)),
           (prefix + "webview-engine.log", _log_tail(os.path.join(c, "cbe.log"), 131072)),
           (prefix + "webview-window-test.txt", _log_tail(os.path.join(c, "autotry.txt"), 16384))]
    if not prefix:
        out.append(("webview-engine-layout.txt", engine_layout()))
    return [(n, b) for n, b in out if b]


# the extra logging lines of the app launcher (RUN_SH) before 0.2.180, and since: the switch file keeps it on
XL_RUN_OLD = b'''if [ -f "$R/extra-logging-next" ]; then
	mv -f "$R/extra-logging-next" "$R/extra-logging"; LIM=2097152; XL=true
'''
XL_RUN_NEW = b'''if [ -f "$R/extra-logging-on" ] || [ -f "$R/extra-logging-next" ]; then
	rm -f "$R/extra-logging-next"; : > "$R/extra-logging"; LIM=2097152; XL=true
'''


def _launcher(appid):
    """path and text of the app's launcher script (bin/run.sh; bin/run when it is the script, not the video helper)"""
    for name in ("bin/run.sh", "bin/run"):
        p = os.path.join(APPS, appid, name)
        try:
            with open(p, "rb") as f:
                data = f.read(1 << 20)
        except OSError:
            continue
        if not data.startswith(b"\x7fELF"):
            return p, data
    return None, b""


def launcher_keeps_extra(appid):
    """the app's launcher knows the extra logging switch (made from 0.2.180 on, or updated by upgrade_launcher_extra)"""
    return report.EXTRA_KEEP.encode() in _launcher(appid)[1]


def upgrade_launcher_extra(appid):
    """apps installed before 0.2.180: their launcher logged more only at the start after the request. Where the
    app's files are writable (webOS installed them so on the test TV; elsewhere the page asks for Reinstall), its
    extra logging lines are replaced by those of RUN_SH and the rest of the script stays as it is. A new file
    replaces the old one, so a launcher that is running keeps reading the old one."""
    p, data = _launcher(appid)
    if not p or XL_RUN_NEW in data or XL_RUN_OLD not in data or XL_RUN_NEW.decode() not in RUN_SH:
        return False
    tmp = p + ".atl-tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data.replace(XL_RUN_OLD, XL_RUN_NEW, 1))
        os.chmod(tmp, os.stat(p).st_mode & 0o7777)
        os.replace(tmp, p)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


# launchers made before 0.2.188 read the boot image's sizes with busybox wc -c, which reads the whole files (boot.oat
# is 19 MB): 0.39 s of every start on a 1.2 GB TV. The manager's start rewrites that expression where the app's
# files are writable (the stamp it gives is the same); elsewhere a Reinstall brings the new launcher.
STAMP_RUN_OLD = b'$(wc -c < "$B/boot.art" 2>/dev/null | tr -d \' \') $(wc -c < "$B/boot.oat" 2>/dev/null | tr -d \' \')"'
STAMP_RUN_NEW = b'$(stat -c %s "$B/boot.art" 2>/dev/null) $(stat -c %s "$B/boot.oat" 2>/dev/null)"'


# launchers made before 0.2.191 start the hardware video helper without ATLVDEC_CAPS and ATL without
# ATL_HWDEC_CAPS: ATL then advertises what it did before (AVC, HEVC, VP9 at 1080p). Rewritten like the stamp.
CAPS_RUN = [
    (b'ATLVDEC_WINID_FILE="$V.winid" \\\n', b'ATLVDEC_WINID_FILE="$V.winid" ATLVDEC_CAPS="$R/hwcaps.json" \\\n'),
    (b'HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V"\n', b'HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V ATL_HWDEC_CAPS=$R/hwcaps.json"\n'),
]


# launchers made before 0.2.222 do not read the manager's General settings (run/general.conf): the line that collects
# the app's ENV_ settings reads that file first. Rewritten like the stamp.
GENERAL_RUN = (b"""EXTRA=$( (sed -n 's/^ENV_//p' "$D/apk.conf"; """,
               b"""EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; """)


# v0.2.224 app launchers have per-app scroll-step support but predate startup timing and Background=Keep alive.
# Only exact known fragments are rewritten; custom/unknown launchers are left untouched.
ROOT_TIMING_RUN = (
    b'''SC=$(cv SOFTCURSOR)
SCR=$(cv DPADSCROLL); case "$SCR" in 1|3|5) ;; *) SCR=3 ;; esac
HW=$(cv HWDEC)
''',
    b'''SC=$(cv SOFTCURSOR)
SCR=$(cv DPADSCROLL); case "$SCR" in 1|3|5) ;; *) SCR=3 ;; esac
TIMING=$(cv TIMING)
HW=$(cv HWDEC)
'''
)
ROOT_BACKGROUND_RUN = (
    b'''else
	HWENV=; SHENV=
	o "hardware video off"
fi
# WebViews on the TV's own web engine''',
    b'''else
	HWENV=; SHENV=
	o "hardware video off"
fi
BG=$(cv BACKGROUND)
case "$BG" in
	keep|auto) SHENV="$SHENV XDGSHIM_HOME_CLOSE=0" ;;
	*) BG=close ;;
esac
# WebViews on the TV's own web engine'''
)
ROOT_SESSION_RUN = (
    b'''env $XENV XDG_RUNTIME_DIR=/tmp/xdg XDGSHIM_APPID=$ID XDGSHIM_TI="$R/ti" $SHENV ${DP:+XDGSHIM_DPAD=$DP} ${SC:+XDGSHIM_SOFTCURSOR=$SC} XDGSHIM_SCROLL=$SCR "$M/bin/xdgshim" -1 "$S" 2>> "$R/shim.log" &''',
    b'''SHOWN_FILE=$R/window.shown
[ -n "$CBEENV" ] && SHOWN_FILE=$R/cbe/owner.shown
rm -f "$SHOWN_FILE"
echo "ATL shim session start $(date +%s)" >> "$R/shim.log"
env $XENV XDG_RUNTIME_DIR=/tmp/xdg XDGSHIM_APPID=$ID XDGSHIM_TI="$R/ti" $SHENV XDGSHIM_SHOWN="$SHOWN_FILE" ${DP:+XDGSHIM_DPAD=$DP} ${SC:+XDGSHIM_SOFTCURSOR=$SC} XDGSHIM_SCROLL=$SCR "$M/bin/xdgshim" -1 "$S" 2>> "$R/shim.log" &'''
)


ROOT_STARTUP_RUN = (
    b'''o "start $ID uid $(id -u) $(awk '/MemAvailable/{printf "avail=%dMB", $2/1024}' /proc/meminfo)${XENV:+ extra logging}"
rec "{\"ev\": \"start\", \"t\": $(date +%s), \"up\": $(up), \"extra\": $XL}"
''',
    b'''o "start $ID uid $(id -u) $(awk '/MemAvailable/{printf "avail=%dMB", $2/1024}' /proc/meminfo)${XENV:+ extra logging}"
TIMING=$(sed -n 's/^TIMING=//p' "$R/settings.conf" 2>/dev/null | head -n 1)
[ "$TIMING" = 0 ] || TIMING=1
if [ "$TIMING" = 1 ]; then
	START_UP=$(up)
	o "startup benchmark: launch begin uptime=$START_UP"
fi
rm -f "$R/window.shown" "$R/cbe/owner.shown"
rec "{\"ev\": \"start\", \"t\": $(date +%s), \"up\": $(up), \"extra\": $XL}"
'''
)
ROOT_SHIM_PID_RUN = (
    b'''SHIM=$!
''',
    b'''SHIM=$!
o "window helper pid $SHIM"
'''
)
ROOT_WAYLAND_RUN = (
    b'''o "wayland socket $( [ -S "$S" ] && echo ok || echo missing) after $i polls"
''',
    b'''o "wayland socket $( [ -S "$S" ] && echo ok || echo missing) after $i polls"
if [ "$TIMING" = 1 ]; then
	WAYLAND_MS=$(awk -v a="$START_UP" -v b="$(up)" 'BEGIN {printf "%.1f", (b-a)*1000}')
	o "startup benchmark: wayland socket ready ms=$WAYLAND_MS"
fi
'''
)
ROOT_ATL_PID_RUN = (
    b'''o "ATL pid $ATL (kernel $(uname -r))"
''',
    b'''o "ATL pid $ATL (kernel $(uname -r))"
if [ "$TIMING" = 1 ]; then
	SPAWN_MS=$(awk -v a="$START_UP" -v b="$(up)" 'BEGIN {printf "%.1f", (b-a)*1000}')
	o "startup benchmark: ATL process spawned ms=$SPAWN_MS"
fi
'''
)

def upgrade_launcher_root(appid):
    """Add background retention and first-window timing markers to known v0.2.224 launchers."""
    p, data = _launcher(appid)
    if not p:
        return False
    new = data
    for old_fragment, new_fragment, marker in (
            (ROOT_STARTUP_RUN[0], ROOT_STARTUP_RUN[1], b"startup benchmark: launch begin"),
            (ROOT_SHIM_PID_RUN[0], ROOT_SHIM_PID_RUN[1], b"window helper pid $SHIM"),
            (ROOT_WAYLAND_RUN[0], ROOT_WAYLAND_RUN[1], b"startup benchmark: wayland socket ready"),
            (ROOT_ATL_PID_RUN[0], ROOT_ATL_PID_RUN[1], b"startup benchmark: ATL process spawned")):
        if old_fragment in new and marker not in new and new_fragment.decode() in RUN_SH:
            new = new.replace(old_fragment, new_fragment, 1)
    if ROOT_TIMING_RUN[0] in new and ROOT_TIMING_RUN[1].decode() in RUN_SH:
        new = new.replace(ROOT_TIMING_RUN[0], ROOT_TIMING_RUN[1], 1)
    if ROOT_BACKGROUND_RUN[0] in new and ROOT_BACKGROUND_RUN[1].decode() in RUN_SH:
        new = new.replace(ROOT_BACKGROUND_RUN[0], ROOT_BACKGROUND_RUN[1], 1)
    if ROOT_SESSION_RUN[0] in new and ROOT_SESSION_RUN[1].decode() in RUN_SH:
        new = new.replace(ROOT_SESSION_RUN[0], ROOT_SESSION_RUN[1], 1)
    if new == data:
        return False
    tmp = p + ".atl-tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(new)
        os.chmod(tmp, os.stat(p).st_mode & 0o7777)
        os.replace(tmp, p)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def upgrade_launcher_stamp(appid):
    """replace the old size check (STAMP_RUN_OLD) and add the decoder capability file (CAPS_RUN) in the app's
    launcher; True if it was rewritten"""
    p, data = _launcher(appid)
    if not p:
        return False
    new = data
    if STAMP_RUN_OLD in new and STAMP_RUN_NEW.decode() in RUN_SH:
        new = new.replace(STAMP_RUN_OLD, STAMP_RUN_NEW, 1)
    if all(o in new for o, _n in CAPS_RUN) and all(n.decode() in RUN_SH for _o, n in CAPS_RUN):
        for o, n in CAPS_RUN:
            new = new.replace(o, n, 1)
    if GENERAL_RUN[0] in new and GENERAL_RUN[1].decode() in RUN_SH:
        new = new.replace(GENERAL_RUN[0], GENERAL_RUN[1], 1)
    if new == data:
        return False
    tmp = p + ".atl-tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(new)
        os.chmod(tmp, os.stat(p).st_mode & 0o7777)
        os.replace(tmp, p)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def upgrade_app_helpers(appid):
    """an app's bin/run (the hardware video helper, atlvdec) and bin/libatlcbe.so are copies the manager put in when it
    made the app, so a manager update never reached them: apps made earlier ran the helper of 10 Dec, which
    ignored Mode B's audio (2026-12-11), while their settings asked for it. Replaced here with the manager's copies
    where they differ and the app's files are writable (a new file: a helper that is running keeps the old one); an
    app whose bin/run is the script (made by a manager without the helper) is left as it is. Names of the files
    replaced."""
    done = []
    b = os.path.join(APPS, appid, "bin")
    for src, name, mode in ((os.path.join(D, "bin", "atlvdec"), "run", 0o755),
                            (os.path.join(D, "bin", "libatlcbe.so"), "libatlcbe.so", 0o644)):
        dst = os.path.join(b, name)
        try:
            with open(src, "rb") as f:
                new = f.read()
            with open(dst, "rb") as f:
                old = f.read()
        except OSError:
            continue  # the manager or the app has no such file
        if old == new or (name == "run" and not old.startswith(b"\x7fELF")):
            continue
        tmp = dst + ".atl-tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(new)
            os.chmod(tmp, mode)
            os.replace(tmp, dst)
            done.append(name)
        except OSError as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            # an app made by 0.2.203's manager or older: its bin/ is root's 0755. Said, not skipped in silence
            log("helper of %s not updated (%s): Rebuild the app on the manager page" % (appid, e.strerror or e))
            try:
                title = json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("title", appid)
            except (OSError, ValueError):
                title = appid
            status("%s has an old video helper: press Rebuild on it in the manager page" % title)
    return done


def extra_logging(appid, on=True):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid, "run")):
        return False, "unknown app"
    try:
        report.request_extra(os.path.join(APPS, appid, "run"), on)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if not on:
        return True, "extra logging is off from the next start of the app"
    if not launcher_keeps_extra(appid):
        upgrade_launcher_extra(appid)
    if not launcher_keeps_extra(appid):
        return True, ("extra logging is on for the next start only: this app was installed by an older ATL WebOS, "
                      "tap Reinstall once so it stays on. Open the app on the TV, make the problem happen, then tap Get report")
    return True, ("extra logging is on for every start of the app until you turn it off: open the app on the TV, make "
                  "the problem happen, then tap Get report")


def app_id_for(pkg):
    slug = re.sub(r"[^a-z0-9]", "", (pkg or "app").lower())[-40:] or "app"
    return PREFIX + slug


RUN_SH = r"""#!/bin/sh
# bin/run.sh of a ATL WebOS no-root app (made by the manager io.github.sarahahzub.webosatl): starts the manager's shared ATL runtime
# with this app's APK. Data and logs are in this app's run/ folder. bin/run is atlvdec (the hardware video helper):
# started by SAM it execs this script; started here with a socket path it is the helper. LG's media pipeline only
# accepts (and shows the picture of) a player whose exe is the app's bin/run, the exe of the app's luna role.
D=$(cd "$(dirname "$0")/.." && pwd)
ID=$(basename "$D")
M=$(dirname "$D")/@MANAGER@
R=$D/run
mkdir -p "$R/home" "$R/data" 2>/dev/null
# shellcheck disable=SC3045  # BusyBox ash and dash have ulimit -c
ulimit -c 0  # no core files: the TV writes them into the app folder (core_pattern "core"), 100-400 MB each
umask 022  # logs readable by the manager (another user): its phone page makes the problem reports
# The manager (another user) moves app data to USB, so it must be able to read and delete what the app
# creates under run/home and run/data. Open dirs to a+rwx and files to a+r at the start and end of each
# run. find without -L doesn't follow symlinks, so data already on USB is left alone. Permissions are
# only ever added.
fixperm() { for t in home data; do
	[ -d "$R/$t" ] || continue
	find "$R/$t" -type d -exec chmod a+rwx {} \; 2>/dev/null
	find "$R/$t" -type f -exec chmod a+r {} \; 2>/dev/null
done; }
fixperm
# problem reports (manager page "Get report", report.py): the last 3 runs' logs are kept (<log>, .run1, .run2) and
# run/runs.log records each start and how it ended
rot() {
	[ -f "$1.run1" ] && mv -f "$1.run1" "$1.run2"
	if [ ! -f "$1" ]; then rm -f "$1.run1"; return; fi
	cat "$1.1" "$1" > "$1.t" 2>/dev/null; rm -f "$1" "$1.1"
	if [ "$(wc -c < "$1.t")" -gt 1048576 ]; then  # like report.rotate: the first 256 KB and the last 768 KB
		{ dd if="$1.t" bs=262144 count=1 2>/dev/null; printf '\n[... ATL WebOS: the middle of this run left out ...]\n'; tail -c 786432 "$1.t"; } > "$1.run1"
		rm -f "$1.t"
	else
		mv -f "$1.t" "$1.run1"
	fi
}
for f in nr app shim vdec; do [ -f "$R/$f.log.prev" ] && [ ! -f "$R/$f.log.run1" ] && mv -f "$R/$f.log.prev" "$R/$f.log.run1"; rot "$R/$f.log"; done
# the TV web engine helper's logs (run/cbe) get every run appended (each starts with a "---- helper start" line):
# their last 256 KB stay, rewritten in place (the engine appends to cbe.log while it runs)
cbetrim() { for f in "$R/cbe/cbe.log" "$R/cbe/atlcbe.log"; do
	[ -f "$f" ] && [ "$(wc -c < "$f")" -gt 262144 ] && tail -c 262144 "$f" > "$f.t" && cat "$f.t" > "$f"
	rm -f "$f.t"
done; }
up() { cut -d' ' -f1 /proc/uptime; }
rec() { [ -f "$R/runs.log" ] && tail -n 29 "$R/runs.log" > "$R/runs.log.tmp" && mv -f "$R/runs.log.tmp" "$R/runs.log"; echo "$1" >> "$R/runs.log"; }
# extra logging (the page's switch: extra-logging-on stays until it is turned off; extra-logging-next is an older
# page's request for one start): debug logs only, no behaviour change; logs may grow 4x before they are trimmed
LIM=524288; XENV=; XL=false
if [ -f "$R/extra-logging-on" ] || [ -f "$R/extra-logging-next" ]; then
	rm -f "$R/extra-logging-next"; : > "$R/extra-logging"; LIM=2097152; XL=true
	XENV="XDGSHIM_DEBUG=1 ATL_KEY_TRACE=4000 ATL_TOUCH_DEBUG=1 ATL_HWDEC_DEBUG=1 ATLVDEC_SF_DEBUG=1 ATL_SWAPDIAG=1 ATLCBE_DEBUG=1"
else
	rm -f "$R/extra-logging"
fi
L=$R/nr.log
o() { echo "$(up) $*" >> "$L"; }
o "start $ID uid $(id -u) $(awk '/MemAvailable/{printf "avail=%dMB", $2/1024}' /proc/meminfo)${XENV:+ extra logging}"
TIMING=$(sed -n 's/^TIMING=//p' "$R/settings.conf" 2>/dev/null | head -n 1)
[ "$TIMING" = 0 ] || TIMING=1
if [ "$TIMING" = 1 ]; then
	START_UP=$(up)
	o "startup benchmark: launch begin uptime=$START_UP"
fi
rm -f "$R/window.shown" "$R/cbe/owner.shown"
rec "{\"ev\": \"start\", \"t\": $(date +%s), \"up\": $(up), \"extra\": $XL}"
# a toast names the problem on the TV (best effort: luna-send may be absent in the jail); the log line stays either way
toast() { for b in luna-send-pub luna-send; do command -v $b >/dev/null 2>&1 && $b -n 1 luna://com.webos.notification/createToast "{\"sourceId\":\"$ID\",\"message\":\"$1\"}" >/dev/null 2>&1 && return 0; done; return 0; }
title() { T=$(sed -n 's/.*"title"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$D/appinfo.json" 2>/dev/null | head -1); [ -n "$T" ] || T="$ID"; printf '%s' "$T" | tr -d '"\'; }
if [ ! -x "$M/rt/AppRun" ]; then
	o "the ATL WebOS manager (@MANAGER@) with the runtime is not installed"
	toast "ATL WebOS: $(title) needs the manager — reinstall ATL WebOS to use it"
	exit 1
fi
# the shared runtime link is a singleton in sticky /tmp: a removed manager can leave it dangling at a deleted rt,
# and this app's user cannot unlink another user's link. AppRun would fail on a missing ld-linux; say so instead.
if [ -L /tmp/atlnr/atl ] && [ ! -e /tmp/atlnr/atl ]; then
	rm -f /tmp/atlnr/atl 2>/dev/null
	if [ -L /tmp/atlnr/atl ]; then
		o "/tmp/atlnr/atl is dangling (a removed manager's runtime link) and cannot be replaced — restart the TV"
		toast "ATL WebOS: $(title) cannot start — restart the TV, then open ATL WebOS"
		exit 1
	fi
fi
# USB storage (rules 2 and 3): app.apk and the ART cache may live on a USB stick, as symlinks to it.
# The drive must be mounted before the app starts — a drive plugged in while the TV booted may be
# listed but not mounted. Refuse with a toast instead of letting ATL fail with "file doesn't seem
# to exist".
if [ -L "$D/app.apk" ] && [ ! -e "$D/app.apk" ]; then
	o "app.apk is a dangling symlink (the USB drive is not mounted)"
	toast "ATL WebOS: $(title) is on a USB drive — plug the USB drive in again"
	exit 1
fi
# Rule 2 safety net: ART writing straight onto USB makes 0-byte cache files. If the USB cache holds
# any, the cache is unusable — refuse so the manager page can offer the move back to internal.
if [ -L "$R/home/.cache/art/arm" ]; then
	ZERO=$(find -L "$R/home/.cache/art/arm" -type f -size 0c 2>/dev/null | head -1)
	if [ -n "$ZERO" ]; then
		o "USB ART cache holds 0-byte files ($ZERO) — refusing to start; move the app back to internal storage"
		toast "ATL WebOS: $(title) needs moving back to internal storage — open ATL WebOS"
		exit 1
	fi
fi
# install-time preparation: the manager compiled this app's code at install (run/home/.cache/art/arm/.atl-prep names
# the runtime). After a manager update those files belong to another runtime: drop them, ART compiles again now.
C=$R/home/.cache/art/arm
if [ -f "$C/.atl-prep" ]; then
	B=$M/rt/atl/lib/java/dex/art/oat/arm
	# stat, not wc -c: busybox wc reads the whole file (boot.oat is 19 MB), 0.39 s of every start on a 1.2 GB TV
	NOW="$(cat "$M/rt/IMAGE" 2>/dev/null) $(stat -c %s "$B/boot.art" 2>/dev/null) $(stat -c %s "$B/boot.oat" 2>/dev/null)"
	if [ "$(cat "$C/.atl-prep" 2>/dev/null)" != "$NOW" ]; then
		o "prepared ART cache is for another runtime: removed, ART compiles again"
		rm -f "$C"/* "$C/.atl-prep" 2>/dev/null
	fi
fi
# the install also unpacked the native libraries (run/data/app.apk_/.atl-libs: app.apk's size and mtime, the number
# of libraries). While app.apk is that file and the libraries are there, ATL skips its walk through the APK.
SKIPLIB=
LB=$R/data/app.apk_
if [ -f "$LB/.atl-libs" ] && [ ! -L "$D/app.apk" ]; then
	read -r LS LT LN < "$LB/.atl-libs"
	HAVE=$(ls "$LB/lib" 2>/dev/null | grep -v '\.atl-tmp$' | wc -l)
	if [ "$LS $LT" = "$(stat -c '%s %Y' "$D/app.apk" 2>/dev/null)" ] && [ "${LN:-x}" -le "$HAVE" ] 2>/dev/null; then
		SKIPLIB=1
		o "native libraries: unpacked at install ($LN), ATL does not look through the APK"
	else
		o "native libraries: the install's list does not match (app.apk or lib/ changed); ATL looks through the APK"
	fi
fi
# room to start: ATL writes caches, logs and app data from its first second; a full flash fails the start half way
FREE=$(df -k "$R" 2>/dev/null | awk 'NR==2 {print int($4/1024)}')
if [ -n "$FREE" ] && [ "$FREE" -lt 8 ]; then
	o "only $FREE MB free on the app storage: not starting"
	toast "ATL WebOS: not enough free space to start $(title) ($FREE MB free) - remove an app in ATL WebOS"
	exit 1
fi
# settings: run/settings.conf (written by the manager's page) over the defaults in apk.conf
cv() { v=$(sed -n "s/^$1=//p" "$R/settings.conf" 2>/dev/null | head -1); [ -n "$v" ] || v=$(sed -n "s/^$1=//p" "$D/apk.conf" 2>/dev/null | head -1); echo "$v"; }
DP=$(cv DPAD); [ "$DP" = mouse ] && DP=
SC=$(cv SOFTCURSOR)
SCR=$(cv DPADSCROLL); case "$SCR" in 1|3|5) ;; *) SCR=3 ;; esac
TIMING=$(cv TIMING)
HW=$(cv HWDEC)
# An app's views draw through Skia (libatlskia.so) on the GPU unless its settings say otherwise: SKIA=0 for GTK's own
# drawing, SKIA=1 for Skia on the CPU. GTK's renderer asks the driver for a fresh full-screen texture about every
# frame while an app redraws (a 1.2 GB TV, scrolling a React Native app: 88.4 MB/s of GPU memory, and the app closed for low
# memory within 16-25 s); Skia draws a window whole into one surface it reuses (5.4 MB/s on the same path, and it ran
# for over six minutes). On a TV whose GTK does not render with GL, ATL_SKIA_GPU falls back to Skia on the CPU.
SKIAENV="ATL_SKIA=1 ATL_SKIA_GPU=1"
case "$(cv SKIA)" in
	0) SKIAENV= ;;
	1) SKIAENV=ATL_SKIA=1 ;;
esac
mkdir -p /tmp/xdg 2>/dev/null
S=/tmp/xdg/wayland-$(echo "$ID" | tr . -)
# hardware video (HWDEC=0 in the app's settings: software decoding): atlvdec = this app's bin/run, socket V; the
# window is exported (XDGSHIM_EXPORT) so the helper can place the video plane under it and xdgshim cuts the hole
V=/tmp/xdg/atlvdec-$(echo "$ID" | tr . -)
VDEC=
if [ "$HW" != 0 ] && [ -x "$D/bin/run" ] && [ -f "$D/bin/run.sh" ] && [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	rm -f "$V.winid" "$V.winid.region"
	# what the TV's decoder takes (codecs, sizes, HDR/Dolby Vision/DTS flags): the helper writes it at every start,
	# keeping the TV's flags from the last start on the same firmware; ATL advertises from it (AtlHwCaps)
	env $XENV APPID=$ID SDL_WEBOS_ACCESS_POLICY_KEYS_BACK=true ATLVDEC_SDL=1 ATLVDEC_WINID_FILE="$V.winid" ATLVDEC_CAPS="$R/hwcaps.json" \
		"$D/bin/run" "$V" 2>> "$R/vdec.log" &
	VDEC=$!
	o "hardware video helper pid $VDEC"
	HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V ATL_HWDEC_CAPS=$R/hwcaps.json"
	SHENV="XDGSHIM_EXPORT=$V.winid XDGSHIM_NOOPAQUE=1"
	if grep -q '^video-hole=clear' "$M/rt/atl/FEATURES" 2>/dev/null; then SHENV="$SHENV XDGSHIM_HOLE=clear"; fi
else
	HWENV=; SHENV=
	o "hardware video off"
fi
BG=$(cv BACKGROUND)
case "$BG" in
	keep|auto) SHENV="$SHENV XDGSHIM_HOME_CLOSE=0" ;;
	*) BG=close ;;
esac
# WebViews on the TV's own web engine (LG's libcbe.so, the Chromium webOS runs its web apps on): the app's bin/run
# with libatlcbe.so next to it is the engine helper, started by ATL at the first WebView (android.webkit.CbeEngine);
# its window joins the surface group xdgshim makes this window own. Every WebView of every app uses it.
CBEENV=
cbetrim
if [ -f /usr/lib/libcbe.so ] && [ -f "$D/bin/libatlcbe.so" ] && \
   [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	mkdir -p "$R/cbe" 2>/dev/null
	CBEENV="ATL_WEBVIEW_ENGINE=lg ATL_CBE_EXE=$D/bin/run ATL_CBE_DATA=$R/cbe ATL_CBE_GROUP=$ID ATL_CBE_LDPATH=/mnt/bsppart/bsp/lib:/mnt/bsppart/bsp/usr/lib:/mnt/license/usr/lib"
	# the engine shows its window only once this ATL window is on screen (xdgshim writes the file then)
	CBEENV="$CBEENV ATLCBE_SHOWN=$R/cbe/owner.shown"
	SHENV="$SHENV XDGSHIM_GROUP=$ID XDGSHIM_SHOWN=$R/cbe/owner.shown"
	o "WebView engine: the TV's (LG)"
fi
# extractNativeLibs="false" (apk.conf LIBS_IN_APK=lib/<abi>/): Android loads the libraries from the APK and dladdr
# names them "<apk>!/lib/<abi>/<name>"; bionic's dladdr does the same for the unpacked ones (runtime 0.2.141+)
LIBENV=
LA=$(sed -n 's/^LIBS_IN_APK=//p' "$D/apk.conf" 2>/dev/null | head -1)
[ -n "$LA" ] && LIBENV="ATL_NATIVE_LIB_DIR=$R/data/app.apk_/lib ATL_NATIVE_LIB_APK=$D/app.apk!/$LA"
# the start splash (runtime compat17+, ATL zzz93533): LG's launch picture stays in the window until the app has
# drawn its content (LG removes its own at the window's first frame, often seconds before the app draws)
SPENV=
[ -f "$D/splash.png" ] && SPENV="ATL_START_SPLASH=$D/splash.png"
# XDGSHIM_TI: run/ti.in takes phone typing and test keys ("k <evdev code> <1|0>": no LG input, the screen can stay off)
SHOWN_FILE=$R/window.shown
[ -n "$CBEENV" ] && SHOWN_FILE=$R/cbe/owner.shown
rm -f "$SHOWN_FILE"
echo "ATL shim session start $(date +%s)" >> "$R/shim.log"
env $XENV XDG_RUNTIME_DIR=/tmp/xdg XDGSHIM_APPID=$ID XDGSHIM_TI="$R/ti" $SHENV XDGSHIM_SHOWN="$SHOWN_FILE" ${DP:+XDGSHIM_DPAD=$DP} ${SC:+XDGSHIM_SOFTCURSOR=$SC} XDGSHIM_SCROLL=$SCR "$M/bin/xdgshim" -1 "$S" 2>> "$R/shim.log" &
SHIM=$!
o "window helper pid $SHIM"
# the bridge makes its socket at once, but on a TV short of memory (apps in swap) its start can take more than the
# 4 s this waited (the manager failed that way), and the app then started without a display: up to 20 s while it runs
i=0; while [ ! -S "$S" ] && [ $i -lt 1000 ] && kill -0 $SHIM 2>/dev/null; do sleep 0.02; i=$((i+1)); done
o "wayland socket $( [ -S "$S" ] && echo ok || echo missing) after $i polls"
if [ "$TIMING" = 1 ]; then
	WAYLAND_MS=$(awk -v a="$START_UP" -v b="$(up)" 'BEGIN {printf "%.1f", (b-a)*1000}')
	o "startup benchmark: wayland socket ready ms=$WAYLAND_MS"
fi
# the manager's General settings (run/general.conf) first: the app's own ENV_ lines, later, win
EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; sed -n 's/^ENV_//p' "$R/settings.conf" 2>/dev/null) | tr '\n' ' ')
# atlfix32.so is optional. If the TV's loader can't load a preload (e.g. a symbol version is missing),
# the process dies at exec, so test it with /bin/true first and leave it out if it fails.
PRELOAD=
if [ -f "$M/bin/atlfix32.so" ] && LD_PRELOAD="$M/bin/atlfix32.so" /bin/true 2>/dev/null; then
	PRELOAD="$M/bin/atlfix32.so"
else
	o "atlfix32.so does not load under this TV's loader; starting without the preload (LG PulseAudio fix + crash backtrace off)"
fi
# sound goes to the TV's PulseAudio; without its socket ALSA's default falls back to a hardware device that takes the
# audio without playing it (no sound, an underrun at every write). Where the socket is differs between webOS versions.
PS=
for ps_s in /var/run/pulse/native /run/pulse/native /tmp/pulse/native /var/run/pulse-system/native /tmp/pulseaudio/native \
	/var/run/user/*/pulse/native /run/user/*/pulse/native; do
	[ -S "$ps_s" ] && { PS=$ps_s; break; }
done
if [ -n "$PS" ]; then
	o "sound: PulseAudio at $PS"
else
	o "sound: no PulseAudio socket found ($(ls -d /var/run/pulse* /run/pulse* /tmp/pulse* /var/run/user/*/pulse* 2>/dev/null | tr '\n' ' ')); ALSA plays on the hardware device"
	PS=/var/run/pulse/native
fi
# the GPU through the Wayland window (Mali TVs, see AppRun): off for this app after it ended within a minute on it
GPUENV=ATL_GPU_WL=1
[ -f "$R/gpu-off" ] && GPUENV=ATL_GPU_WL=0
GT0=$(up)
env $XENV XDG_RUNTIME_DIR=/tmp/xdg WAYLAND_DISPLAY="$S" HOME="$R/home" ANDROID_APP_DATA_DIR="$R/data" $GPUENV \
	GSK_RENDERER=cairo PULSE_SERVER=unix:$PS \
	SHARUN_ALLOW_LD_PRELOAD=1 LD_PRELOAD="$PRELOAD" \
	ATL_IS_TELEVISION=1 ATL_DENSITY=320 WEBOSATL_RUNTIME="$M/rt" ${SKIPLIB:+ATL_SKIP_NATIVES_EXTRACTION=1} \
	GIO_EXTRA_MODULES= $HWENV $SKIAENV $CBEENV $SPENV $LIBENV $EXTRA \
	sh "$M/rt/AppRun" "$D/app.apk" >> "$R/app.log" 2>&1 &
ATL=$!
o "ATL pid $ATL (kernel $(uname -r))"
if [ "$TIMING" = 1 ]; then
	SPAWN_MS=$(awk -v a="$START_UP" -v b="$(up)" 'BEGIN {printf "%.1f", (b-a)*1000}')
	o "startup benchmark: ATL process spawned ms=$SPAWN_MS"
fi
# extra logging: where the app stands 20 s after its start (AppRun execs the loader, so $ATL is the app). An app that
# never writes to app.log and never shows a window (webOS 3.9, issue 19) is then caught in the act: its state, the
# kernel call each thread waits in (first number of syscall), sandbox flags, and what app.log holds by then.
if [ "$XL" = true ]; then
	( sleep 20
	  kill -0 $ATL 2>/dev/null || exit 0
	  {
		echo "$(up) app at 20 s: app.log $(wc -c < "$R/app.log" 2>/dev/null) bytes"
		grep -E '^(Name|State|Threads|VmRSS|Seccomp|NoNewPrivs|CapEff):' /proc/$ATL/status 2>&1 | tr '\n\t' '  '; echo
		for t in /proc/$ATL/task/*; do
			echo "  thread ${t##*/} $(cat $t/comm 2>/dev/null) wchan=$(cat $t/wchan 2>/dev/null) syscall=$(cut -d' ' -f1 $t/syscall 2>/dev/null)"
		done | head -40
		echo "  exe $(readlink /proc/$ATL/exe 2>/dev/null); maps: $(grep -c . /proc/$ATL/maps 2>/dev/null) lines, $(grep -o '[^/ ]*\.so[.0-9]*$' /proc/$ATL/maps 2>/dev/null | sort -u | wc -l) libraries"
	  } >> "$L" 2>&1 ) < /dev/null > /dev/null 2>&1 &
fi
# logs stay bounded while the app runs: above LIM (512 KB, 2 MB with extra logging) the last LIM go to <log>.1 and
# the log is emptied in place (the writers append, so they go on at its start)
trim() { for f in "$R/app.log" "$R/shim.log" "$R/vdec.log"; do
	[ -f "$f" ] && [ "$(wc -c < "$f")" -gt "${LIM:-524288}" ] && tail -c "${LIM:-524288}" "$f" > "$f.1" && : > "$f"
done; }
( while sleep 60; do trim; cbetrim; done ) < /dev/null > /dev/null 2>&1 &
TRIM=$!
# the helper must not outlive the app: one stuck in NDL holds the TV's only video decoder
vstop() { [ -n "$VDEC" ] || return; kill $VDEC 2>/dev/null; i=0; while kill -0 $VDEC 2>/dev/null && [ $i -lt 30 ]; do sleep 0.2; i=$((i+1)); done; kill -9 $VDEC 2>/dev/null; rm -f "$V" "$V.winid" "$V.winid.region"; }
stop() { o "$1"; rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"closed (stopped by webOS: $1)\"}"; kill $TRIM 2>/dev/null; kill $ATL 2>/dev/null; sleep 1; kill -9 $ATL 2>/dev/null; kill $SHIM 2>/dev/null; vstop; fixperm; exit 0; }
trap 'stop TERM' TERM
trap 'stop INT' INT
trap 'stop HUP' HUP
wait $SHIM
o "shim exited rc=$?"
if kill -0 $ATL 2>/dev/null; then
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"the window helper (xdgshim) ended first\"}"
	BADEND=1
	kill $ATL 2>/dev/null
	wait $ATL 2>/dev/null
	o "ATL exited rc=$?"
else
	wait $ATL 2>/dev/null
	RC=$?
	[ $RC -ne 0 ] && BADEND=1
	o "ATL exited rc=$RC"
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"rc\": $RC}"
fi
kill $TRIM 2>/dev/null
vstop
# ATL closed the app itself because the TV was about to run out of memory (ATLMemoryGuard): webOS would have restarted
# the whole TV. Say so, the app just disappeared otherwise
if tail -n 200 "$R/app.log" 2>/dev/null | grep -a -q "ATLMemory: closing the app"; then
	o "closed by ATL: the TV was out of memory"
	toast "ATL WebOS: $(title) was closed because the TV ran out of memory. Closing other apps leaves it more room."
fi
# the web engine's automatic window test (webOS 11.2 hides the app when the page's window joins it; native/atlcbe
# autotry): the helper wrote "shown <n> <uptime> <name>" to run/cbe/autotry.txt. Hidden by webOS within 8 s of that
# -> "result <n> hidden" and the app starts again with the next setting (up to 8 times per open); on screen for
# 15 s -> "result <n> ok", which the helper keeps from then on
AT=$R/cbe/autotry.txt
if [ -f "$AT" ]; then
	LS=$(grep '^shown ' "$AT" | tail -n 1)
	TI=$(echo "$LS" | cut -d' ' -f2); TT=$(echo "$LS" | cut -d' ' -f3); TN=$(echo "$LS" | cut -d' ' -f4-)
	if [ -n "$TI" ] && ! grep -q "^result $TI " "$AT"; then
		MIN=$(awk -v t="$TT" '/ window minimized/ { if ($2 + 0 >= t - 1 && $2 + 0 <= t + 8) { print $2; exit } }' "$R/shim.log" 2>/dev/null)
		if [ -n "$MIN" ]; then
			echo "result $TI hidden" >> "$AT"
			o "web engine window test: setting $TI ($TN) hidden by webOS after $(awk -v a="$TT" -v b="$MIN" 'BEGIN { printf "%.1f", b - a }') s"
			if [ "${ATL_AUTOTRY_N:-0}" -lt 8 ]; then
				ATL_AUTOTRY_N=$((${ATL_AUTOTRY_N:-0} + 1)); export ATL_AUTOTRY_N
				o "web engine window test: starting again with the next setting"
				fixperm
				exec sh "$0" "$@"
			fi
		elif awk -v a="$TT" -v b="$(up)" 'BEGIN { exit !(b - a >= 15) }'; then
			echo "result $TI ok" >> "$AT"
			o "web engine window test: setting $TI ($TN) stayed on screen: kept for this app"
		fi
	fi
fi
# a crash or failure within a minute on the GPU: the next start draws on the CPU (run/gpu-off; Reinstall or adding
# the app again clears it). The Wayland-window GPU path (Mali), or any GPU start where GTK lost the display at its
# first GL flush (LG C1, webOS 6.5.3: "Error flushing display: Invalid argument"). Not when the app's own code failed:
# a missing ATL native (UnsatisfiedLinkError) or a JNI abort ends the app on the CPU too (issue #17)
if [ -n "${BADEND:-}" ] && [ ! -f "$R/gpu-off" ] && grep -a -q -E "GPU through the Wayland window|Error flushing display" "$R/app.log" 2>/dev/null &&
   ! grep -a -q -E "ATL: root cause .*UnsatisfiedLinkError|JNI DETECTED ERROR|Failed anonymous mmap|heap.cc:[0-9]+\] Check failed" "$R/app.log" 2>/dev/null &&
   awk -v a="$GT0" -v b="$(up)" 'BEGIN { exit !(b - a < 60) }'; then
	: > "$R/gpu-off"
	o "ended within a minute on the GPU: GPU off for this app, starting it again on the CPU"
	toast "ATL WebOS: $(title) could not draw with the TV's GPU. Starting it again without the GPU."
	fixperm
	exec sh "$0" "$@"
fi
fixperm
"""


def _ti(name, mode, size=0, kind=tarfile.REGTYPE, uid=0, gid=0):
    ti = tarfile.TarInfo(name)
    ti.type, ti.mode, ti.size = kind, mode, size
    ti.uid, ti.gid = uid, gid
    # no name exists for an app uid (app users are not in /etc/passwd): an empty name makes a name-based
    # extractor fall back to the numeric uid instead of resolving "root" to 0
    ti.uname = ti.gname = "" if uid else "root"
    ti.mtime = int(time.time())
    return ti


def build_ipk(appid, title, apk_path, icon_png, pkg, leanback, out_path, splash_png=None, gl=None, embed_apk=True):
    base = "./usr/palm/applications/" + appid
    appinfo = {"id": appid, "version": "1.0.%d" % (int(time.time()) % 60000), "vendor": "ATL WebOS (no root)",
               "type": "native", "main": "bin/run", "title": title, "icon": "icon.png", "largeIcon": "icon.png",
               "iconColor": "#1b1d22", "noSplashOnLaunch": True, "disableBackHistoryAPI": True}
    if splash_png:
        appinfo["noSplashOnLaunch"] = False
        appinfo["splashBackground"] = "splash.png"
    conf = "PKG=%s\nAPK=app.apk\n%s" % (pkg, "LEANBACK=1\nDPAD=keys\n" if leanback else "")
    if gl:  # draws only with OpenGL (Flutter, Unity ...): LG's GPU driver (the runtime has no software GL)
        conf += "ENV_ATL_GL=lg\n"
    # extractNativeLibs="false": Android names the libraries "<apk>!/lib/<abi>/<name>" (run.sh, bionic's dladdr)
    libs_in_apk = apkinfo.native_libs_in_apk(apk_path)
    if libs_in_apk:
        conf += "LIBS_IN_APK=%s\n" % libs_in_apk
    files = [("appinfo.json", json.dumps(appinfo, indent=1).encode(), 0o644),
             ("apk.conf", conf.encode(), 0o644),
             ("icon.png", icon_png, 0o644),
             ("bin/run.sh", RUN_SH.replace("@MANAGER@", MANAGER_ID).encode(), 0o755)]
    # rule 5: every app gets LG's signed jail files (next to appinfo.json, mode 0644), whether or not
    # it is on USB now, so a later move needs no reinstall. Without a verified pair the app is still
    # built — it just cannot use USB storage until the files are available.
    _jail = jail_files()
    if _jail[0]:
        files.append(("jail_app.conf", open(_jail[0], "rb").read(), 0o644))
        files.append(("jail_app.conf.sig", open(_jail[1], "rb").read(), 0o644))
    else:
        log("build_ipk: no verified jail files (%s) — built without them, USB move stays off" % _jail[1])
    vdec = os.path.join(D, "bin", "atlvdec")
    if os.path.isfile(vdec):  # bin/run = the hardware video helper (a copy: the luna role names the real exe)
        files.append(("bin/run", open(vdec, "rb").read(), 0o755))
        cbe = os.path.join(D, "bin", "libatlcbe.so")
        if os.path.isfile(cbe):  # the web engine helper bin/run loads for --atlcbe (WebViews on the TV's engine)
            files.append(("bin/libatlcbe.so", open(cbe, "rb").read(), 0o644))
    else:  # an older manager without atlvdec: the script is bin/run, software video
        files.append(("bin/run", RUN_SH.replace("@MANAGER@", MANAGER_ID).encode(), 0o755))
    if splash_png:
        files.append(("splash.png", splash_png, 0o644))
    data = io.BytesIO()
    size = 0
    # the app folder is 0777 and owned by the manager's uid, so the manager can rename app.apk in it
    # later whatever ownership the installer applies (some create it root-owned 0755)
    mgr_uid, mgr_gid = os.getuid(), os.getgid()
    # plain USTAR, no PAX headers: webOS 3's installer drops the files of paths over 100 characters that PAX
    # names (issue 19: the bin/py3 modules); USTAR stores them as prefix + name, up to 255
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.USTAR_FORMAT, compresslevel=1) as tf:
        for dname in ("./usr", "./usr/palm", "./usr/palm/applications"):
            tf.addfile(_ti(dname, 0o755, kind=tarfile.DIRTYPE))
        # bin/ 0777 as run/: the installer makes the app's files root's, and the manager replaces bin/run (the video
        # helper) there when it updates (upgrade_app_helpers); with 0755 apps it installed never got a new helper
        tf.addfile(_ti(base + "/bin", 0o777, kind=tarfile.DIRTYPE))
        tf.addfile(_ti(base, 0o777, kind=tarfile.DIRTYPE, uid=mgr_uid, gid=mgr_gid))
        tf.addfile(_ti(base + "/run", 0o777, kind=tarfile.DIRTYPE))
        for name, b, mode in files:
            tf.addfile(_ti(base + "/" + name, mode, len(b)), io.BytesIO(b))
            size += len(b)
        if embed_apk:
            st = os.stat(apk_path)
            with open(apk_path, "rb") as f:
                tf.addfile(_ti(base + "/app.apk", 0o644, st.st_size), f)
            size += st.st_size
    control = ("Package: %s\nVersion: %s\nSection: misc\nPriority: optional\nArchitecture: arm\nInstalled-Size: %d\n"
               "Maintainer: ATL WebOS\nDescription: %s (ATL WebOS, no root)\nwebOS-Package-Format-Version: 2\n"
               "webOS-Packager-Version: x.y.x\n" % (appid, appinfo["version"], size // 1024, title)).encode()
    ctl = io.BytesIO()
    with tarfile.open(fileobj=ctl, mode="w:gz", format=tarfile.USTAR_FORMAT) as tf:
        tf.addfile(_ti("./control", 0o644, len(control)), io.BytesIO(control))

    def member(name, b):
        h = ("%-16s%-12d%-6d%-6d%-8s%-10d`\n" % (name, int(time.time()), 0, 0, "100644", len(b))).encode()
        return h + b + (b"\n" if len(b) % 2 else b"")

    with open(out_path, "wb") as f:
        f.write(b"!<arch>\n" + member("debian-binary", b"2.0\n") + member("control.tar.gz", ctl.getvalue()))
        f.write(member("data.tar.gz", data.getvalue()))
    return appinfo["version"]


# The TV's GL driver as rt/AppRun checks it before each app (bin/atlglprobe): its key=value result, run once per
# manager start. "result=ok" means a GLES context worked; AppRun starts apps without the driver when it is missing,
# does not load or crashes.
_gpu_lock = threading.Lock()
_gpu = None


def gpu_check(fresh=False):
    """fresh: run the driver check again now (the TV screen's "Check again"), not AppRun's result cached since boot"""
    global _gpu
    with _gpu_lock:
        if fresh:
            try:  # AppRun's cache of the probe, per user: the manager's own, apps keep theirs
                os.unlink("/tmp/atlnr-lg-gl-%d/probe.txt" % os.getuid())
            except OSError:
                pass
            _gpu = None
        if _gpu is None:
            res = {}
            try:
                # ATL_GL_PROBE_PIXEL: the probe also draws red and reads it back (pixel=, the status light's test)
                env = dict(os.environ, ATL_GL_PROBE_ONLY="1", ATL_GL_PROBE_PIXEL="1")
                for k in ("ATL_GL", "ATL_GL_PROBE", "WAYLAND_DISPLAY"):
                    env.pop(k, None)
                # as apps get it: a driver without a surfaceless display (Mali) opens its default display, LG's
                # compositor at $XDG_RUNTIME_DIR/wayland-0; without the variable it found none ("no-display")
                env["XDG_RUNTIME_DIR"] = "/tmp/xdg"
                env["ATL_GPU_WL"] = "1"  # the decision an app (a current launcher) gets
                out = subprocess.run(["sh", os.path.join(D, "rt", "AppRun")], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, timeout=30).stdout.decode("utf-8", "replace")
                for line in out.splitlines():
                    k, sep, v = line.partition("=")
                    if sep and k.strip() and not k.startswith("stderr"):
                        res[k.strip()] = v.strip()
                res["_raw"] = out
            except Exception as e:
                res = {"result": "error", "error": repr(e)}
            _gpu = res
            log("gpu check", json.dumps({k: v for k, v in res.items() if not k.startswith("_")})[:600])
        return _gpu


# ---- the TV screen's status lights: what works on this TV, from real tests only ----
# Each light is green only when a test or an app's own run on this TV showed it working: the GPU light after the
# probe drew a red pixel and read it back, the others from what apps logged while they ran (Skia's GPU start, a
# video frame the TV's decoder showed, sound the app played, the pipeline the sound went into). Never from what the
# TV claims to support. Grey: nothing has tried it yet. The lines go to run/tvstatus.txt for nrui:
#   <ok|warn|bad|none>\t<label>\t<detail>   (six lights)   and   line\t<summary>
TVSTATUS = os.path.join(RUN, "tvstatus.txt")
RECHECK = os.path.join(RUN, "recheck")  # nrui's "Check again" makes it; removed when the check is done
_scan_cache = {}


def _log_text(path):
    """a log's text (cached by size and time); "" when missing"""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (st.st_size, st.st_mtime)
    c = _scan_cache.get(path)
    if c and c[0] == key:
        return c[1]
    try:
        with open(path, "rb") as f:
            t = f.read().decode("utf-8", "replace")
    except OSError:
        t = ""
    _scan_cache[path] = (key, t)
    return t


def _app_runs(appid):
    """the app's runs, newest first: (time, app.log text, vdec.log text); a run's trimmed earlier part included"""
    r = os.path.join(APPS, appid, "run")
    out = []
    for suf in ("", ".run1", ".run2"):
        a = _log_text(os.path.join(r, "app.log" + suf))
        if not suf:
            a = _log_text(os.path.join(r, "app.log.1")) + a
        v = _log_text(os.path.join(r, "vdec.log" + suf)) if suf else _log_text(os.path.join(r, "vdec.log.1")) + _log_text(os.path.join(r, "vdec.log"))
        try:
            t = max(os.path.getmtime(os.path.join(r, n + suf)) for n in ("app.log", "nr.log") if os.path.exists(os.path.join(r, n + suf)))
        except ValueError:
            continue
        if a or v:
            out.append((t, a, v))
    return out


def _video_outcome(v):
    """the last video session in a vdec.log: (state, codec, details) or None when the app played no video"""
    sess = re.split(r"\] atlvdec: OPEN codec=", v)
    if len(sess) < 2:
        return None
    last = sess[-1]
    codec = last.split(" ", 1)[0]
    if "first frame presented" in last:
        return "ok", codec, "shown by the TV's decoder (Starfish)"
    m = re.search(r"NDL_DirectMediaUnload\(\) = \d+ \(fed (\d+), failed (\d+)\)", last)
    if m and int(m.group(1)) > 0 and int(m.group(2)) * 10 < int(m.group(1)):
        return "ok", codec, "shown by the TV's decoder (NDL)"
    for pat in (r"NDL refused: ([^\n]*)", r"NDL unavailable: ([^\n]*)", r"Starfish failed: ([^\n]*)",
                r"(\S+ needs the Starfish pipeline); refused"):
        m = re.search(pat, last)
        if m:
            return "bad", codec, m.group(1)[:80]
    return None  # opened, but nothing shown yet (closed at once): says nothing


def tv_status():
    """the six lights: [(state, label, detail)] and the summary line"""
    apps = []
    ids = sorted(d for d in os.listdir(APPS) if d.startswith(PREFIX) and os.path.isdir(os.path.join(APPS, d, "run")))
    for appid in ids:
        try:
            title = json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("title", appid)
        except (OSError, ValueError):
            title = appid
        for t, a, v in _app_runs(appid):
            apps.append((t, title, appid, a, v))
    apps.sort(key=lambda x: -x[0])  # newest run first
    when = lambda t: time.strftime("%d %b %H:%M", time.localtime(t))

    # 1. the screen on the GPU: the probe drew a red pixel and read it back; apps the manager moved off the GPU
    g = gpu_check()
    dec = g.get("decision", "")
    px = g.get("pixel") or (g.get("wl_pixel") if g.get("wl_result") == "ok" else None)
    off = [x[1] for x in {(y[2], y[1]) for y in apps} if os.path.exists(os.path.join(APPS, x[0], "run", "gpu-off"))]
    if "ATL_GL=sw" in dec or g.get("result") not in ("ok", "skipped", None) and g.get("wl_result") != "ok":
        gpu = ("bad", "Screen on GPU", "the GPU driver failed its check (%s): apps draw on the CPU" % (g.get("wl_result") or g.get("result")))
    elif not px:
        gpu = ("none", "Screen on GPU", "not tested yet")
    elif px.lower() != "ff0000ff":
        gpu = ("bad", "Screen on GPU", "the GPU drew a wrong colour (%s)" % px)
    elif "GSK=cairo" in dec:
        gpu = ("warn", "Screen on GPU", "the GPU draws, but its OpenGL ES is too old for GTK: screens drawn on the CPU")
    elif off:
        gpu = ("warn", "Screen on GPU", "works; off for %s (it failed on the GPU)" % ", ".join(off[:2]))
    else:
        gpu = ("ok", "Screen on GPU", "a test frame was drawn and read back")

    # 2.-6. from the apps' own runs, newest first
    skia = video = sound = av = dolby = None
    for t, title, appid, a, v in apps:
        if not skia:
            i, j = a.rfind("atlskia: GPU drawing on"), a.rfind("atlskia: GPU drawing off (")
            if j > i:
                why = a[j + 26:a.find(")", j + 26)]
                skia = ("warn", "Skia on GPU", "%s drew on the CPU: %s (%s)" % (title, why[:60], when(t)))
            elif i >= 0:
                skia = ("ok", "Skia on GPU", "%s drew with Skia on the GPU (%s)" % (title, when(t)))
        vo = _video_outcome(v) if v else None
        if not video and vo:
            video = (vo[0], "HW video", "%s: %s %s (%s)" % (title, vo[1].upper(), vo[2], when(t)))
        if not av and vo and vo[0] == "ok":
            last = v[v.rfind("] atlvdec: OPEN codec="):]
            if "Mode B: loaded with the app's audio" in last:
                av = ("ok", "A/V: new pipeline", "%s: sound and picture in the TV's pipeline, one clock (%s)" % (title, when(t)))
            elif "Mode B:" in last:
                av = ("warn", "A/V: old pipeline", "%s asked for the new pipeline but used the old one (%s)" % (title, when(t)))
            else:
                av = ("warn", "A/V: old pipeline", "%s: sound through PulseAudio next to the video (%s)" % (title, when(t)))
        if not dolby:
            m = re.search(r"Mode B: loaded with the app's audio \((E-AC-3|AC-3)", v)
            if m:
                dolby = ("ok", "Dolby passthrough", "%s: %s went to the TV as it is (%s)" % (title, m.group(1), when(t)))
            elif re.search(r"Mode B: the Load with audio failed \(AC-3", v):
                dolby = ("bad", "Dolby passthrough", "%s: the TV refused AC-3 / E-AC-3 (%s)" % (title, when(t)))
        if not sound:
            m = re.search(r"AudioTrack: [\d.]+ s playing: wrote (\d+) ms", a)
            if (m and int(m.group(1)) > 0) or "Mode B: loaded with the app's audio" in v:
                sound = ("ok", "App sound", "%s played sound (%s)" % (title, when(t)))
    lights = [gpu,
              skia or ("none", "Skia on GPU", "not tested yet: open an app with Drawing set to Skia GPU"),
              video or ("none", "HW video", "not tested yet: play a video in an app"),
              sound or ("none", "App sound", "not tested yet: play sound in an app"),
              av or ("none", "A/V pipeline", "not tested yet: play a video in an app"),
              dolby or ("none", "Dolby passthrough", "not tried yet: needs a Dolby (AC-3) video with the new A/V pipeline")]
    n = sum(1 for x in lights if x[0] == "ok")
    tested = sum(1 for x in lights if x[0] != "none")
    gname = (g.get("wl_gl_renderer") or g.get("gl_renderer") or "").split(",")[0].strip()
    try:
        o = json.load(open("/var/run/nyx/os_info.json"))
        wv = "webOS " + o.get("webos_release", "?")
    except (OSError, ValueError):
        wv = ""
    line = " \u00b7 ".join(x for x in ("%d of %d work" % (n, tested) if tested else "nothing tested yet",
                                       "checked " + time.strftime("%H:%M"), gname, wv) if x)
    return lights, line


def tv_status_loop():
    """run/tvstatus.txt, every 10 s from the logs (cached), the GPU test once per start and on Check again"""
    first = True
    while True:
        try:
            again = os.path.exists(RECHECK)
            if first or again:
                gpu_check(fresh=True)
            lights, line = tv_status()
            body = "".join("%s\t%s\t%s\n" % x for x in lights) + "line\t%s\n" % line
            tmp = TVSTATUS + ".tmp"
            with open(tmp, "w") as f:
                f.write(body)
            os.replace(tmp, TVSTATUS)
            if first or again:
                log("tv status", json.dumps([x[:2] for x in lights]), line)
            if again:
                os.unlink(RECHECK)
        except Exception as e:
            log("tv status failed:", repr(e))
            try:
                os.unlink(RECHECK)
            except OSError:
                pass
        first = False
        for _ in range(10):
            time.sleep(1)
            if os.path.exists(RECHECK):
                break


def soc_name():
    """the TV's chip as the kernel names it (/proc/cpuinfo Hardware, or the device tree model), or "" """
    try:
        for line in open("/proc/cpuinfo"):
            if line.lower().startswith("hardware") and ":" in line:
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    for p in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            return open(p, "rb").read().decode("utf-8", "replace").strip("\x00 \n")
        except OSError:
            pass
    return ""


def gpu_fields():
    """report lines about the TV's chip and GPU driver (what the GL check found), for GPU-specific problems"""
    g = gpu_check()
    gpu = ", ".join(x for x in (g.get("gl_renderer"), g.get("gl_version")) if x) or "not identified"
    egl = "EGL %s %s, %s display, surfaceless/image/dmabuf %s/%s/%s" % (
        g.get("egl_vendor", "?"), g.get("egl_version", "?"), g.get("platform", "?"), g.get("ext_surfaceless", "?"),
        g.get("ext_image", "?"), g.get("ext_dmabuf", "?"))
    out = [("Chip", soc_name() or "?"), ("GPU", "%s (check: %s)" % (gpu, g.get("result", "?"))), ("GPU EGL", egl)]
    if "wl_result" in g:  # the window check (drivers without a surfaceless display, e.g. Mali)
        out.append(("GPU window", "%s: %s, %s, EGL %s %s via %s display" % (
            g.get("wl_result"), g.get("wl_gl_renderer", "?"), g.get("wl_gl_version", "?"), g.get("wl_egl_vendor", "?"),
            g.get("wl_egl_version", "?"), g.get("wl_display", "?"))))
    out.append(("GPU decision", g.get("decision", "?")))
    return out


def gpu_problem():
    """why the TV's GL driver cannot run GL-only apps (a short text), or None when it passed the check"""
    g = gpu_check()
    r = g.get("result", "")
    if r in ("ok", "skipped"):
        return None
    return {"no-driver": "no GL driver found in /usr/lib",
            "no-display": "the driver has no display", "no-config": "the driver has no usable config",
            "no-context": "the driver could not create a GLES context",
            "no-current": "the driver could not use a GLES context",
            "timeout": "the driver hung"}.get(r, "the driver failed to load (exit %s)" % g.get("rc", "?"))


# apps whose 32-bit libraries draw only with OpenGL: their apk.conf gets ENV_ATL_GL=lg (LG's GPU driver)
GL_LIBS = {"libflutter.so": "Flutter", "libunity.so": "Unity", "libgodot_android.so": "Godot", "libgdx.so": "libGDX"}


def needs_gl(apk_path):
    """the engine name if the APK's 32-bit libraries draw only with OpenGL (none of them run without a GL driver)"""
    try:
        import zipfile
        with zipfile.ZipFile(apk_path) as z:
            for n in z.namelist():
                if n.startswith("lib/armeabi") and os.path.basename(n) in GL_LIBS:
                    return GL_LIBS[os.path.basename(n)]
    except (OSError, ValueError, zipfile.BadZipFile):
        pass
    return None


def _stage_external_apk(apk_path, appid, drive):
    """Copy the APK to USB without touching the active copy until the small wrapper IPK installs."""
    appdir = _external_app_dir(appid, drive)
    if not appdir:
        raise OSError("the USB runtime drive is not available")
    os.makedirs(appdir, exist_ok=True)
    _chmod_best_effort(appdir, 0o777)
    final = os.path.join(appdir, "app.apk")
    staged = final + ".incoming-%d" % os.getpid()
    try:
        with open(apk_path, "rb") as src, open(staged, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        _chmod_best_effort(staged, 0o644)
        if os.path.getsize(staged) != os.path.getsize(apk_path) or _file_sha256(staged) != _file_sha256(apk_path):
            raise OSError("USB APK copy did not verify")
        return staged, final
    except Exception:
        try: os.remove(staged)
        except OSError: pass
        raise


def _activate_external_apk(appid, staged, final):
    """Atomically replace app.apk in the USB folder and link the wrapper app to it."""
    appdir = os.path.join(APPS, appid)
    if not os.path.isdir(appdir) or not os.access(appdir, os.W_OK):
        return False, "the wrapper installed but its app folder is not writable; APK remains staged on USB"
    apk_link = os.path.join(appdir, "app.apk")
    link_backup = apk_link + ".usb-link-bak-%d" % os.getpid()
    file_backup = final + ".previous-%d" % os.getpid()
    try:
        if os.path.lexists(final):
            os.rename(final, file_backup)
        os.replace(staged, final)
        link_tmp = apk_link + ".new-%d" % os.getpid()
        if os.path.lexists(link_tmp):
            _remove_tree(link_tmp)
        os.symlink(final, link_tmp)
        if os.path.lexists(apk_link):
            os.rename(apk_link, link_backup)
        os.replace(link_tmp, apk_link)
        if not os.path.isfile(apk_link) or os.path.realpath(apk_link) != os.path.realpath(final):
            raise OSError("USB APK link did not resolve")
        if os.path.lexists(file_backup):
            _remove_tree(file_backup)
        if os.path.lexists(link_backup):
            _remove_tree(link_backup)
        return True, "APK stored on USB"
    except Exception as e:
        try:
            if os.path.lexists(apk_link) and os.path.islink(apk_link): os.unlink(apk_link)
            if os.path.lexists(link_backup): os.rename(link_backup, apk_link)
            if os.path.lexists(final): _remove_tree(final)
            if os.path.lexists(file_backup): os.rename(file_backup, final)
        except OSError:
            pass
        return False, "could not link the APK from USB (%s)" % e


def install_apk(apk_path, src):
    """APK file -> webOS app; USB-first stores the APK outside internal flash before installing the small wrapper."""
    if not runtime_available():
        _on, target = runtime_on_usb()
        return False, ("the shared runtime is on the USB drive %s, which is not connected — reconnect it to install apps"
                       % (target or "?")) if _on else "the shared runtime is missing (install the runtime from the Storage card first)"
    status("reading %s" % src)
    try:
        info = apkinfo.info(apk_path)
    except Exception as e:
        return False, "not an APK (%s)" % e
    pkg = info.get("package")
    if not pkg:
        return False, "not an APK (no package name)"
    title = (info.get("label") or pkg).strip()[:40]
    icon = info.get("icon_png")
    if not icon:
        icon = open(os.path.join(D, "bin", "default-icon.png"), "rb").read()
    splash = None
    try:
        import atlicon
        ic, splash = atlicon.wrapper_art(icon, True, True, log, title=title)
        if ic:
            icon = ic
    except Exception as e:
        log("badge/splash failed", repr(e))
    appid = app_id_for(pkg)
    drive = runtime_usb_drive(fresh=True)
    external_apk = bool(drive and drive.get("usable"))
    full = room_for(apk_path, apk_external=external_apk)
    if full:
        status("%s: %s" % (title, full))
        return False, full
    staged_apk = final_apk = None
    if external_apk:
        try:
            staged_apk, final_apk = _stage_external_apk(apk_path, appid, drive)
        except Exception as e:
            return False, "could not stage APK on USB (%s)" % e
    ipk = os.path.join(WORK, appid + ".ipk")
    try:  # the IPK is kept small in USB-first mode; only app metadata and launch helpers are installed internally
        status("building %s (%s)" % (title, appid))
        gl = needs_gl(apk_path)
        ver = build_ipk(appid, title, apk_path, icon, pkg, info.get("leanback"), ipk, splash, gl,
                        embed_apk=not external_apk)
        os.chmod(ipk, 0o644)
        os.chmod(WORK, 0o755)
        status("installing %s" % title)
        fin = lambda t: re.search(r'"state"\s*:\s*"(installed|install failed|failed|.*fail.*)"', t) or '"errorText"' in t
        out = lunapub_until("luna://com.webos.appInstallService/dev/install",
                            {"id": appid, "ipkUrl": ipk, "subscribe": True}, fin, timeout=600,
                            poll=lambda: app_version(appid) == ver)
    finally:
        try: os.remove(ipk)
        except OSError: pass
    log("dev/install", appid, out.replace("\n", " ")[-600:])
    ok = app_version(appid) == ver or re.search(r'"state"\s*:\s*"installed"', out) is not None
    if ok:
        if external_apk:
            linked, link_msg = _activate_external_apk(appid, staged_apk, final_apk)
            staged_apk = None if linked else staged_apk
            if not linked:
                if staged_apk:
                    try: os.remove(staged_apk)
                    except OSError: pass
                status("%s installed but USB APK activation failed: %s" % (title, link_msg))
                return False, link_msg
        status("preparing %s (native libraries, compiled code)" % title)
        prep_msg = prepare_app(appid)
        if external_apk:
            moved, move_msg = move_app_to_usb(appid)
            if not moved:
                log("USB APK is active; ART cache remains internal:", move_msg)
        cleanup_helper_sync()
        status("installed %s: open it from the home screen" % title)
        if gl:
            bad = gpu_problem()
            if bad:
                log("install", appid, "is a", gl, "app; GPU check:", bad)
                return True, ("installed %s (%s), but it is a %s app: it draws only with OpenGL, and this TV's GPU "
                              "driver did not pass the check (%s), so it will probably not start" % (title, appid, gl, bad))
            return True, "installed %s (%s; a %s app: it draws on the TV's GPU)%s" % (title, appid, gl,
                    " (APK and runtime stored on USB)" if external_apk else "")
        return True, "installed %s (%s)%s" % (title, appid,
                " (APK and runtime stored on USB)" if external_apk else "")
    m = re.search(r'"errorText"\s*:\s*"([^"]*)"', out)
    status("install of %s failed: %s" % (title, m.group(1) if m else "see log"))
    if staged_apk:
        try: os.remove(staged_apk)
        except OSError: pass
    return False, "install failed: %s" % (m.group(1) if m else out[-300:])


# ------------------------------------------------------------------ uninstall cleanup
# Uninstalling the manager removes its Android apps too. webOS runs nothing of a developer app at its uninstall, so:
# the manager's own service (io.github.sarahahzub.webosatl.service) keeps a marker in a private DB8 kind, which
# webOS deletes with the manager (not on updates), and a separate helper app (bin/clean.ipk) has a persistent
# Activity Manager watch on it. The kind's deletion starts the helper, which removes the apps listed here and then
# itself (manager/clean/service.js). The helper is (re)installed when missing or older, and gets the current app
# list after every install and removal.
CLEAN_ID = "io.github.sarahahzub.webosatl.clean"
_clean_lock = threading.Lock()


def cleanup_helper_sync():
    threading.Thread(target=_cleanup_helper_sync, daemon=True).start()


def _cleanup_helper_sync():
    with _clean_lock:
        try:
            ipk = os.path.join(D, "bin", "clean.ipk")
            try:
                want = open(os.path.join(D, "bin", "clean.version")).read().strip()
            except OSError:
                want = None
            # the marker first: without it the helper must not be armed (it would read a missing marker as an
            # uninstalled manager)
            r1 = lunapub("luna://%s.service/arm" % MANAGER_ID, {}, wait_ms=30000, timeout=40)
            if not re.search(r'"returnValue"\s*:\s*true', r1):
                log("cleanup helper: the manager's marker service did not answer (%s): uninstall cleanup is off" % r1.strip()[-200:])
                return
            if want and os.path.isfile(ipk) and app_version(CLEAN_ID) != want:
                fin = lambda t: re.search(r'"state"\s*:\s*"(installed|install failed|failed|.*fail.*)"', t) or '"errorText"' in t
                out = lunapub_until("luna://com.webos.appInstallService/dev/install",
                                    {"id": CLEAN_ID, "ipkUrl": ipk, "subscribe": True}, fin, timeout=180,
                                    poll=lambda: app_version(CLEAN_ID) == want)
                log("cleanup helper install:", app_version(CLEAN_ID), out.replace("\n", " ")[-300:])
            if app_version(CLEAN_ID) is None:
                log("cleanup helper: not installed, uninstall cleanup is off")
                return
            apps = sorted(a["id"] for a in installed())
            # USB data to clean up too: a drive was set up for ATL (its apps' files are on it, or may be)
            usb = bool(_usb_conf_id())
            # the helper keeps the list it last saved: a failed save is tried again (here, then at the next start)
            for attempt in range(5):
                r2 = lunapub("luna://%s.service/arm" % CLEAN_ID, {"apps": apps, "usb": usb}, wait_ms=30000, timeout=40)
                if re.search(r'"returnValue"\s*:\s*true', r2):
                    break
                log("cleanup helper: saving the app list failed (try %d): %s" % (attempt + 1, r2.strip()[-200:]))
                time.sleep(30)
                apps = sorted(a["id"] for a in installed())
                usb = bool(_usb_conf_id())
            log("cleanup helper armed, %d apps: marker %s | helper %s" % (len(apps), r1.strip()[-200:], r2.strip()[-300:]))
        except Exception as e:
            log("cleanup helper:", repr(e))


def remove_app(appid, allow_legacy=False):
    if "/" in appid or not (appid.startswith(PREFIX) or (allow_legacy and (appid in LEGACY_MANAGER_IDS or appid.startswith(LEGACY_PREFIXES)))):
        return False, "not a ATL WebOS app"
    _on_usb, _usb_ok, _usb_drive = app_usb_state(appid)
    status("removing %s" % appid)
    lunapub("luna://com.webos.applicationManager/dev/closeByAppId", {"id": appid}, timeout=20)
    fin = lambda t: re.search(r'"state"\s*:\s*"(removed|.*fail.*)"', t) or '"errorText"' in t
    out = lunapub_until("luna://com.webos.appInstallService/dev/remove", {"id": appid, "subscribe": True}, fin,
                        timeout=180, poll=lambda: not os.path.isdir(os.path.join(APPS, appid)))
    log("dev/remove", appid, out.replace("\n", " ")[-400:])
    for _ in range(20):
        if not os.path.isdir(os.path.join(APPS, appid)):
            _rm, left = _remove_usb_trees(appid)
            cleanup_helper_sync()
            status("removed %s" % appid)
            if left:
                return True, "removed, but its USB copy could not be deleted — it is listed under leftovers"
            if _on_usb and not _usb_ok:
                return True, "removed (its data stays on the disconnected USB drive — reconnect the drive and it will show up under leftovers)"
            return True, "removed"
        time.sleep(1)
    return False, "remove failed: " + out[-300:]


def _usb_tree_paths(appid):
    """USB trees belonging to one app: <drive>/webosatl/<appid> on every detected drive"""
    out = []
    try:
        drives = detect_usb_drives()
    except Exception:
        return out
    for d in drives:
        p = os.path.join(d["mount"], USB_DIR, appid)
        if os.path.lexists(p):
            out.append(p)
    return out


def _remove_usb_trees(appid):
    """delete an app's USB trees (they survive dev/remove of the wrapper dir); returns (removed, left)"""
    removed, left = [], []
    for p in _usb_tree_paths(appid):
        try:
            _remove_tree(p)
            if os.path.lexists(p):
                left.append(p)
            else:
                removed.append(p)
        except OSError as e:
            log("USB tree not removed:", p, e)
            left.append(p)
    return removed, left


def remove_all_apps():
    """remove every installed app (the manager itself stays): one call for the page's Remove-all button"""
    apps = [a["id"] for a in installed()]
    if not apps:
        return True, "no apps installed"
    done, failed = [], []
    for appid in apps:
        ok, _msg = remove_app(appid)
        (done if ok else failed).append(appid)
    _legacy_cache["t"] = 0
    status("removed all apps: %d ok, %d failed" % (len(done), len(failed)))
    if failed:
        return False, "removed %d apps; failed: %s" % (len(done), ", ".join(failed))
    return True, "removed %d apps" % len(done)


_legacy_cache = {"t": 0, "items": []}


def legacy_items():
    """leftovers of the pre-rename manager: old-ID apps/manager, orphaned USB trees, the USB runtime tree.
    Listed only — nothing is removed until the user taps Remove in the page. Cached 60 s (sizes walk trees)."""
    if time.time() - _legacy_cache["t"] < 60:
        return _legacy_cache["items"]
    out = []
    try:
        names = sorted(os.listdir(APPS))
    except OSError:
        names = []
    for d in names:
        if d in LEGACY_MANAGER_IDS or d.startswith(LEGACY_PREFIXES):
            title = d
            try:
                title = json.load(open(os.path.join(APPS, d, "appinfo.json"))).get("title", d)
            except (OSError, ValueError):
                pass
            try:
                mb = round(_tree_stats(os.path.join(APPS, d))[1] / 1048576.0, 1)
            except OSError:
                mb = 0
            out.append({"id": d, "title": title, "mb": mb, "drive": "",
                        "kind": "manager" if d in LEGACY_MANAGER_IDS else "app"})
    try:
        drives = detect_usb_drives()
    except Exception:
        drives = []
    try:
        rt_on_usb = runtime_on_usb()[0]
    except Exception:
        rt_on_usb = False
    for drv in drives:
        base = os.path.join(drv["mount"], USB_DIR)
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            continue
        for e in entries:
            p = os.path.join(base, e)
            if e == "rt":
                if not rt_on_usb and os.path.isdir(p):
                    try:
                        mb = round(_tree_stats(p)[1] / 1048576.0, 1)
                    except OSError:
                        mb = 0
                    out.append({"id": "rt", "title": "Shared runtime on USB (%s)" % drv["mount"],
                                "mb": mb, "drive": drv["mount"], "kind": "usb-runtime"})
                continue
            if e.startswith(PREFIX) or e.startswith(LEGACY_PREFIXES):
                if os.path.isdir(os.path.join(APPS, e)):
                    continue  # live app: its wrapper dir exists, the USB tree belongs to it
                if not os.path.lexists(p):
                    continue
                try:
                    mb = round(_tree_stats(p)[1] / 1048576.0, 1)
                except OSError:
                    mb = 0
                out.append({"id": e, "title": e, "mb": mb, "drive": drv["mount"], "kind": "usb"})
    _legacy_cache["t"] = time.time()
    _legacy_cache["items"] = out
    return out


def remove_legacy(appid, drive, kind):
    """remove one leftover listed by legacy_items(): an old-ID app/manager, an orphaned USB tree, or the USB
    runtime tree. Only ever runs when the user taps Remove — never automatic, never a silent wipe."""
    if kind in ("app", "manager"):
        if not (appid in LEGACY_MANAGER_IDS or appid.startswith(LEGACY_PREFIXES)):
            return False, "not a leftover"
        ok, msg = remove_app(appid, allow_legacy=True)
        if ok:
            _legacy_cache["t"] = 0
        return ok, msg
    if kind in ("usb", "usb-runtime"):
        if not appid or "/" in appid or not drive:
            return False, "bad leftover"
        if kind == "usb" and not (appid.startswith(PREFIX) or appid.startswith(LEGACY_PREFIXES)):
            return False, "not a leftover"
        try:
            mounts = [d["mount"] for d in detect_usb_drives()]
        except Exception:
            return False, "no USB drive found"
        if drive not in mounts:
            return False, "that USB drive is not connected"
        if kind == "usb-runtime":
            try:
                _on_usb = runtime_on_usb()[0]
            except Exception:
                _on_usb = False
            if _on_usb:
                return False, "the runtime is on that USB drive — it is in use"
        p = os.path.join(drive, USB_DIR, "rt" if kind == "usb-runtime" else appid)
        if not os.path.lexists(p):
            return False, "already gone"
        try:
            _remove_tree(p)
        except OSError as e:
            return False, "could not remove (%s)" % e
        if os.path.lexists(p):
            return False, "could not remove (in use or not writable)"
        _legacy_cache["t"] = 0
        status("removed leftover %s" % p)
        return True, "removed"
    return False, "unknown leftover"


def work(fn, *a):
    if not lock.acquire(blocking=False):
        return False, "busy: %s" % busy["what"]
    try:
        busy["what"] = NAMES.get(fn.__name__, fn.__name__)
        return fn(*a)
    except Exception as e:
        log("failed", fn.__name__, repr(e))
        status("error: %s" % e)
        return False, str(e)
    finally:
        busy["what"] = ""
        lock.release()


def _install_file(path, name):
    """Install path, merging a bundle APK first when it is one."""
    try:
        kind = bundleapk.detect_bundle(path)
    except Exception:
        kind = "unknown"
    if kind in ("apks", "apks-bundletool", "xapk"):
        merged = _upload_temp_path("merged.apk")
        try:
            out, rep = bundleapk.merge_to_apk(path, merged)
        except (bundleapk.BundleError, ValueError) as e:
            return False, str(e)
        try:
            ok, msg = install_apk(out, name)
            if ok:
                picked = ", ".join(rep.get("picked") or []) or "armeabi-v7a"
                msg = "%s (bundle: base + %s)" % (msg, picked)
            return ok, msg
        finally:
            try:
                os.remove(merged)
            except OSError:
                pass
    if kind == "aab":
        return False, ("App Bundle (.aab) cannot be installed directly - convert it "
                       "to .apks with bundletool (bundletool build-apks) on a PC and upload that instead.")
    abis = _apk_abis(path)
    if abis and not abis & {"armeabi-v7a", "armeabi"}:
        return False, ("This APK is for %s only, and the TV needs 32-bit ARM. Download the armeabi-v7a "
                       "(or universal) version of the app." % ", ".join(sorted(abis)))
    return install_apk(path, name)


def _apk_abis(path):
    """the ABIs an APK ships native libraries for (lib/<abi>/*.so), empty for an APK without native code"""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            return {n.split("/")[1] for n in z.namelist() if n.startswith("lib/") and n.endswith(".so") and n.count("/") >= 2}
    except (OSError, zipfile.BadZipFile):
        return set()


def from_url(url):
    if not re.match(r"^https?://", url or ""):
        return False, "need an http(s) URL"
    os.makedirs(WORK, exist_ok=True)
    tmp = _upload_temp_path("download.apk")
    status("downloading %s" % url[:80])
    req = urllib.request.Request(url, headers={"User-Agent": "webosatl-nr/1"})
    n = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 16)
            if not b:
                break
            n += len(b)
            if n > MAX_APK:
                raise RuntimeError("file too big")
            f.write(b)
    try:
        return _install_file(tmp, url.rsplit("/", 1)[-1][:60])
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def from_upload(path, name):
    try:
        return _install_file(path, name)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ------------------------------------------------------------------ web
CSS = """
:root{--bg:#0b0f14;--card:#151b23;--card2:#1c2430;--line:#263142;--fg:#e8eaf0;--mut:#93a0b4;--acc:#3ddc84;--acc2:#2bb86b;--bad:#ff7a7a}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:radial-gradient(circle at 50% -20%,#1b2633,var(--bg) 60%);color:var(--fg);min-height:100vh}
.wrap{max-width:860px;margin:0 auto;padding:20px 16px 60px}
header{display:flex;align-items:center;gap:14px;margin:6px 0 18px}header img{width:52px;height:52px;border-radius:14px}
h1{font-size:22px;margin:0}header small{color:var(--mut)}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:18px;margin:14px 0}
.card h2{font-size:16px;margin:0 0 12px;color:var(--mut);font-weight:600;letter-spacing:.3px;text-transform:uppercase}
.drop{border:2px dashed var(--line);border-radius:14px;padding:26px;text-align:center;cursor:pointer;transition:.2s}
.drop.on,.drop:hover{border-color:var(--acc);background:#13241b}.drop b{font-size:17px}.drop small{display:block;color:var(--mut);margin-top:6px}
.or{display:flex;align-items:center;gap:10px;color:var(--mut);margin:14px 0}.or:before,.or:after{content:"";flex:1;height:1px;background:var(--line)}
.urlrow{display:flex;gap:8px}input[type=text]{flex:1;min-width:0;font-size:16px;padding:12px 14px;border-radius:12px;border:1px solid var(--line);background:var(--card2);color:var(--fg)}
button{font-size:15px;padding:11px 16px;border-radius:12px;border:0;font-weight:700;cursor:pointer;background:var(--acc);color:#05200f}
button.ghost{background:var(--card2);color:var(--fg);border:1px solid var(--line)}button.bad{background:#3a1b20;color:var(--bad)}
button:disabled{opacity:.5;cursor:default}
.prog{display:none;margin-top:14px;background:var(--card2);border-radius:12px;padding:12px 14px}.prog.on{display:block}
.bar{height:6px;border-radius:3px;background:var(--line);overflow:hidden;margin-top:8px}.bar i{display:block;height:100%;width:40%;background:var(--acc);animation:mv 1.2s infinite ease-in-out}
@keyframes mv{0%{margin-left:-40%}100%{margin-left:100%}}
.msg{margin-top:10px;font-size:14px}.msg.ok{color:var(--acc)}.msg.err{color:var(--bad)}
#apps{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.app{padding:12px;border:1px solid var(--line);border-radius:14px;background:var(--card2);min-width:0}
.app:first-of-type{border-top:1px solid var(--line)}
.app-tools{display:flex;gap:10px;align-items:center;margin:0 0 12px;flex-wrap:wrap}
.app-tools input{min-width:180px;flex:1}
.app-tools select{font:inherit;padding:11px 12px;border-radius:12px;border:1px solid var(--line);background:var(--card2);color:var(--fg)}
.app-count{font-size:12px;color:var(--mut);white-space:nowrap}
.metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.metric{background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:10px;min-width:0}
.metric b{display:block;font-size:20px;line-height:1.2;overflow-wrap:anywhere}
.metric small{color:var(--mut);font-size:12px}
.meter{height:5px;border-radius:5px;background:var(--line);margin-top:8px;overflow:hidden}
.meter i{display:block;height:100%;background:var(--acc)}
.perf-list{margin-top:10px}.perf-row{display:flex;justify-content:space-between;gap:10px;border-top:1px solid var(--line);padding:8px 0;font-size:13px}
.perf-row span{color:var(--mut);text-align:right}
.bench-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}.bench-actions button{font-size:13px;padding:8px 12px}.benchout{white-space:pre-wrap;overflow-wrap:anywhere;font:12px ui-monospace,monospace;color:var(--mut);margin-top:10px;line-height:1.55}.perf-sub{font-size:12px;color:var(--mut);margin-top:3px}
@media(max-width:420px){.metrics{grid-template-columns:1fr 1fr}.row2{grid-template-columns:86px 1fr}.row2 .seg button{padding:8px 7px}}
.app img{width:64px;height:64px;border-radius:14px;background:var(--card2)}.app .t{font-weight:700;font-size:17px}.app .p{color:var(--mut);font-size:13px;word-break:break-all}
.opts{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;align-items:center}
.seg{display:inline-flex;background:var(--card2);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.seg button{background:none;color:var(--mut);border-radius:0;padding:8px 12px;font-weight:600}.seg button.sel{background:var(--acc);color:#05200f}
.empty{color:var(--mut);text-align:center;padding:18px}.log{font-family:ui-monospace,monospace;font-size:12.5px;color:var(--mut);white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word}
.card{min-width:0;overflow:hidden}
.head{display:flex;align-items:center;gap:12px;cursor:pointer;user-select:none}.head .txt{flex:1;min-width:0}
.chev{width:34px;height:34px;border-radius:10px;display:flex;align-items:center;justify-content:center;background:var(--card2);border:1px solid var(--line);transition:transform .2s}
.app.open .chev,.gen.open .chev{transform:rotate(180deg)}.gen.open .more{display:block}#gmsg:empty{display:none}.more{display:none;margin-top:12px;padding:12px;border-radius:12px;background:var(--card2)}.app.open .more{display:block}
.row2{display:grid;grid-template-columns:104px 1fr;align-items:center;gap:10px;margin:8px 0}.lbl{font-size:14px;color:var(--fg)}
.drive{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0;background:var(--card2);min-width:0}
.drive-top{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px}
.drive-name{font-weight:700;font-size:15px}
.drive-path{font-size:13px;color:var(--mut);overflow-wrap:anywhere;word-break:break-all;margin-top:6px}
.drive-meta{font-size:13px;margin-top:6px;overflow-wrap:anywhere}
.drive-badge{font-size:12px;font-weight:700;color:var(--acc);white-space:nowrap}
.seg button:disabled{opacity:1;cursor:default}
.row2 .seg{display:flex}.row2 .seg button{flex:1}
.sec{font-size:12px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--mut);margin:18px 0 6px;padding-top:12px;border-top:1px solid var(--line)}
.more .sec:first-child{margin-top:0;padding-top:0;border-top:0}
.btns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:10px 0 2px}.btns button,.btns .btn{width:100%;text-align:center;padding:11px 8px}
.btns .wide{grid-column:1/-1}.hint{font-size:12px;color:var(--mut);margin:4px 0 0}
.note{font-size:12.5px;color:var(--mut);margin:2px 0 8px}
.tag{font-size:11px;padding:2px 7px;border-radius:6px;background:#203528;color:var(--acc);margin-left:6px;vertical-align:2px;white-space:nowrap}

a.btn{font-size:15px;padding:11px 16px;border-radius:12px;font-weight:700;text-decoration:none;display:inline-block;background:var(--acc);color:#05200f}
a.btn.ghost{background:var(--card2);color:var(--fg);border:1px solid var(--line)}
.foot{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.foot .btn{font-size:13px;padding:8px 12px}
.sumbar{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:12px}
.sumbar .t{font-size:13px;font-weight:700;min-width:0;overflow-wrap:anywhere}.sumbar span{display:flex;gap:8px}
.sumbar button{padding:7px 14px;font-size:13px}
#sumbox{width:100%;min-height:180px;margin-top:6px;background:var(--card2);color:var(--fg);border:1px solid var(--line);border-radius:12px;font:12px ui-monospace,monospace;padding:10px}
"""

PAGE = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>ATL WebOS</title><link rel=icon href=/logo.png><style>%(css)s</style></head><body><div class=wrap>
<header><img src=/logo.png alt=""><div><h1>ATL WebOS</h1><small>Android apps on your TV</small></div></header>
<div class=card><h2>Add an app</h2>
<div class=drop id=drop onclick="document.getElementById('file').click()"><b>Choose an app or drop it here</b>
<small>APK, APKS, XAPK or APKM &middot; 32-bit ARM</small></div>
<input type=file id=file accept=".apk,.apks,.xapk,.apkm,.aab,application/vnd.android.package-archive,application/zip,application/octet-stream" hidden>
<div class=or>or from a link</div>
<div class=urlrow><input type=text id=url placeholder="https://example.com/app.apk"><button id=go>Install</button></div>
<div class=prog id=prog><span id=pt>Working...</span><div class=bar><i></i></div><small style="color:var(--mut)">Keep ATL WebOS open on the TV.</small></div>
<div class=msg id=msg></div></div>
<div class="card gen" id=gen><div class=head onclick="$('gen').classList.toggle('open')"><div class=txt><h2 style="margin:0">General settings</h2></div><div class=chev id=genchev></div></div>
<div class=more id=genbody></div><div class=msg id=gmsg></div></div>
<div class=card><h2>Live performance</h2><div id=perf><div class=empty>Sampling TV performance...</div></div><div class=bench-actions><button id=benchrun onclick="runBenchmark()">Run 30-second performance test</button><button class=ghost onclick="copyBenchmark()">Copy last report</button></div><div id=benchout class=benchout>Run the test while using an app to record CPU, RAM, helper-process usage and available video pacing data.</div></div>
<div class=card><h2>Root Edition</h2><div id=rootstatus><div class=empty>Checking Homebrew Channel root service...</div></div>
<div class=btns><button onclick="rootAction('install')">Enable Root Edition</button><button class=ghost onclick="rootRefresh()">Refresh status</button>
<button class=ghost onclick="rootAction('disable')">Disable root tuning</button><button class=bad onclick="rootAction('uninstall')">Remove root integration</button></div>
<div class=hint>Optional Homebrew Channel integration. Android apps stay under their normal app identities; the root helper manages its own hook/state, adjusts ATL thread priority and reads hardware limits. It does not overclock the TV or modify system partitions.</div><div class=msg id=rootmsg></div></div>
<div class=card><h2>App library</h2><div class=app-tools><input id=appSearch type=text placeholder="Search apps or package names" oninput="renderApps()"><select id=appFilter onchange="renderApps()"><option value=all>All apps</option><option value=tv>TV apps</option><option value=phone>Phone-style apps</option></select><span class=app-count id=appCount></span></div><div id=apps><div class=empty>Loading...</div></div>
<div id=legacy></div>
<div class=foot><span class=hint>Problem with an app? Make it happen, then tap Get report.</span><a class="btn ghost" href="/api/report?id=all">Report for all apps</a> <button class=bad onclick="rmAll()">Remove all apps</button></div>
<div class=msg id=rmsg></div><div id=sumwrap hidden><div class=sumbar><span class=t id=sumtitle>Summary</span><span><button id=sumcopy onclick="copyBox()">Copy</button><button class=ghost onclick="$('sumwrap').hidden=true">Hide</button></span></div><textarea id=sumbox readonly></textarea></div></div>
<div class=card><h2>Storage</h2><div id=storage><div class=empty>Loading...</div></div><div class=msg id=smsg></div>
<div class=hint>Use a FAT32, exFAT or NTFS stick, plugged in after the TV has started. Apps moved to it need it to start.</div></div>
<div class=card><h2>Activity</h2><div class=log id=log></div></div>
</div><script>
const $=id=>document.getElementById(id);let busy=false;
function msg(t,c){const m=$('msg');m.textContent=t||'';m.className='msg '+(c||'')}
function prog(on,t){$('prog').className='prog'+(on?' on':'');if(t)$('pt').textContent=t;busy=on;$('go').disabled=on}
async function api(u,body,h){const r=await fetch(u,{method:'POST',body:body,headers:h||{'Content-Type':'application/json'}});
 if(r.status==403){location.reload();return {ok:false,msg:'PIN needed'}}return r.json()}
async function run(u,body,h,label){if(busy)return;msg('');prog(true,label);try{const j=await api(u,body,h);msg(j.msg,j.ok?'ok':'err')}
 catch(e){msg('Lost the connection: is ATL WebOS still open on the TV?','err')}prog(false);refresh()}
function renderRoot(r){if(!r){$('rootstatus').textContent='Root status unavailable.';return}
 const rows=[['Root service',r.available=='1'?'Available':'Not available'],['Boot hook',r.hook||'not installed'],['Supervisor',r.agent||'stopped'],['CPU / RAM',(r.cpu_cores||'?')+' cores · '+(r.mem_total_mb||'?')+' MB'],['Thermal',r.thermal_c||'not exposed'],['CPU priority tool',r.renice||'not exposed'],['Last root event',r.last_event||'none']];
 let h=rows.map(x=>'<div class=row2><span class=lbl>'+esc(x[0])+'</span><span>'+esc(x[1])+'</span></div>').join('');
 h+='<div class=hint>'+esc(r.gpu||'GPU device not exposed')+' · '+esc(r.governors||'CPU governor not exposed')+'</div>';
 if(r.message)h+='<div class=hint>'+esc(r.message)+'</div>';$('rootstatus').innerHTML=h}
async function rootRefresh(){try{const r=await fetch('/api/root/status',{cache:'no-store'});const j=await r.json();renderRoot(j.details);const m=$('rootmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err')}
 catch(e){$('rootstatus').textContent='Homebrew Channel root service could not be queried.'}}
async function rootAction(action){const labels={install:'Installing root startup integration...',enable:'Enabling Root Edition...',disable:'Disabling root startup and tuning...',uninstall:'Removing ATL root integration...'};
 if(action=='uninstall'&&!confirm('Remove ATL root integration? Your Android apps and ATL manager will remain installed.'))return;
 const m=$('rootmsg');m.textContent=labels[action]||'Working...';m.className='msg';
 try{const j=await api('/api/root',JSON.stringify({action:action}));m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');renderRoot(j.details)}catch(e){m.textContent='Root operation failed: '+e;m.className='msg err'}
 rootRefresh()}
$('go').onclick=()=>{const u=$('url').value.trim();if(!/^https?:\\/\\//.test(u)){msg('Paste a link that starts with http(s)://','err');return}
 run('/api/url',JSON.stringify({url:u}),null,'Downloading and installing...')};
function upload(f){if(!f)return;if(!/\\.(apk|apks|xapk|apkm|aab|zip)$/i.test(f.name)&&f.type!='application/vnd.android.package-archive'&&f.type!='application/zip'&&f.type!='application/octet-stream'&&f.type!=''){msg('That is not an APK or bundle (.apk, .apks, .xapk)','err');return}
 run('/api/upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'},'Uploading '+f.name+' and installing...')}
$('file').onchange=e=>upload(e.target.files[0]);const d=$('drop');
['dragenter','dragover'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.add('on')}));
['dragleave','drop'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.remove('on')}));
d.addEventListener('drop',e=>upload(e.dataTransfer.files[0]));
function esc(t){return (t||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function seg(id,key,val,opts){return '<span class=seg>'+opts.map(o=>'<button class="'+(o[0]==val?'sel':'')+'" onclick="set(\\''+id+'\\',\\''+key+'\\',\\''+o[0]+'\\')">'+o[1]+'</button>').join('')+'</span>'}
async function set(id,k,v){const b={id:id};b[k]=(k=='cursor'||k=='hw')?v=='on':v;const j=await api('/api/settings',JSON.stringify(b));msg(j.msg,j.ok?'ok':'err');refresh()}
function profileSeg(id,v){const opts=[['tv','TV'],['phone','Phone'],['compat','Compat']];return '<span class=seg>'+opts.map(o=>'<button class="'+(o[0]==v?'sel':'')+'" data-id="'+esc(id)+'" data-profile="'+o[0]+'" onclick="setProfile(this.dataset.id,this.dataset.profile)">'+o[1]+'</button>').join('')+'</span>'+(v=='custom'?' <small class=hint>Custom</small>':(v=='auto'?' <small class=hint>Default</small>':''))}
async function setProfile(id,p){const j=await api('/api/profile',JSON.stringify({id:id,profile:p}));msg(j.msg,j.ok?'ok':'err');refresh()}
function rm(id,t){if(confirm('Uninstall '+t+' from the TV?'))run('/api/remove',JSON.stringify({id:id}),null,'Uninstalling '+t+'...')}
function rmAll(){if(confirm('Remove ALL Android apps from the TV? The manager itself stays.'))run('/api/remove-all','{}',null,'Removing all apps...')}
function rmLegacy(b){const t=b.dataset.title;if(confirm('Remove leftover '+t+' from the TV? This deletes the app and its data.'))run('/api/legacy-remove',JSON.stringify({id:b.dataset.id,drive:b.dataset.drive,kind:b.dataset.kind}),null,'Removing '+t+'...')}
async function rmLegacyAll(){const items=window._legacy||[];if(!items.length)return;if(!confirm('Remove all '+items.length+' leftovers from the old ATL WebOS? This deletes each app and its data.'))return;prog(true,'Removing leftovers...');let ok=0,bad=0;for(const it of items){try{const j=await api('/api/legacy-remove',JSON.stringify({id:it.id,drive:it.drive||'',kind:it.kind}));if(j.ok)ok++;else bad++}catch(e){bad++}}prog(false);msg(bad?('Removed '+ok+' leftovers, '+bad+' failed'):('Removed '+ok+' leftovers'),bad?'err':'ok');refresh()}
function legacyCard(items){window._legacy=items||[];if(!items||!items.length)return '';let h='<div class=sec>Left over from the old ATL WebOS</div><div class=hint>Left by an older version or a removed app. Nothing is deleted until you tap Remove.</div>';items.forEach(a=>{h+='<div class=row2><span class=lbl>'+esc(a.title)+'</span><span>'+a.mb+' MB &middot; '+(a.kind=='manager'?'old manager':a.kind=='usb-runtime'?'runtime on USB':'app')+' &nbsp;<button class=bad style="padding:6px 10px;font-size:13px" data-id="'+a.id+'" data-drive="'+(a.drive||'')+'" data-kind="'+a.kind+'" data-title="'+esc(a.title)+'" onclick="rmLegacy(this)">Remove</button></span></div>'});h+='<div class=btns><button class=bad onclick="rmLegacyAll()">Remove all leftovers</button></div>';return h}
function rb(id,t){run('/api/rebuild',JSON.stringify({id:id}),null,'Reinstalling '+t+'...')}
function rmsg(t,c){const m=$('rmsg');m.textContent=t;m.className='msg '+(c||'');m.scrollIntoView({block:'nearest'})}
/* the page is plain http on the home network, where browsers allow the clipboard API only on localhost; there
   the textarea is selected and copied with execCommand, which works from a tap (the Copy button) */
function selBox(){const b=$('sumbox');b.focus();b.select();try{b.setSelectionRange(0,b.value.length)}catch(e){}}
function execCopy(){try{return document.execCommand('copy')}catch(e){return false}}
function clip(t){if(navigator.clipboard&&window.isSecureContext)return navigator.clipboard.writeText(t).then(()=>true,()=>{selBox();return execCopy()});
 selBox();return Promise.resolve(execCopy())}
function copyBox(){const btn=$('sumcopy');clip($('sumbox').value).then(ok=>{btn.textContent=ok?'Copied':'Copy failed: select the text';
 setTimeout(()=>{btn.textContent='Copy'},2500)})}
function copyText(t,title){$('sumbox').value=t;$('sumtitle').textContent='Summary: '+(title||'app');$('sumwrap').hidden=false;
 return clip(t).then(ok=>ok?'Summary copied: paste it into your bug report. It is also shown below.':'Tap Copy below to copy the summary, then paste it into your bug report.')}
function sum(id){const a=(window._apps||[]).find(x=>x.id==id);fetch('/api/summary?id='+id,{cache:'no-store'}).then(r=>{if(!r.ok)throw 0;return r.text()})
 .then(t=>copyText(t,a&&a.title)).then(m=>rmsg(m,'ok')).catch(()=>rmsg('Could not get the summary','err'))}
async function xl(id,on){const j=await api('/api/extra',JSON.stringify({id:id,on:on}));rmsg(j.msg,j.ok?'ok':'err');refresh()}
function sm(t,c){const m=$('smsg');m.textContent=t;m.className='msg '+(c||'')}
async function useDrive(m){const j=await api('/api/storage/use',JSON.stringify({mount:m}));sm(j.msg,j.ok?'ok':'err');refresh()}
async function installRuntime(m){if(busy)return;sm('');prog(true,'Verifying and installing the full ART runtime on USB...');try{const j=await api('/api/storage/runtime/install',JSON.stringify({mount:m}));sm(j.msg,j.ok?'ok':'err')}catch(e){sm('Runtime installation failed: '+e,'err')}prog(false);refresh()}
async function mv(id,to){if(busy)return;sm('');prog(true,to=='usb'?'Moving to the USB drive...':'Moving back to internal storage...');try{const j=await api('/api/storage/move',JSON.stringify({id:id,to:to}));sm(j.msg,j.ok?'ok':'err')}catch(e){sm('Lost the connection: is ATL WebOS still open on the TV?','err')}prog(false);refresh()}
function storageCard(s){
 if(!s)return '<div class=empty>Loading...</div>';
 let h='<div class=row2><span class=lbl>Internal storage</span><span>'+(s.internal_free_mb==null?'?':s.internal_free_mb+' MB free')+'</span></div>';
 const rt=s.runtime||{};
 h+='<div class=sec>Shared Android runtime</div>';
 h+='<div class=hint>'+(rt.ready?(rt.on_usb?'Running from USB: '+esc(rt.target||'external drive'):'Installed in internal storage'):'Not installed yet. USB-first setup keeps the large ART runtime off internal flash.')+'</div>';
 if(!s.drives.length)h+='<div class=hint>No USB stick found.</div>';
 if(s.jail&&!s.jail.ok)h+='<div class=msg err>Moving app payloads to USB is off: '+esc(s.jail.reason||'no verified jail files for this TV')+'</div>';
 s.drives.forEach(d=>{
  const fs=(d.fstype&&d.fstype!='?')?esc(d.fstype):'filesystem unknown';
  const free=d.free_mb==null?'free space unknown':d.free_mb+' MB free';
  const where=d.mounted?'separate drive':'on internal storage';
  const arg=JSON.stringify(d.mount);
  let action='';
  if(d.usable&&d.runtime_active)action='<span class=drive-badge>active ATL runtime</span>';
  else if(d.usable&&d.runtime_bundle)action='<div class=btns><button onclick="installRuntime('+arg+')">Install ATL runtime here</button></div>';
  else if(d.usable)action='<div class=drive-meta>Copy atl-runtime32.tar.gz and atl-runtime32.tar.gz.sha256 into this drive’s webosatl folder, then refresh.</div>';
  h+='<div class=drive><div class=drive-top><span class=drive-name>USB drive &middot; '+esc(d.dev)+'/'+esc(d.part)+'</span>'+ 
   (d.usable?(s.atl_drive==d.mount?'<span class=drive-badge>app-data drive</span>':'<button class=ghost style="padding:6px 10px;font-size:13px" onclick="useDrive('+arg+')">Use for app data</button>'):'')+
   '</div><div class=drive-path>'+esc(d.mount)+'</div>'+
   '<div class=drive-meta>'+fs+' &middot; '+free+' &middot; '+where+'</div>'+action+
   (d.usable?'':'<div class=drive-meta style="color:var(--bad)">'+esc(d.reason||'not usable')+'</div>')+'</div>';
 });
 const blocked=s.apps.filter(a=>a.on_usb&&!a.usb_ok);
 if(blocked.length)h+='<div class=msg err>USB drive not connected — reconnect '+(blocked[0].usb_drive||'it')+' to use: '+blocked.map(a=>esc(a.title)).join(', ')+'</div>';
 if(rt.on_usb&&rt.ready)h+='<div class=hint>New APK uploads and downloads are stored on the USB drive. Compiled ART cache is moved there after preparation when supported. Keep the drive connected while using Android apps.</div>';
 return h}
const open_={};let last='';
function tog(id){open_[id]=!open_[id];const e=document.getElementById('a_'+id.replace(/\\./g,'_'));if(e)e.classList.toggle('open',!!open_[id])}
const CHEV='<svg width=18 height=18 viewBox="0 0 24 24"><path d="M6 9l6 6 6-6" fill=none stroke="#e8eaf0" stroke-width=2.4 stroke-linecap=round stroke-linejoin=round></path></svg>';
$('genchev').innerHTML=CHEV;let lastGen='';
function genCard(g){const b=(v,t)=>'<button class="'+(g.memguard==v?'sel':'')+'" data-v='+v+' onclick="gset(this)">'+t+'</button>';
 return '<div class=row2><span class=lbl>Memory guard</span><span class=seg>'+b('off','Off')+b('on','On')+'</span></div>'+
 '<div class=hint>On (the default): an app closes itself when the TV is about to run out of memory (under 10 MB free), before webOS restarts the TV. Off: apps keep running, and webOS may restart the TV if memory runs out. Applies to every app the next time it starts.</div>'}
async function gset(e){const j=await api('/api/general',JSON.stringify({memguard:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
function card(a){const q=esc(a.title).replace(/'/g,'');return '<div class="app'+(open_[a.id]?' open':'')+'" id="a_'+a.id.replace(/\\./g,'_')+'">'+
 '<div class=head onclick="tog(\\''+a.id+'\\')"><img src="/icon?id='+a.id+'&v='+encodeURIComponent(a.ver)+'" alt="" width=56 height=56 style="border-radius:13px">'+
 '<div class=txt><div class=t>'+esc(a.title)+(a.leanback?'<span class=tag>TV app</span>':'')+'</div><div class=p>'+esc(a.pkg)+' &middot; '+a.mb+' MB</div></div>'+
 '<div class=chev>'+CHEV+'</div></div><div class=more>'+
 '<div class=sec>Performance profile</div>'+profileSeg(a.id,a.profile)+'<div class=hint>TV: D-pad focus and GPU drawing. Phone: Magic Remote pointer and drag. Compatibility: standard GTK drawing and the older A/V path. Profiles apply on the next app start; individual settings below can override them.</div>'+
 '<div class=sec>App settings</div>'+
 '<div class=row2><span class=lbl>Movement</span>'+seg(a.id,'dpad',a.dpad,[['keys','Focus'],['mouse','Cursor']])+'</div>'+
 (a.dpad=='mouse'?'<div class=hint>Cursor mode gives phone-style apps a pointer. Scroll step controls CH+/CH- and PgUp/PgDn.</div>':'<div class=hint>Focus mode sends arrows to the Android app. Scroll step controls CH+/CH- and PgUp/PgDn.</div>')+
 (a.dpad=='mouse'?'<div class=row2><span class=lbl>Cursor arrow</span>'+seg(a.id,'cursor',a.cursor?'on':'off',[['on','Show'],['off','Hide']])+'</div>':'')+
 '<div class=row2><span class=lbl>Scroll step</span>'+seg(a.id,'scroll',a.scroll,[['1','Small'],['3','Normal'],['5','Large']])+'</div>'+
 '<div class=row2><span class=lbl>Video</span>'+seg(a.id,'hw',a.hw?'on':'off',[['on','Hardware'],['off','Software']])+'</div>'+
 (a.hw?'<div class=row2><span class=lbl>A/V pipeline</span>'+seg(a.id,'av',a.av,[['old','Old'],['new','New']])+'</div>':'')+
 '<div class=row2><span class=lbl>Drawing</span>'+seg(a.id,'skia',a.skia,[['off','Standard'],['on','Skia'],['gpu','Skia GPU']])+'</div>'+
 '<div class=row2><span class=lbl>CPU priority</span>'+seg(a.id,'root_sched',a.root_sched,[['system','System'],['performance','Boost'],['balanced','Balanced'],['eco','Eco'],['adaptive','Adaptive']])+'</div>'+
 '<div class=hint>System uses nice 0, Balanced -1, Boost -2 and Eco +3. Adaptive uses Boost below 78°C, Balanced at 78–85°C, Eco at or above 85°C, and Balanced when thermal sensors are unavailable. These are Linux task-priority hints, not CPU-frequency controls. Root Edition is required.</div>'+
 '<div class=row2><span class=lbl>Background</span>'+seg(a.id,'background',a.background,[['close','Close'],['keep','Keep alive'],['auto','Auto reclaim']])+'</div>'+
 '<div class=hint>Keep alive prevents Home-close; Root Edition lowers its hidden-app priority. Auto reclaim requires the Root Edition supervisor to be running. Below 96 MB MemAvailable it asks xdgshim to close one opted-in hidden app through ATL’s normal shutdown path. It never targets foreground apps; unsupported memory metrics disable reclaim. Disabling Root Edition resets Auto to Close.</div>'+
 '<div class=row2><span class=lbl>Launch timing</span>'+seg(a.id,'timing',a.timing?'on':'off',[['on','On'],['off','Off']])+'</div>'+
 '<div class=hint>Records launcher phases and the first window-focus marker. It does not instrument ART internals or measure the exact first rendered pixel.</div>'+
 '<div class=row2><span class=lbl>Storage</span><span class=seg><button class="'+(a.usb[0]?'':'sel')+'"'+(a.usb[0]?'':' disabled')+' onclick="mv(\\''+a.id+'\\',\\'internal\\')">Internal</button><button class="'+(a.usb[0]?'sel':'')+'"'+(a.usb[0]?' disabled':'')+' onclick="mv(\\''+a.id+'\\',\\'usb\\')">USB</button></span>'+(a.usb[0]&&!a.usb[1]?' <b style="color:var(--bad)">USB drive missing</b>':'')+(a.usb_cache_bad?' <b style="color:var(--bad)">USB copy damaged: move it back to Internal</b>':'')+'</div>'+
 '<div class=btns><button class=ghost onclick="rb(\\''+a.id+'\\',\\''+q+'\\')">Reinstall</button><button class=bad onclick="rm(\\''+a.id+'\\',\\''+q+'\\')">Uninstall</button></div>'+
 '<div class=sec>Logging</div>'+
 '<div class=row2><span class=lbl>Extra logging</span><span class=seg><button class="'+(a.xl?'':'sel')+'" onclick="xl(\\''+a.id+'\\',false)">Off</button>'+
 '<button class="'+(a.xl?'sel':'')+'" onclick="xl(\\''+a.id+'\\',true)">On</button></span></div>'+
 (a.xl&&a.xl_once?'<div class=hint>Installed by an older ATL WebOS: extra logging covers only the next start. Tap Reinstall once so it stays on.</div>':'')+
 '<div class=btns><a class="btn wide" href="/api/report?id='+a.id+'">Get report</a>'+
 '<button class=ghost onclick="sum(\\''+a.id+'\\')">Copy summary</button></div></div></div>'}
function perfCard(p){if(!p)return '<div class=empty>Performance data unavailable.</div>';
 const cpu=p.cpu_percent==null?'Sampling':Math.round(p.cpu_percent)+'%%';
 const m=p.memory||{}, used=m.used_mb==null?'?':m.used_mb+' MB', total=m.total_mb==null?'?':m.total_mb+' MB';
 const memPct=m.used_percent==null?0:Math.max(0,Math.min(100,m.used_percent));
 const cpuPct=p.cpu_percent==null?0:Math.max(0,Math.min(100,p.cpu_percent));
 const psi=p.memory_pressure||{}, psiText=psi.available?('memory PSI avg10 '+psi.some_avg10+'%'+(psi.full_avg10==null?'':' · full '+psi.full_avg10+'%')):'memory PSI not exported by this kernel';
 let h='<div class=metrics><div class=metric><b>'+cpu+'</b><small>TV CPU activity</small><div class=meter><i style="width:'+cpuPct+'%%"></i></div></div>'+ 
 '<div class=metric><b>'+used+'</b><small>Used memory / '+total+'</small><div class=meter><i style="width:'+memPct+'%%"></i></div></div>'+ 
 '<div class=metric><b>'+p.running_count+'</b><small>Running ATL apps</small></div></div>';
 h+='<div class=hint>Swap: '+(m.swap_used_mb==null?'?':m.swap_used_mb+' MB used / '+(m.swap_total_mb||0)+' MB')+' · '+esc(psiText)+'</div><div class=perf-list>';
 if(p.running_apps&&p.running_apps.length){p.running_apps.forEach(a=>{
  h+='<div class=perf-row><strong>'+esc(a.title)+'</strong><span>'+(a.process_rss_mb==null?(a.rss_mb==null?'RAM ?':a.rss_mb+' MB RSS'):a.process_rss_mb+' MB process RSS')+(a.cpu_percent==null?'':' · '+a.cpu_percent+'% CPU')+(a.total_threads==null?'':' · '+a.total_threads+' threads')+'</span></div>';
  if(a.helper_rss_mb)h+='<div class=perf-sub>Window/decoder helper processes: '+a.helper_rss_mb+' MB RSS (main process '+(a.rss_mb==null?'?':a.rss_mb+' MB')+')</div>';
  if(a.first_focus_ms!=null)h+='<div class=perf-sub>Launch to first window-focus marker: '+a.first_focus_ms+' ms</div>';
  if(a.video&&a.video.running_log){let v=a.video;let d=(v.codec?v.codec+(v.fps?' · '+v.fps+' fps':''):'hardware video log')+(v.feeds==null?'':' · '+v.feeds+' feeds')+(v.avg_frame_gap_ms==null?'':' · '+v.avg_frame_gap_ms+' ms avg gap')+(v.max_frame_gap_ms==null?'':' · '+v.max_frame_gap_ms+' ms max gap')+(v.late_frames_over_10ms==null?'':' · '+v.late_frames_over_10ms+' late frames');h+='<div class=perf-sub>Video: '+esc(d)+'</div>'}
 })}else h+='<div class=hint style="margin-top:10px">No ATL app process is currently visible to the manager.</div>';
 h+='</div><div class=hint>Samples every 3 seconds. Process RSS totals include shared pages and are not unique physical-memory totals. Window timing is the first TV keyboard-focus marker, not a pixel-level frame timestamp. Video pacing appears after atlvdec has logged a 300-frame sample.</div>';
 return h}
let benchmarkText='';
async function runBenchmark(){const btn=$('benchrun');if(btn.disabled)return;btn.disabled=true;const samples=[];$('benchout').textContent='Collecting 10 samples. Keep the app workload consistent during the test...';
 try{for(let i=0;i<11;i++){const r=await fetch('/api/state',{cache:'no-store'});if(!r.ok)throw new Error('TV manager returned HTTP '+r.status);const s=await r.json();if(s.auth===false){location.reload();return}if(s.performance)samples.push(s.performance);$('benchout').textContent='Sample '+(i+1)+' / 11';if(i<10)await new Promise(resolve=>setTimeout(resolve,3000));}
  const nums=samples.map(x=>x.cpu_percent).filter(x=>Number.isFinite(x));const avgs=samples.map(x=>x.memory&&x.memory.available_mb).filter(x=>Number.isFinite(x));const used=samples.map(x=>x.memory&&x.memory.used_percent).filter(x=>Number.isFinite(x));
  const apps={};samples.forEach(x=>(x.running_apps||[]).forEach(a=>{const k=a.id;apps[k]=apps[k]||{title:a.title,ram:[],helper:[],cpu:[],focus:[],video:null};if(Number.isFinite(a.process_rss_mb))apps[k].ram.push(a.process_rss_mb);if(Number.isFinite(a.helper_rss_mb))apps[k].helper.push(a.helper_rss_mb);if(Number.isFinite(a.cpu_percent))apps[k].cpu.push(a.cpu_percent);if(Number.isFinite(a.first_focus_ms))apps[k].focus.push(a.first_focus_ms);if(a.video&&a.video.feeds!=null)apps[k].video=a.video;}));
  const avg=a=>a.length?(a.reduce((n,v)=>n+v,0)/a.length).toFixed(1):'n/a',max=a=>a.length?Math.max(...a).toFixed(1):'n/a',min=a=>a.length?Math.min(...a).toFixed(1):'n/a';
  const lines=['ATL WebOS 30-second performance test','Samples: '+samples.length,'TV CPU average / peak: '+avg(nums)+'% / '+max(nums)+'%','Free RAM minimum / average: '+min(avgs)+' MB / '+avg(avgs)+' MB','Memory used peak: '+max(used)+'%'];
  Object.values(apps).forEach(a=>{lines.push('',a.title,'Process RSS peak: '+max(a.ram)+' MB (includes helper RSS; shared pages may be counted more than once)','Helper RSS peak: '+max(a.helper)+' MB','CPU average / peak: '+avg(a.cpu)+'% / '+max(a.cpu)+'%','Launch-to-window-focus marker: '+(a.focus.length?avg(a.focus)+' ms average':'not captured'));if(a.video)lines.push('Video: '+(a.video.codec||'hardware decode')+'; '+a.video.feeds+' feeds; gap avg/max '+a.video.avg_frame_gap_ms+'/'+a.video.max_frame_gap_ms+' ms; late >10ms '+a.video.late_frames_over_10ms);});
  lines.push('','Limitations: this is a live workload sample, not a synthetic FPS or decoder-throughput test. Cold/warm launches must be repeated manually. No automatic app-switch latency or pixel-level frame pacing is claimed.');benchmarkText=lines.join('\\n');$('benchout').textContent=benchmarkText;
 }catch(e){$('benchout').textContent='Benchmark could not finish: '+e.message;}finally{btn.disabled=false}}
function copyBenchmark(){if(!benchmarkText){$('benchout').textContent='Run the test first.';return}if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(benchmarkText).then(()=>{$('benchout').textContent=benchmarkText+'\\n\\nCopied to clipboard.'}).catch(()=>{$('benchout').textContent=benchmarkText+'\\n\\nClipboard access was blocked by the browser.'})}else{$('benchout').textContent=benchmarkText+'\\n\\nClipboard API is not available in this browser.'}}

function renderApps(){const all=window._apps||[],q=($('appSearch').value||'').trim().toLowerCase(),mode=$('appFilter').value;
 const items=all.filter(a=>{const text=(a.title+' '+a.pkg).toLowerCase();return (!q||text.includes(q))&&(mode=='all'||(mode=='tv'?a.leanback:!a.leanback))});
 $('appCount').textContent=items.length+' / '+all.length;
 $('apps').innerHTML=items.length?items.map(card).join(''):'<div class=empty>No apps match this filter.</div>'}
async function refresh(){let s;try{s=await (await fetch('/api/state',{cache:'no-store'})).json()}catch(e){return}
 if(s.auth===false){location.reload();return}
 $('log').textContent=s.status||'';if(s.busy&&!busy){prog(true,'Busy: '+s.busy)}else if(!s.busy&&busy&&!$('go').disabled){prog(false)}
 $('storage').innerHTML=storageCard(s.storage);window._apps=s.apps;
 $('perf').innerHTML=perfCard(s.performance);
 if(s.general){const gk=JSON.stringify(s.general);if(gk!==lastGen){lastGen=gk;$('genbody').innerHTML=genCard(s.general)}}
 const key=JSON.stringify(s.apps);if(key!==last){last=key;renderApps()}
 $('legacy').innerHTML=legacyCard(s.legacy);}
refresh();setInterval(refresh,3000);rootRefresh();setInterval(rootRefresh,30000);
</script></body></html>"""

LOGIN = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>ATL WebOS</title><link rel=icon href=/logo.png><style>%s
.pin{max-width:380px;margin:12vh auto;text-align:center}.pin img{width:96px;border-radius:22px}
.pin input{font-size:34px;letter-spacing:12px;text-align:center;width:220px;padding:12px;border-radius:14px;border:1px solid var(--line);background:var(--card2);color:var(--fg);margin:18px 0}
</style></head><body><div class=pin><img src=/logo.png alt=""><h1>ATL WebOS</h1><p style="color:var(--mut)">Enter the PIN shown on the TV</p><p style="color:var(--mut);font-size:14px">The connection is not encrypted: use this page only on your own home network. The PIN and the login end when ATL WebOS closes on the TV.</p>
<form method=post action=/pin><input name=pin inputmode=numeric maxlength=4 autocomplete=off autofocus><br><button>Continue</button></form>%s</div></body></html>"""

_session_secret = secrets.token_hex(24)


def session_token():
    """login cookie value: valid for this run of the manager only (the secret lives in memory, the PIN is new)"""
    return hashlib.sha256((_session_secret + ":" + pin()).encode()).hexdigest()[:40]



class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def authed(self):
        return ("nrsid=" + session_token()) in (self.headers.get("Cookie") or "")

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def file(self, path, ctype="image/png"):
        try:
            with open(path, "rb") as f:
                return self.send(200, f.read(), ctype)
        except OSError:
            return self.send(404, "", "text/plain")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/logo.png":
            return self.file(os.path.join(D, "bin", "logo.png"))
        if not self.authed():
            if u.path == "/api/state":
                return self.send(200, json.dumps({"auth": False}), "application/json")
            return self.send(200, LOGIN % (CSS, ""))
        if u.path == "/icon":
            i = urllib.parse.parse_qs(u.query).get("id", [""])[0]
            if i.startswith(PREFIX) and "/" not in i:
                return self.file(os.path.join(APPS, i, "icon.png"))
            return self.send(404, "", "text/plain")
        if u.path == "/api/root/status":
            ok, msg, details = root_control("status")
            return self.send(200, json.dumps({"ok": ok, "msg": msg, "details": details}), "application/json")
        if u.path in ("/api/report", "/api/summary"):
            try:
                z, summary, name = problem_report(urllib.parse.parse_qs(u.query).get("id", [""])[0])
            except ValueError:
                return self.send(404, "no such app", "text/plain")
            if u.path == "/api/summary":
                return self.send(200, summary, "text/plain; charset=utf-8")
            return self.send(200, z, "application/zip", {"Content-Disposition": 'attachment; filename="%s"' % name})
        if u.path == "/api/state":
            try:
                st = open(STATUS).read()
            except OSError:
                st = ""
            lines = st.strip().splitlines()
            apps = installed()
            return self.send(200, json.dumps({"apps": apps, "busy": busy["what"],
                                              "status": "\n".join(reversed(lines)),
                                              "storage": storage_status(),
                                              "performance": performance_status(apps),
                                              "general": read_general(),
                                              "legacy": legacy_items()}), "application/json")
        self.send(200, PAGE % {"css": CSS})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if path.path == "/pin":
            body = self.rfile.read(min(n, 1000)).decode(errors="replace")
            _fails, locked_until = pin_fail_state()
            if locked_until:
                left = int((locked_until - time.time() + 59) // 60)
                return self.send(200, LOGIN % (CSS, "<p class='msg err'>Too many wrong PINs — try again in %d minute%s</p>" % (left, "" if left == 1 else "s")))
            if urllib.parse.parse_qs(body).get("pin", [""])[0] == pin():
                pin_fail_record(True)
                return self.send(303, "", extra={"Location": "/", "Set-Cookie": "nrsid=%s; Path=/; HttpOnly; SameSite=Strict" % session_token()})
            fails = pin_fail_record(False)
            if fails >= PIN_MAX_FAILS:
                return self.send(200, LOGIN % (CSS, "<p class='msg err'>Too many wrong PINs — try again in %d minutes</p>" % (PIN_LOCK_SECONDS // 60)))
            return self.send(200, LOGIN % (CSS, "<p class='msg err'>Wrong PIN</p>"))
        if not self.authed():
            return self.send(403, json.dumps({"ok": False, "msg": "PIN needed (reload the page)"}), "application/json")
        if path.path == "/api/upload":
            if n <= 0 or n > MAX_APK:
                return self.send(400, json.dumps({"ok": False, "msg": "file too big or empty"}), "application/json")
            if lock.locked():
                return self.send(200, json.dumps({"ok": False, "msg": "busy: %s" % busy["what"]}), "application/json")
            name = urllib.parse.parse_qs(path.query).get("name", ["upload.apk"])[0][:60]
            tmp = _upload_temp_path(name)
            left = n
            status("receiving %s (%.1f MB)" % (name, n / 1048576.0))
            with open(tmp, "wb") as f:
                while left > 0:
                    b = self.rfile.read(min(left, 1 << 16))
                    if not b:
                        break
                    f.write(b)
                    left -= len(b)
            ok, msg = work(from_upload, tmp, name)
        else:
            try:
                body = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
            except ValueError:
                body = {}
            if path.path == "/api/root":
                action = str(body.get("action", ""))
                ok, msg, details = root_control(action, body.get("mount"))
                return self.send(200, json.dumps({"ok": ok, "msg": msg, "details": details}), "application/json")
            if path.path == "/api/url":
                ok, msg = work(from_url, str(body.get("url", "")).strip())
            elif path.path == "/api/remove":
                ok, msg = work(remove_app, str(body.get("id", "")))
            elif path.path == "/api/remove-all":
                ok, msg = work(remove_all_apps)
            elif path.path == "/api/legacy-remove":
                ok, msg = work(remove_legacy, str(body.get("id", "")), str(body.get("drive", "")),
                               str(body.get("kind", "")))
            elif path.path == "/api/rebuild":
                ok, msg = work(rebuild_app, str(body.get("id", "")))
            elif path.path == "/api/extra":
                ok, msg = extra_logging(str(body.get("id", "")), body.get("on", True) not in (False, 0, "0", "off", "false"))
            elif path.path == "/api/storage/runtime/install":
                ok, msg = work(install_runtime_to_usb, str(body.get("mount", "")))
            elif path.path == "/api/storage/use":
                ok, msg = work(claim_usb_drive, str(body.get("mount", "")))
            elif path.path == "/api/storage/move":
                ok, msg = work(storage_move, str(body.get("id", "")), str(body.get("to", "")))
            elif path.path == "/api/general":
                ok, msg = set_general(body.get("memguard") if body.get("memguard") in ("on", "off") else None)
            elif path.path == "/api/settings":
                ok, msg = set_settings(str(body.get("id", "")), body.get("dpad"),
                                       body.get("cursor") if isinstance(body.get("cursor"), bool) else None,
                                       body.get("hw") if isinstance(body.get("hw"), bool) else None,
                                       body.get("skia") if isinstance(body.get("skia"), bool) or body.get("skia") in ("off", "on", "gpu") else None,
                                       body.get("av") if body.get("av") in ("old", "new") else None,
                                       body.get("scroll") if body.get("scroll") in ("1", "3", "5") else None,
                                       body.get("root_sched") if body.get("root_sched") in ("system", "performance", "balanced", "eco", "adaptive") else None,
                                       body.get("background") if body.get("background") in ("close", "keep", "auto") else None,
                                       _timing_setting(body.get("timing")))
            elif path.path == "/api/profile":
                ok, msg = set_profile(str(body.get("id", "")), str(body.get("profile", "")))
            else:
                return self.send(404, json.dumps({"ok": False, "msg": "?"}), "application/json")
        self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    os.makedirs(WORK, exist_ok=True)
    for f in os.listdir(WORK):  # leftovers of a killed run
        try:
            os.remove(os.path.join(WORK, f))
        except OSError:
            pass
    write_general(read_general())  # the General settings' file for the apps' launchers: the defaults, or kept as set
    srv = Server(("0.0.0.0", PORT), H)
    url = "http://%s:%d" % (tv_ip(), PORT)
    # the TV window shows the QR code next to the address (written before run/url: a new address makes the window
    # load the code again). Both are best effort: with the flash full the page must still start.
    png = report.qr_png(url + "/", scale=7)
    for name, data in (("qr.png", png), ("url", (url + "\n").encode())):
        if not data:
            continue
        try:
            with open(os.path.join(RUN, name + ".tmp"), "wb") as f:
                f.write(data)
            os.replace(os.path.join(RUN, name + ".tmp"), os.path.join(RUN, name))
        except OSError as e:
            log(name, "not written:", e)
            try:
                os.remove(os.path.join(RUN, name + ".tmp"))
            except OSError:
                pass
    try:
        st = os.statvfs(RUN)
        if st.f_bavail * st.f_frsize < (20 << 20):
            status("the TV's app storage is almost full (%d MB free): remove an app" % (st.f_bavail * st.f_frsize >> 20))
    except OSError:
        pass
    # warn on the page if app data on USB can't be reached, instead of apps silently failing to start
    try:
        _rt_usb, _rt_target = runtime_on_usb()
        if _rt_usb and not runtime_available():
            status("the shared runtime is on the USB drive %s, which is not connected" % (_rt_target or "?"))
        else:
            for _a in installed():
                _on, _ok, _drv = _a["usb"]
                if _on and not _ok:
                    status("%s data is on the USB drive %s, which is not connected" % (_a["title"], _drv or "?"))
                elif _on and _ok and _a.get("usb_cache_bad"):
                    status("%s ART cache on USB holds empty files — move it back to internal storage" % _a["title"])
        # manager update (rule 2): a new runtime invalidates ART caches, so apps moved to USB under
        # an older runtime move home first — ART would otherwise recompile onto the drive and write
        # 0-byte cache files. The runtime each move was built against is in the app's run/usb-rt-identity.
        _ident = _rt_identity()
        if _ident:
            for _a in installed():
                _on, _ok, _drv = _a["usb"]
                if not (_on and _ok):
                    continue
                try:
                    _was = open(os.path.join(APPS, _a["id"], "run", "usb-rt-identity")).read().strip()
                except OSError:
                    continue
                if _was and _was != _ident:
                    _good, _msg = move_app_to_internal(_a["id"])
                    log("manager update: moved", _a["id"], "home:", _good, _msg)
                    if _good:
                        status("%s moved back to internal storage (the manager was updated)" % _a["title"])
    except Exception as e:
        log("usb startup check:", repr(e))
    pin()
    try:  # the long-lived cookie secret of earlier versions
        os.remove(os.path.join(RUN, "secret"))
    except OSError:
        pass
    # /tmp/atlnr/atl is shared in sticky /tmp. A removed manager can leave it pointing at a deleted rt, and
    # another uid can't unlink it. Repair it if we can, otherwise say so on the page (a TV restart clears /tmp).
    try:
        if os.path.islink("/tmp/atlnr/atl") and not os.path.exists("/tmp/atlnr/atl"):
            try:
                os.unlink("/tmp/atlnr/atl")
                log("/tmp/atlnr/atl was dangling (removed manager); link removed, the next app start recreates it")
            except OSError:
                status("the shared runtime link is stuck on a removed manager — restart the TV, then open ATL WebOS again")
    except OSError:
        pass
    # dev/remove deletes the app folder but leaves the process running. If our folder is gone, stop instead
    # of holding :8792 and serving deleted files.
    def _watch_self():
        while True:
            time.sleep(15)
            if not os.path.isdir(D):
                log("manager folder is gone (uninstalled) — stopping")
                os._exit(0)
    threading.Thread(target=_watch_self, daemon=True).start()
    if runtime_available():
        cleanup_helper_sync()  # uninstall cleanup: helper installed and armed with the current app list
        status("ready: %d apps installed" % len(installed()))
        threading.Thread(target=refresh_stale_caches, daemon=True).start()
        threading.Thread(target=tv_status_loop, daemon=True).start()  # the TV screen's lights; runs the GPU check first
    else:
        status("USB-first setup: copy the runtime bundle to a USB drive and install it from the Storage card")
    log("listening on", PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
