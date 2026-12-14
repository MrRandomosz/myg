#!/usr/bin/env python3
"""Tests for low-cost /proc, decoder-helper, memory-pressure and launch telemetry."""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "manager"))
import nrmgr  # noqa: E402


def check(label, condition):
    print(("ok   " if condition else "FAIL ") + label)
    if not condition:
        raise SystemExit(1)


def proc_stat(pid, utime, stime, nice=0):
    # Linux /proc/PID/stat, including a comm field that can contain spaces and ')'.
    return f"{pid} (ATL test ) worker) S 1 1 1 0 0 0 0 0 0 0 {utime} {stime} 0 0 0 {nice} 0 1 0 1 0 0\n"


with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    apps_root = root / "apps"
    proc_root = root / "proc"
    appid = nrmgr.PREFIX + "monitor-test"
    app_dir = apps_root / appid
    run_dir = app_dir / "run"
    bin_dir = app_dir / "bin"
    manager_dir = root / "manager"
    manager_bin = manager_dir / "bin"
    proc_main = proc_root / "4242"
    proc_vdec = proc_root / "4243"
    proc_shim = proc_root / "4244"
    run_dir.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    manager_bin.mkdir(parents=True)
    proc_main.mkdir(parents=True)
    proc_vdec.mkdir(parents=True)
    proc_shim.mkdir(parents=True)
    apk = app_dir / "app.apk"
    apk.write_bytes(b"apk")
    helper_exe = bin_dir / "run"
    helper_exe.write_bytes(b"helper")
    shim_exe = manager_bin / "xdgshim"
    shim_exe.write_bytes(b"window helper")
    (run_dir / "nr.log").write_text(
        "123.4 ATL pid 4242 (kernel test)\n"
        "123.5 window helper pid 4244\n"
        "123.6 hardware video helper pid 4243\n"
        "startup benchmark: launch begin uptime=99.50\n"
        "startup benchmark: wayland socket ready ms=120.0\n"
        "startup benchmark: ATL process spawned ms=240.0\n"
    )
    (run_dir / "settings.conf").write_text("TIMING=1\n")
    (run_dir / "window.shown").write_text("shown 100.42\n")
    (run_dir / "vdec.log").write_text(
        "[123.0] atlvdec: OPEN codec=h264 1920x1080 fps 29.970 transfer 0 primaries 0 matrix 0 (protocol 2)\n"
        "[133.0] atlvdec: pacing: 300 feeds, gap avg 33.4 max 49.0 ms, 0 gaps > 50 ms; due-time early avg 2.0 max 4.0 ms, 0 late > 10 ms, 0 without due\n"
    )

    # Main ART/ATL process identity is checked against the exact app APK.
    (proc_main / "cmdline").write_bytes(("/test/android-translation-layer\0" + str(apk) + "\0").encode())
    (proc_main / "status").write_text(
        "Name:\tatl\nState:\tS (sleeping)\nVmSize:\t512000 kB\nVmRSS:\t102400 kB\nThreads:\t10\n"
    )
    (proc_main / "stat").write_text(proc_stat(4242, 100, 50, 0))

    # Decoder helper is accepted only when its executable belongs to this app's bin/run.
    (proc_vdec / "cmdline").write_bytes((str(helper_exe) + "\0/tmp/xdg/atlvdec-monitor\0").encode())
    (proc_vdec / "exe").symlink_to(helper_exe)
    (proc_vdec / "status").write_text(
        "Name:\tatlvdec\nState:\tS (sleeping)\nVmSize:\t64000 kB\nVmRSS:\t20480 kB\nThreads:\t3\n"
    )
    (proc_vdec / "stat").write_text(proc_stat(4243, 10, 5, 0))

    # xdgshim is the window helper. It is counted separately from the ATL app and decoder.
    (proc_shim / "cmdline").write_bytes((str(shim_exe) + "\0-1\0/tmp/xdg/socket\0").encode())
    (proc_shim / "exe").symlink_to(shim_exe)
    (proc_shim / "status").write_text(
        "Name:	xdgshim\nState:	S (sleeping)\nVmSize:	32000 kB\nVmRSS:	12288 kB\nThreads:	2\n"
    )
    (proc_shim / "stat").write_text(proc_stat(4244, 4, 2, 0))

    (proc_root / "stat").write_text("cpu 100 0 100 700 0 0 0 0\n")
    (proc_root / "meminfo").write_text(
        "MemTotal:       2048000 kB\nMemAvailable:    512000 kB\nSwapTotal:       262144 kB\nSwapFree:        131072 kB\n"
    )
    pressure_dir = proc_root / "pressure"
    pressure_dir.mkdir()
    (pressure_dir / "memory").write_text(
        "some avg10=1.25 avg60=0.75 avg300=0.40 total=123456\n"
        "full avg10=0.20 avg60=0.10 avg300=0.05 total=1234\n"
    )

    nrmgr.APPS = str(apps_root)
    nrmgr.D = str(manager_dir)
    nrmgr._perf_cpu_prev.clear()
    nrmgr._perf_pid_prev.clear()
    apps = [{"id": appid, "title": "Monitor test", "timing": True}]
    first = nrmgr.performance_status(apps, str(proc_root))
    app = first["running_apps"][0]
    check("RAM totals parsed", first["memory"]["total_mb"] == 2000 and first["memory"]["used_percent"] == 75.0)
    check("swap usage parsed", first["memory"]["swap_used_mb"] == 128)
    check("memory PSI parsed", first["memory_pressure"]["available"] and first["memory_pressure"]["some_avg10"] == 1.25)
    check("main ATL process identified", first["running_count"] == 1 and app["running"] is True)
    check("main-process RSS parsed", app["rss_mb"] == 100.0)
    check("window and decoder helper RSS included", app["helper_rss_mb"] == 32.0 and app["process_rss_mb"] == 132.0)
    check("main and both helper thread counts summed", app["total_threads"] == 15 and app["helper_process_count"] == 2)
    check("first-focus launch latency calculated", app["first_focus_ms"] == 920.0)
    check("launcher phases parsed", app["launch_phases_ms"]["wayland_socket_ready"] == 120.0)
    check("hardware-video codec and frame pacing parsed", app["video"]["codec"] == "h264" and app["video"]["avg_frame_gap_ms"] == 33.4)
    check("first CPU sample is marked as warming up", first["cpu_percent"] is None)

    (proc_root / "stat").write_text("cpu 150 0 100 750 0 0 0 0\n")
    (proc_main / "stat").write_text(proc_stat(4242, 120, 55, -2))
    (proc_vdec / "stat").write_text(proc_stat(4243, 15, 8, 0))
    (proc_shim / "stat").write_text(proc_stat(4244, 6, 3, 0))
    second = nrmgr.performance_status(apps, str(proc_root))
    check("CPU usage calculated from two samples", second["cpu_percent"] == 50.0)
    check("main process nice value captured", second["running_apps"][0]["nice"] == -2)

    (proc_main / "cmdline").write_bytes(b"/test/other-app.apk\0")
    third = nrmgr.performance_status(apps, str(proc_root))
    check("stale/reused PID is not attributed to this app", third["running_count"] == 0)

    # No PSI file is a supported state on older kernels, not a false 0% reading.
    (pressure_dir / "memory").unlink()
    check("missing PSI stays unknown", nrmgr._memory_pressure(str(proc_root))["available"] is False)

print("ALL OK")
