#!/usr/bin/env python3
"""Tests for per-app remote settings. Run: python3 manager/build/tests/test_remote_settings.py"""
import sys
import tempfile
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
    nrmgr.APPS = td
    appid = nrmgr.PREFIX + "remote-test"
    run_dir = Path(td) / appid / "run"
    run_dir.mkdir(parents=True)

    ok, message = nrmgr.set_settings(appid, dpad="mouse", scroll="5")
    check("valid scroll step saves", ok and message.startswith("saved:"))
    saved = nrmgr.read_settings(appid)
    check("large scroll step persists", saved.get("DPADSCROLL") == "5")

    ok, _ = nrmgr.set_settings(appid, root_sched="performance", background="keep", timing=False)
    saved = nrmgr.read_settings(appid)
    check("Root Edition scheduler profile persists", ok and saved.get("ROOT_SCHED") == "performance")
    ok, _ = nrmgr.set_settings(appid, root_sched="adaptive")
    saved = dict(line.rstrip("\n").split("=", 1) for line in (Path(td) / appid / "run" / "settings.conf").read_text().splitlines() if "=" in line)
    check("thermal-aware Adaptive scheduler profile persists", ok and saved.get("ROOT_SCHED") == "adaptive")
    check("background retention setting persists", saved.get("BACKGROUND") == "keep")
    check("startup timing can be disabled", saved.get("TIMING") == "0")

    with patch.object(nrmgr, "root_control", return_value=(True, "running", {"agent": "running"})):
        ok, _ = nrmgr.set_settings(appid, background="auto")
    check("Auto reclaim can be saved only with an active Root Edition supervisor", ok and nrmgr.read_settings(appid).get("BACKGROUND") == "auto")
    with patch.object(nrmgr, "root_control", return_value=(True, "stopped", {"agent": "stopped"})):
        ok, message = nrmgr.set_settings(appid, background="auto")
    check("Auto reclaim is rejected when its supervisor is stopped", not ok and "supervisor" in message and nrmgr.read_settings(appid).get("BACKGROUND") == "auto")
    ok, _ = nrmgr.set_settings(appid, background="keep")

    ok, _ = nrmgr.set_settings(appid, root_sched="invalid", background="invalid", timing="on")
    saved = nrmgr.read_settings(appid)
    check("unsupported root settings are ignored", saved.get("ROOT_SCHED") == "adaptive" and saved.get("BACKGROUND") == "keep")
    check("startup timing can be re-enabled", saved.get("TIMING") == "1")
    ok, _ = nrmgr.set_settings(appid, timing="off")
    check("startup timing toggle accepts the UI off value", ok and nrmgr.read_settings(appid).get("TIMING") == "0")
    ok, _ = nrmgr.set_settings(appid, timing="on")
    check("startup timing toggle accepts the UI on value", ok and nrmgr.read_settings(appid).get("TIMING") == "1")
    check("startup timing API normalizes on/off and rejects unknown values",
          nrmgr._timing_setting("off") == "0" and nrmgr._timing_setting("on") == "1" and nrmgr._timing_setting("maybe") is None)

    ok, _ = nrmgr.set_settings(appid, scroll="999")
    saved = nrmgr.read_settings(appid)
    check("invalid scroll step is ignored", ok and saved.get("DPADSCROLL") == "5")

    ok, _ = nrmgr.set_settings(appid, scroll="1")
    saved = nrmgr.read_settings(appid)
    check("small scroll step remains selectable", ok and saved.get("DPADSCROLL") == "1")

    check("untrusted app IDs are rejected", nrmgr.set_settings("../escape", scroll="3")[0] is False)

# Performance profiles use only settings already understood by the launcher/runtime.
with tempfile.TemporaryDirectory() as td:
    nrmgr.APPS = td
    appid = nrmgr.PREFIX + "profile-test"
    run_dir = Path(td) / appid / "run"
    run_dir.mkdir(parents=True)

    ok, _ = nrmgr.set_profile(appid, "phone")
    saved = nrmgr.read_settings(appid)
    check("phone profile saves", ok and saved.get("PROFILE") == "phone")
    check("phone profile enables pointer navigation", saved.get("DPAD") == "mouse" and saved.get("SOFTCURSOR") == "1")
    check("phone profile retains GPU drawing and hardware video", saved.get("SKIA") == "gpu" and saved.get("HWDEC") == "1")

    ok, _ = nrmgr.set_profile(appid, "compat")
    saved = nrmgr.read_settings(appid)
    check("compatibility profile selects standard drawing and old A/V", ok and saved.get("SKIA") == "0" and saved.get("ENV_ATL_AV_MODE") == "A")
    check("compatibility profile preserves movement choice", saved.get("DPAD") == "mouse")

    ok, _ = nrmgr.set_settings(appid, dpad="keys")
    saved = nrmgr.read_settings(appid)
    check("manual profile override is marked Custom", ok and saved.get("PROFILE") == "custom")

    ok, _ = nrmgr.set_profile(appid, "not-a-profile")
    check("unknown profiles are rejected", ok is False)

print("ALL OK")
