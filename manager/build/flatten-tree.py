#!/usr/bin/env python3
"""Flatten a runtime tree to regular files/directories for FAT32/exFAT/NTFS USB storage."""
import os
import shutil
import stat
import sys
import tempfile


def inside(root, path):
    try:
        return os.path.commonpath((root, path)) == root
    except ValueError:
        return False


def copy_directory(source, destination, root, ancestors):
    real = os.path.realpath(source)
    if not inside(root, real):
        raise SystemExit("directory link escapes bundle tree: %s" % source)
    if real in ancestors:
        raise SystemExit("directory link cycle detected: %s" % source)
    os.makedirs(destination, mode=0o755)
    branch = ancestors | {real}
    for entry in sorted(os.scandir(real), key=lambda e: e.name):
        src = entry.path
        dst = os.path.join(destination, entry.name)
        resolved = os.path.realpath(src) if entry.is_symlink() else src
        if entry.is_symlink():
            if not inside(root, resolved) or not os.path.exists(resolved):
                raise SystemExit("broken or escaping symlink: %s -> %s" % (src, resolved))
            if os.path.isdir(resolved):
                copy_directory(resolved, dst, root, branch)
            elif os.path.isfile(resolved):
                shutil.copy2(resolved, dst)
            else:
                raise SystemExit("unsupported symlink target: %s" % src)
        elif entry.is_dir(follow_symlinks=False):
            copy_directory(src, dst, root, branch)
        elif entry.is_file(follow_symlinks=False):
            shutil.copy2(src, dst)
        else:
            raise SystemExit("unsupported filesystem entry: %s" % src)


def flatten(root):
    root = os.path.realpath(root)
    for base, dirs, files in os.walk(root, topdown=True, followlinks=False):
        for name in list(dirs) + files:
            path = os.path.join(base, name)
            if not os.path.islink(path):
                continue
            target = os.path.realpath(path)
            if not inside(root, target) or not os.path.exists(target):
                raise SystemExit("broken or escaping symlink: %s -> %s" % (path, target))
            if os.path.isdir(target):
                tmp = path + ".atl-flatten-%d" % os.getpid()
                if os.path.lexists(tmp):
                    if os.path.isdir(tmp) and not os.path.islink(tmp):
                        shutil.rmtree(tmp)
                    else:
                        os.unlink(tmp)
                copy_directory(target, tmp, root, {os.path.realpath(base)})
                os.unlink(path)
                os.replace(tmp, path)
            elif os.path.isfile(target):
                fd, tmp = tempfile.mkstemp(prefix=".atl-flatten-", dir=base)
                os.close(fd)
                try:
                    shutil.copy2(target, tmp)
                    os.replace(tmp, path)
                finally:
                    try:
                        os.unlink(tmp)
                    except FileNotFoundError:
                        pass
            else:
                raise SystemExit("unsupported symlink target: %s" % path)
    count = total = 0
    for base, dirs, files in os.walk(root, topdown=True, followlinks=False):
        for name in list(dirs) + files:
            path = os.path.join(base, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise SystemExit("bundle contains an unsupported filesystem entry: %s" % path)
            count += 1
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    if count > 150000 or total > (1 << 30):
        raise SystemExit("flattened bundle exceeds installer limits: %d entries, %d bytes" % (count, total))
    print("flattened bundle: %d entries, %.1f MiB" % (count, total / 1048576.0))
    return count, total


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: flatten-tree.py <tree>")
    flatten(sys.argv[1])
