#!/usr/bin/env python3
"""USB-first runtime bundle validation, safe extraction and atomic activation tests."""
import hashlib
import importlib.util
import io
import os
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MANAGER_DIR = ROOT / "manager"
sys.path.insert(0, str(MANAGER_DIR))
MODULE = MANAGER_DIR / "nrmgr.py"
spec = importlib.util.spec_from_file_location("atl_nrmgr_usb_test", MODULE)
nrmgr = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = nrmgr
spec.loader.exec_module(nrmgr)


def make_bundle(folder, extra=None):
    bundle = Path(folder) / nrmgr.USB_RUNTIME_BUNDLE
    entries = {
        "runtime/": ("dir", b"", 0o755),
        "runtime/AppRun": ("file", b"#!/bin/sh\nexit 0\n", 0o755),
        "runtime/IMAGE": ("file", b"test-runtime-image\n", 0o644),
        "runtime/atl/": ("dir", b"", 0o755),
        "runtime/atl/bin/": ("dir", b"", 0o755),
        "runtime/atl/bin/dex2oat-nr": ("file", b"fake-dex2oat", 0o755),
        "runtime/atl/sys/": ("dir", b"", 0o755),
        "runtime/atl/sys/lib/": ("dir", b"", 0o755),
        "runtime/atl/sys/lib/libc.so.6": ("file", b"fake-libc", 0o644),
    }
    if extra:
        entries.update(extra)
    with tarfile.open(bundle, "w:gz") as tf:
        for name, (kind, data, mode) in entries.items():
            item = tarfile.TarInfo(name)
            item.mode = mode
            if kind == "dir":
                item.type = tarfile.DIRTYPE
                tf.addfile(item)
            elif kind == "file":
                item.size = len(data)
                tf.addfile(item, io.BytesIO(data))
            elif kind == "symlink":
                item.type = tarfile.SYMTYPE
                item.linkname = data.decode()
                tf.addfile(item)
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    Path(str(bundle) + ".sha256").write_text(digest + "  " + bundle.name + "\n")
    return bundle


def check(label, condition):
    print(("ok   " if condition else "FAIL ") + label)
    if not condition:
        raise SystemExit(1)


with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    usb = root / "usb"
    pack = usb / nrmgr.USB_DIR
    pack.mkdir(parents=True)
    bundle = make_bundle(pack)
    with mock.patch.object(nrmgr, "_usb_free_mb", return_value=1024):
        ok, msg, total = nrmgr._runtime_archive_check(str(bundle), str(usb))
    check("valid bundle accepts normal tar directory entries with trailing slashes", ok and total > 0)

    staging = pack / ".stage"
    nrmgr._extract_runtime_archive(str(bundle), str(staging))
    check("safe extraction creates ART tree and executable AppRun", 
          (staging / "AppRun").is_file() and os.access(staging / "AppRun", os.X_OK) and
          (staging / "atl/bin/dex2oat-nr").is_file())

    bad = make_bundle(pack, {"runtime/../escape": ("file", b"bad", 0o644)})
    with mock.patch.object(nrmgr, "_usb_free_mb", return_value=1024):
        ok, msg, _ = nrmgr._runtime_archive_check(str(bad), str(usb))
    check("path traversal archive is rejected", not ok and "unsafe path" in msg)

    symlink = make_bundle(pack, {"runtime/unsafe-link": ("symlink", b"AppRun", 0o777)})
    with mock.patch.object(nrmgr, "_usb_free_mb", return_value=1024):
        ok, msg, _ = nrmgr._runtime_archive_check(str(symlink), str(usb))
    check("symlink archive is rejected for FAT/NTFS-safe extraction", not ok and "link" in msg)

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    usb = root / "tmp/usb/sda1/part1"
    pack = usb / nrmgr.USB_DIR
    pack.mkdir(parents=True)
    bundle = make_bundle(pack)
    manager = root / "manager"
    (manager / "bin").mkdir(parents=True)
    (manager / "bin/usb-exec-probe").write_bytes(b"probe")
    internal_rt = manager / "rt"
    (internal_rt / "atl").mkdir(parents=True)
    (internal_rt / "old-runtime-marker").write_text("old")
    drive_record = {"mount": str(usb), "usable": True}

    patches = [
        mock.patch.object(nrmgr, "D", str(manager)),
        mock.patch.object(nrmgr, "detect_usb_drives", return_value=[drive_record]),
        mock.patch.object(nrmgr, "claim_usb_drive", return_value=(True, "USB drive claimed")),
        mock.patch.object(nrmgr, "_usb_exec_test", return_value=(True, "exec works")),
        mock.patch.object(nrmgr, "_usb_free_mb", return_value=2048),
    ]
    entered = []
    try:
        for p in patches:
            p.start(); entered.append(p)
        ok, msg = nrmgr.install_runtime_to_usb(str(usb))
        rt_link = manager / "rt"
        ready = nrmgr.runtime_available()
        switched = rt_link.is_symlink() and os.path.realpath(rt_link) == str(pack / "runtime")
        old_removed = not (manager / "rt/old-runtime-marker").exists()
    finally:
        for p in reversed(entered): p.stop()
    check("runtime activation atomically switches manager rt/ to USB", ok and switched)
    check("activated USB runtime passes executable startup checks", ready)
    check("successful switch removes the old large internal runtime copy", old_removed)


# The per-app launcher wrapper must be packageable without embedding the large APK payload.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    apk = root / "tiny.apk"
    apk.write_bytes(b"fake-apk-for-package-layout-test")
    manager = root / "manager"
    manager.mkdir()
    app_root = root / "apps"
    app_root.mkdir()
    output = root / "wrapper.ipk"
    old_d, old_apps = nrmgr.D, nrmgr.APPS
    nrmgr.D, nrmgr.APPS = str(manager), str(app_root)
    try:
        with mock.patch.object(nrmgr, "jail_files", return_value=(None, "test")), \
             mock.patch.object(nrmgr.apkinfo, "native_libs_in_apk", return_value=""):
            nrmgr.build_ipk(nrmgr.PREFIX + "usb-package", "USB package", str(apk), b"icon", "org.test.app",
                            True, str(output), embed_apk=False)
        raw = output.read_bytes()
        pos = 8
        data_tar = None
        while pos + 60 <= len(raw):
            header = raw[pos:pos + 60]
            if header[58:60] != b"`\n":
                raise AssertionError("invalid ar header")
            name = header[:16].decode("ascii", "replace").strip()
            size = int(header[48:58].decode("ascii").strip())
            body = raw[pos + 60:pos + 60 + size]
            if name.startswith("data.tar.gz"):
                data_tar = body
                break
            pos += 60 + size + (size & 1)
        if data_tar is None:
            raise AssertionError("data.tar.gz member missing")
        with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r:gz") as tf:
            names = set(tf.getnames())
        check("USB-first per-app IPK omits the large app.apk payload", not any(n.endswith("/app.apk") for n in names))
        check("USB-first per-app IPK still contains the webOS launcher and metadata", 
              any(n.endswith("/appinfo.json") for n in names) and any(n.endswith("/bin/run.sh") for n in names))
    finally:
        nrmgr.D, nrmgr.APPS = old_d, old_apps

# The USB-only root action must use a fixed allowlisted argument, and reject malformed mount paths locally.
with tempfile.TemporaryDirectory() as td:
    manager = Path(td)
    (manager / "bin").mkdir()
    helper = manager / "bin/atl-root-agent.sh"
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)
    old_d = nrmgr.D
    nrmgr.D = str(manager)
    try:
        response = '{"stdoutString":"ATLROOT_OK=1\\nmessage=USB execution enabled\\n","stderrString":""}'
        with mock.patch.object(nrmgr, "lunapub", return_value=response) as luna:
            ok, msg, _ = nrmgr.root_control("usb-exec", "/tmp/usb/sda1/part1")
            command = luna.call_args.args[1]["command"]
        check("USB exec root action passes only the exact validated mount", ok and "/tmp/usb/sda1/part1" in command)
        with mock.patch.object(nrmgr, "lunapub") as luna:
            ok, msg, _ = nrmgr.root_control("usb-exec", "/tmp/usb/sda1/part1/../../root")
        check("USB exec root action rejects path traversal before privilege request", not ok and not luna.called)
    finally:
        nrmgr.D = old_d

print("ALL USB RUNTIME TESTS PASSED")
