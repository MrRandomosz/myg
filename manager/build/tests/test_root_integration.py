#!/usr/bin/env python3
"""Root Edition bridge tests. No real TV or Homebrew Channel service is contacted."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "manager"))
import nrmgr  # noqa: E402


def check(label, condition):
    print(("ok   " if condition else "FAIL ") + label)
    if not condition:
        raise SystemExit(1)

with tempfile.TemporaryDirectory() as td:
    nrmgr.D = td
    helper = Path(td) / "bin" / "atl-root-agent.sh"
    helper.parent.mkdir()
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)

    check("unapproved root actions are rejected before Luna calls", nrmgr.root_control("; rm -rf /")[0] is False)

    payload = {"stdoutString": "ATLROOT_OK=1\nmessage=available\navailable=1\nagent=running\n", "stderrString": ""}
    output = json.dumps(payload)
    with patch.object(nrmgr, "lunapub", return_value=output) as luna:
        ok, message, details = nrmgr.root_control("status")
        check("Homebrew Channel response is parsed", ok and message == "available")
        check("root status keys are exposed", details.get("available") == "1" and details.get("agent") == "running")
        args = luna.call_args
        request = args.args[1]
        check("root helper path is passed as a fixed shell-quoted argument", "atl-root-agent.sh status" in request["command"])

    with patch.object(nrmgr, "lunapub", return_value=json.dumps({"stdoutString": "ATLROOT_OK=0\nmessage=not rooted\n"})):
        ok, message, details = nrmgr.root_control("install")
        check("missing root privilege is reported as a failed operation", not ok and message == "not rooted")

# A positive helper marker cannot override an explicit Homebrew Channel service failure.
with tempfile.TemporaryDirectory() as td:
    nrmgr.D = td
    helper = Path(td) / "bin" / "atl-root-agent.sh"
    helper.parent.mkdir()
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)
    payload = {"returnValue": False, "stdoutString": "ATLROOT_OK=1\nmessage=stale output\n"}
    with patch.object(nrmgr, "lunapub", return_value=json.dumps(payload)):
        ok, _, _ = nrmgr.root_control("status")
        check("explicit Homebrew Channel failure is never treated as success", not ok)


# Disabling or uninstalling Root Edition must not leave launchers configured to retain apps without a supervisor.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    nrmgr.D = str(root)
    nrmgr.APPS = str(root / "apps")
    appid = nrmgr.PREFIX + "auto-reset-test"
    run_dir = Path(nrmgr.APPS) / appid / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "settings.conf").write_text("BACKGROUND=auto\nROOT_SCHED=adaptive\n")
    helper = root / "bin" / "atl-root-agent.sh"
    helper.parent.mkdir()
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)
    payload = {"stdoutString": "ATLROOT_OK=1\nmessage=disabled\nagent=stopped\n", "stderrString": ""}
    with patch.object(nrmgr, "lunapub", return_value=json.dumps(payload)):
        ok, message, _ = nrmgr.root_control("disable")
    check("disabling Root Edition resets Auto retention to Close", ok and nrmgr.read_settings(appid).get("BACKGROUND") == "close" and "reset to Close" in message)

# Existing app launchers from 0.2.224 are migrated atomically on the manager's normal refresh pass.
with tempfile.TemporaryDirectory() as td:
    nrmgr.APPS = td
    appid = nrmgr.PREFIX + "launcher-migration-test"
    launcher = Path(td) / appid / "bin" / "run.sh"
    launcher.parent.mkdir(parents=True)
    old = (nrmgr.ROOT_STARTUP_RUN[0] + nrmgr.ROOT_SHIM_PID_RUN[0] +
           nrmgr.ROOT_WAYLAND_RUN[0] + nrmgr.ROOT_ATL_PID_RUN[0] +
           nrmgr.ROOT_TIMING_RUN[0] + b"# runtime body\n" +
           nrmgr.ROOT_BACKGROUND_RUN[0] + b"\n" + nrmgr.ROOT_SESSION_RUN[0])
    launcher.write_bytes(old)
    launcher.chmod(0o755)
    check("v0.2.224 launcher timing/background migration is applied", nrmgr.upgrade_launcher_root(appid))
    upgraded = launcher.read_bytes()
    check("existing launcher now reads startup timing", b"TIMING=$(cv TIMING)" in upgraded)
    check("existing launcher now supports Keep alive and Auto retention", b"keep|auto) SHENV=\"$SHENV XDGSHIM_HOME_CLOSE=0\"" in upgraded)
    check("each launch gets a fresh shim log session marker", b'ATL shim session start $(date +%s)' in upgraded)
    check("window helper PID is recorded for safe process monitoring", b'window helper pid $SHIM' in upgraded)
    check("launch phases are measured from real uptime markers", b'startup benchmark: ATL process spawned ms=' in upgraded)
    check("launcher executable permission is preserved", launcher.stat().st_mode & 0o111 != 0)
    check("migration is idempotent", not nrmgr.upgrade_launcher_root(appid))


# Hidden-app detection must ignore stale events from prior launches and account for log rotation.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    app_dir = root / "app"
    run_dir = app_dir / "run"
    run_dir.mkdir(parents=True)
    source = (ROOT / "manager" / "atl-root-agent.sh").read_text()
    start = source.index("hidden_app() {")
    end = source.index("\ntune_pid() {", start)
    fn = source[start:end]
    function_file = root / "hidden-app-functions.sh"
    function_file.write_text(fn + "\n")
    shim = run_dir / "shim.log"
    shim.write_text("ATL shim session start 1\nwindow minimized\nATL shim session start 2\n")

    def is_hidden():
        result = subprocess.run(["/bin/sh", "-c", '. "$1"; hidden_app "$2"', "test", str(function_file), str(app_dir)])
        return result.returncode == 0

    check("new visible launch is not marked hidden by a stale prior minimize", not is_hidden())
    shim.write_text(shim.read_text() + "window minimized\n")
    check("current session minimize event marks app hidden", is_hidden())
    shim.write_text(shim.read_text() + "window shown again\n")
    check("current session restore event clears hidden state", not is_hidden())
    previous = Path(str(shim) + ".1")
    previous.write_text("ATL shim session start 3\nwindow minimized\n")
    shim.write_text("ATL shim session start 4\nwindow minimized\n")
    check("rotated and current logs are read in chronological order", is_hidden())
    shim.write_text(shim.read_text() + "window shown again\n")
    check("show event in current rotated session restores foreground priority", not is_hidden())

# Exercise the shell agent with isolated paths and a mocked root identity. No TV paths are touched.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    apps = root / "apps"
    manager = apps / "io.github.sarahahzub.webosatl"
    helper_dir = manager / "bin"
    helper_dir.mkdir(parents=True)
    state = root / "state"
    init = root / "init.d"
    script = helper_dir / "atl-root-agent.sh"
    source = (ROOT / "manager" / "atl-root-agent.sh").read_text()
    source = source.replace("STATE=/var/lib/webosbrew/atl-webos-enhanced", "STATE=" + str(state))
    source = source.replace("INIT=/var/lib/webosbrew/init.d", "INIT=" + str(init))
    source = source.replace("/var/lib/webosbrew/atl-webos-enhanced/atl-root-agent.sh", str(state / "atl-root-agent.sh"))
    script.write_text(source)
    script.chmod(0o755)
    fakebin = root / "fakebin"
    fakebin.mkdir()
    fake_id = fakebin / "id"
    fake_id.write_text("#!/bin/sh\n[ \"$1\" = -u ] && { echo 0; exit 0; }\nexit 0\n")
    fake_id.chmod(0o755)
    fake_chown = fakebin / "chown"
    fake_chown.write_text("#!/bin/sh\nexit 0\n")
    fake_chown.chmod(0o755)
    env = dict(os.environ, PATH=str(fakebin) + ":/usr/bin:/bin")

    def agent_action(action):
        return subprocess.run(["/bin/sh", str(script), action], env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12)

    installed = agent_action("install")
    hook = init / "50-atl-webos-enhanced"
    persistent = state / "atl-root-agent.sh"
    check("root install creates a private persistent helper", persistent.is_file() and persistent.stat().st_mode & 0o777 == 0o700)
    check("root install writes an executable regular run-parts hook", hook.is_file() and bool(hook.stat().st_mode & 0o111) and not hook.is_symlink())
    check("root state log is written with a last-event entry", (state / "agent.log").is_file() and "root startup hook installed" in (state / "agent.log").read_text())
    check("boot hook dispatches to the persistent helper", str(persistent) in hook.read_text())
    check("root install records the Android apps directory", (state / "apps-root").read_text().strip() == str(apps))
    check("persistent helper records the manager binary directory for PID verification", (state / "manager-root").read_text().strip() == str(manager))
    check("root supervisor starts from the persistent helper", "ATLROOT_OK=1" in installed.stdout and "agent did not start" not in installed.stdout)

    status = agent_action("status")
    check("root status reports the installed hook", "hook=installed" in status.stdout)
    check("root status reports the running supervisor", "agent=running" in status.stdout)
    check("root status exposes the last event", "last_event=" in status.stdout)

    disabled = agent_action("disable")
    check("disable removes only the ATL run-parts hook", not hook.exists() and "ATLROOT_OK=1" in disabled.stdout)
    time.sleep(0.2)
    removed = agent_action("uninstall")
    check("uninstall removes the persistent ATL state", not state.exists() and "ATLROOT_OK=1" in removed.stdout)

# An unrelated startup hook at ATL's reserved filename is never overwritten.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    apps = root / "apps"
    manager = apps / "io.github.sarahahzub.webosatl"
    helper_dir = manager / "bin"
    helper_dir.mkdir(parents=True)
    state = root / "state"
    init = root / "init.d"
    init.mkdir()
    hook = init / "50-atl-webos-enhanced"
    hook.write_text("#!/bin/sh\necho foreign\n")
    script = helper_dir / "atl-root-agent.sh"
    source = (ROOT / "manager" / "atl-root-agent.sh").read_text()
    source = source.replace("STATE=/var/lib/webosbrew/atl-webos-enhanced", "STATE=" + str(state))
    source = source.replace("INIT=/var/lib/webosbrew/init.d", "INIT=" + str(init))
    source = source.replace("/var/lib/webosbrew/atl-webos-enhanced/atl-root-agent.sh", str(state / "atl-root-agent.sh"))
    script.write_text(source)
    script.chmod(0o755)
    fakebin = root / "fakebin"
    fakebin.mkdir()
    (fakebin / "id").write_text("#!/bin/sh\n[ \"$1\" = -u ] && { echo 0; exit 0; }\nexit 0\n")
    (fakebin / "id").chmod(0o755)
    (fakebin / "chown").write_text("#!/bin/sh\nexit 0\n")
    (fakebin / "chown").chmod(0o755)
    env = dict(os.environ, PATH=str(fakebin) + ":/usr/bin:/bin")
    result = subprocess.run(["/bin/sh", str(script), "install"], env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12)
    check("foreign boot hook is not overwritten", hook.read_text() == "#!/bin/sh\necho foreign\n" and "refusing to replace it" in result.stdout)

print("ALL OK")
