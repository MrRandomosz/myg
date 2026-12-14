#!/usr/bin/env python3
"""Tests for USB-first manager bootstrap archive safety and external symlink layout."""
import importlib.util
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "manager" / "run"
FLATTENER = ROOT / "flatten-tree.py"


def check(label, ok):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        raise SystemExit(1)


spec = importlib.util.spec_from_file_location("atl_flatten_tree", FLATTENER)
flatten = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flatten)

with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "tree"
    (root / "real" / "nested").mkdir(parents=True)
    (root / "real" / "nested" / "data.txt").write_text("external bundle test\n")
    (root / "dir-alias").symlink_to("real", target_is_directory=True)
    (root / "file-alias").symlink_to("real/nested/data.txt")
    flatten.flatten(str(root))
    all_flat = all(not p.is_symlink() for p in root.rglob("*"))
    copy_ok = (root / "dir-alias/nested/data.txt").read_text() == "external bundle test\n"
    copy_ok &= (root / "file-alias").read_text() == "external bundle test\n"
    check("USB manager bundle flattener expands file and directory symlinks", all_flat and copy_ok)

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    tree = root / "tree"
    tree.mkdir()
    outside = root / "outside"
    outside.write_text("do not copy")
    (tree / "escape").symlink_to(outside)
    try:
        flatten.flatten(str(tree))
        escaped = False
    except SystemExit:
        escaped = True
    check("USB bundle flattener rejects links that escape the bundle", escaped)

# The same archive-list rules used by run.sh: only manager/ paths and ordinary files/directories.
path_filter = r'''awk 'BEGIN {ok=1; count=0} {count++; if (substr($0,1,8)!="manager/" || substr($0,1,1)=="/") ok=0; n=split($0,p,"/"); for(i=1;i<=n;i++) if(p[i]==".."||p[i]==".") ok=0} END {if(!count||!ok)exit 1}' '''
type_filter = r'''awk 'substr($0,1,1)!="d" && substr($0,1,1)!="-" {bad=1} END {exit bad}' '''

def write_tar(path, entries):
    with tarfile.open(path, "w:gz") as tf:
        for name, kind, value in entries:
            item = tarfile.TarInfo(name)
            if kind == "dir":
                item.type = tarfile.DIRTYPE
                item.mode = 0o755
                tf.addfile(item)
            elif kind == "file":
                data = value
                item.size = len(data)
                item.mode = 0o755 if name.endswith("python3") else 0o644
                tf.addfile(item, io.BytesIO(data))
            elif kind == "symlink":
                item.type = tarfile.SYMTYPE
                item.linkname = value
                tf.addfile(item)

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    good = root / "manager-good.tar.gz"
    write_tar(good, [("manager/", "dir", b""), ("manager/bin/", "dir", b""),
                     ("manager/bin/nrmgr.py", "file", b"# manager\n")])
    names = subprocess.run(["tar", "-tzf", str(good)], capture_output=True, text=True, check=True).stdout
    listing = subprocess.run("printf %s " + repr(names) + " | " + path_filter,
                             shell=True, capture_output=True).returncode == 0
    types = subprocess.run("tar -tvzf " + repr(str(good)) + " | " + type_filter,
                           shell=True, capture_output=True).returncode == 0
    check("manager bootstrap accepts a normal flattened archive", listing and types)

    bad_path = root / "manager-bad-path.tar.gz"
    write_tar(bad_path, [("manager/", "dir", b""), ("manager/../../outside", "file", b"bad")])
    names = subprocess.run(["tar", "-tzf", str(bad_path)], capture_output=True, text=True, check=True).stdout
    listing = subprocess.run("printf %s " + repr(names) + " | " + path_filter,
                             shell=True, capture_output=True).returncode == 0
    check("manager bootstrap rejects archive traversal", not listing)

    bad_link = root / "manager-bad-link.tar.gz"
    write_tar(bad_link, [("manager/", "dir", b""), ("manager/bin/", "dir", b""),
                         ("manager/bin/link", "symlink", "../../outside")])
    types = subprocess.run("tar -tvzf " + repr(str(bad_link)) + " | " + type_filter,
                           shell=True, capture_output=True).returncode == 0
    check("manager bootstrap rejects links and special tar entries", not types)

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    internal = root / "internal" / "bin"
    external = root / "usb" / "manager" / "bin"
    internal.mkdir(parents=True)
    external.mkdir(parents=True)
    target = external / "nrmgr.py"
    target.write_text("import os; print(os.path.abspath(__file__))\n")
    alias = internal / "nrmgr.py"
    alias.symlink_to(target)
    result = subprocess.run([shutil.which("python3") or "python3", str(alias)],
                            capture_output=True, text=True, check=True)
    check("Python resolves manager root from the internal D/bin symlink path", result.stdout.strip() == str(alias))

source = SOURCE.read_text()
required = ["atl-manager32.tar.gz", "manager_bootstrap()", "manager_links", "sha256sum -c",
            "USB manager bundle missing", "MANAGER_MOUNT"]
check("bootstrap source contains manager archive validation, extraction and relinking", all(x in source for x in required))

builder = (ROOT / "build.sh").read_text()
check("USB-first builder packages Python and manager code separately", "atl-manager32.tar.gz" in builder and "MB=$W/manager" in builder)

print("ALL USB BOOTSTRAP TESTS PASSED")
