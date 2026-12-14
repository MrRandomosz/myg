#!/usr/bin/env python3
"""Exercise opt-in low-memory reclaim policy with mocked process identities."""
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "manager" / "atl-root-agent.sh").read_text()


def function(name, next_name):
    start = SOURCE.index(name + "() {")
    end = SOURCE.index("\n" + next_name + "() {", start)
    return SOURCE[start:end]


def run_case(background_values, available, hidden_ids, profile="system", thermal=""):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        apps = root / "apps"
        state = root / "state"
        state.mkdir()
        ids = []
        for suffix, bg in background_values:
            app = apps / ("io.github.sarahahzub.webosatl.app." + suffix)
            (app / "run").mkdir(parents=True)
            (app / "run" / "settings.conf").write_text("BACKGROUND=" + bg + "\nROOT_SCHED=" + profile + "\n")
            ids.append(str(app))

        funcs = "\n".join([
            function("read_setting", "agent_running"),
            function("app_pid_for", "hidden_app"),
            function("hidden_app", "tune_pid"),
            function("tune_pid", "supervise_once"),
            function("supervise_once", "daemon"),
        ])
        shim_fn = function("shim_pid_for", "process_start_ticks")
        ticks_fn = function("process_start_ticks", "hidden_app")
        prelude = f'''\nAPPS_ROOT={apps!s}\nAPP_PREFIX=io.github.sarahahzub.webosatl.app.\nSTATE={state!s}\n'''
        overrides = f'''
memory_available_mb() {{ [ -n '{available}' ] || return 1; printf '%s' '{available}'; }}
thermal_max_millic() {{ [ -n '{thermal}' ] || return 1; printf '%s' '{thermal}'; }}
app_pid_for() {{ printf '%s' "$(basename "$1" | sed 's/.*app.//')"; }}
hidden_app() {{ case " $(printf '%s' '{' '.join(Path(x).name.split('.')[-1] for x in hidden_ids)}') " in *" $(basename "$1" | sed 's/.*app.//') "*) return 0 ;; *) return 1 ;; esac; }}
shim_pid_for() {{ printf '444'; }}
process_start_ticks() {{ printf '123'; }}
kill() {{
  if [ "$1" = -0 ]; then return 0; fi
  if [ "$1" = -TERM ]; then echo "TERM:$2"; return 0; fi
  return 1
}}
log_event() {{ echo "LOG:$*"; }}
tune_pid() {{ echo "TUNE:$1:$2"; }}
'''
        script = prelude + funcs.replace("memory_available_mb() {", "memory_available_mb() {", 1) + shim_fn + "\n" + ticks_fn + overrides + "\n" + "supervise_once\n"
        # Keep the shell test isolated: the production paths are replaced by temporary fixture paths.
        result = subprocess.run(["/bin/sh", "-c", script], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=5)
        if result.returncode:
            raise AssertionError(result.stdout)
        return result.stdout


def check(label, condition):
    print(("ok   " if condition else "FAIL ") + label)
    if not condition:
        raise SystemExit(1)


out = run_case([("hidden", "auto")], 40, ["hidden"])
check("below 96 MB, explicitly opted-in hidden app is gracefully reclaimed", "TERM:444" in out and "auto reclaim: requested graceful close" in out)
out = run_case([("hidden", "auto")], 160, ["hidden"])
check("above threshold, hidden app is retained and deprioritized", "TERM:444" not in out and "TUNE:hidden:6" in out)
out = run_case([("visible", "auto")], 20, [])
check("foreground app is never reclaimed", "TERM:444" not in out and "TUNE:visible:0" in out)
out = run_case([("a_keep", "keep"), ("z_auto", "auto")], 40, ["a_keep", "z_auto"])
check("Keep alive apps are not reclaimed and one Auto app is selected", out.count("TERM:") == 1 and "TUNE:a_keep:6" in out and "hidden io.github.webosatl.app.z_auto" not in out)
out = run_case([("hidden", "auto")], "", ["hidden"])
check("missing memory metric disables auto reclaim", "TERM:444" not in out)
out = run_case([("adaptive", "close")], 400, [], profile="adaptive", thermal="70000")
check("Adaptive gives a modest boost below 78 C", "TUNE:adaptive:-2" in out)
out = run_case([("adaptive", "close")], 400, [], profile="adaptive", thermal="80000")
check("Adaptive uses balanced priority at 78 to 85 C", "TUNE:adaptive:-1" in out)
out = run_case([("adaptive", "close")], 400, [], profile="adaptive", thermal="90000")
check("Adaptive uses Eco priority at or above 85 C", "TUNE:adaptive:3" in out)
out = run_case([("adaptive", "close")], 400, [], profile="adaptive", thermal="")
check("Adaptive defaults to balanced when no thermal sensor is usable", "TUNE:adaptive:-1" in out)
print("ALL OK")

# Verify the production PID lookup against real /proc entries: shared xdgshim executable plus the
# per-app Wayland socket must both match before a PID is accepted.
import shutil
import time
if shutil.which("gcc"):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        manager_bin = root / "manager" / "bin"
        manager_bin.mkdir(parents=True)
        exe = manager_bin / "xdgshim"
        source = root / "helper.c"
        source.write_text("#include <unistd.h>\nint main(void) { sleep(20); return 0; }\n")
        subprocess.check_call(["gcc", "-O2", "-o", str(exe), str(source)])
        app_id = "io.github.sarahahzub.webosatl.app.pidcheck"
        socket = "/tmp/xdg/wayland-" + app_id.replace(".", "-")
        proc = subprocess.Popen([str(exe), "-1", socket])
        try:
            app_dir = root / "apps" / app_id
            (app_dir / "run").mkdir(parents=True)
            (app_dir / "run" / "nr.log").write_text("window helper pid %d\n" % proc.pid)
            lookup = function("shim_pid_for", "process_start_ticks")
            cmd = "APP_ROOT=%s\n%s\nshim_pid_for \"$1\"" % (manager_bin.parent, lookup)
            found = subprocess.run(["/bin/sh", "-c", cmd, "test", str(app_dir)], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            check("shared xdgshim PID is accepted only for its matching app socket", found.returncode == 0 and found.stdout.strip() == str(proc.pid))
            wrong_app = root / "apps" / "io.github.sarahahzub.webosatl.app.other"
            (wrong_app / "run").mkdir(parents=True)
            (wrong_app / "run" / "nr.log").write_text("window helper pid %d\n" % proc.pid)
            wrong = subprocess.run(["/bin/sh", "-c", cmd, "test", str(wrong_app)], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            check("shared xdgshim PID is rejected for a different app socket", wrong.returncode != 0)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
print("ALL OK")
