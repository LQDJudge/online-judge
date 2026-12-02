"""Trusted archive transport. Only regular files, directories and safe links."""

import os
import stat
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath

ROOT = Path("/workspaces")
MAX_BYTES = int(os.environ.get("AGENT_MAX_WORKSPACE_BYTES", 1024 * 1024 * 1024))
MAX_FILES = 50000


def export(root, stream):
    # Never let a user-selected export directory redirect privileged transport.
    # The caller also runs exports as the thread UID, so races cannot read peers.
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Workspace export root must be a real directory")
    total = count = 0
    with tarfile.open(fileobj=stream, mode="w|") as archive:
        for base, dirs, files in os.walk(root, followlinks=False):
            for name in sorted(dirs + files):
                path = Path(base) / name
                info = path.lstat()
                count += 1
                if count > MAX_FILES:
                    raise ValueError("Too many workspace files")
                item = tarfile.TarInfo(path.relative_to(root).as_posix())
                item.mode = stat.S_IMODE(info.st_mode) & 0o777
                item.mtime = info.st_mtime
                if stat.S_ISDIR(info.st_mode):
                    item.type = tarfile.DIRTYPE
                    archive.addfile(item)
                elif stat.S_ISLNK(info.st_mode):
                    # Cache may contain absolute links; archive only links inside it.
                    target = path.resolve()
                    if not target.is_relative_to(root.resolve()):
                        raise ValueError("Workspace symlink points outside thread")
                    item.type = tarfile.SYMTYPE
                    item.linkname = os.path.relpath(target, path.parent)
                    archive.addfile(item)
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > MAX_BYTES:
                        raise ValueError("Workspace exceeds backup budget")
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as source:
                        opened = os.fstat(source.fileno())
                        if (
                            not stat.S_ISREG(opened.st_mode)
                            or opened.st_ino != info.st_ino
                        ):
                            raise ValueError("Workspace file changed during backup")
                        item.size = opened.st_size
                        archive.addfile(item, source)
                else:
                    # Pipes and sockets are process state, not restorable files.
                    continue


def restore(root, stream, uid):
    total = count = 0
    links = []
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for item in archive:
            count += 1
            name = PurePosixPath(item.name)
            if (
                count > MAX_FILES
                or name.is_absolute()
                or ".." in name.parts
                or not name.parts
            ):
                raise ValueError("Invalid workspace archive path")
            path = root.joinpath(*name.parts)
            if not path.parent.resolve().is_relative_to(root.resolve()):
                raise ValueError("Archive escapes workspace")
            path.parent.mkdir(parents=True, exist_ok=True)
            if item.isdir():
                path.mkdir(exist_ok=True)
            elif item.isreg():
                total += item.size
                if total > MAX_BYTES or item.size < 0:
                    raise ValueError("Workspace archive exceeds backup budget")
                fd = os.open(
                    path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    item.mode & 0o777,
                )
                with os.fdopen(fd, "wb") as out, archive.extractfile(item) as source:
                    while chunk := source.read(65536):
                        out.write(chunk)
            elif item.issym():
                target = PurePosixPath(item.linkname)
                if target.is_absolute() or not (
                    path.parent / item.linkname
                ).resolve().is_relative_to(root.resolve()):
                    raise ValueError("Unsafe workspace symlink")
                links.append((path, item.linkname))
            else:
                raise ValueError("Unsupported workspace archive member")
            if not item.issym():
                path.chmod(item.mode & 0o777)
    # Delaying links prevents an archive from redirecting later writes.
    for path, target in links:
        if path.exists() or path.is_symlink():
            raise ValueError("Duplicate archive link")
        path.symlink_to(target)
    if uid is None:
        return
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            os.chown(Path(base) / name, uid, uid, follow_symlinks=False)
    os.chown(root, uid, uid)


if __name__ == "__main__":
    operation, goal = sys.argv[1:3]
    goal = int(goal)
    if goal <= 0 or goal > 1000000000:
        raise ValueError("Invalid thread ID")
    root = ROOT / ("t%d" % goal)
    if operation == "export":
        export(root, sys.stdout.buffer)
    elif operation == "export-import":
        export(root / "work/import-result", sys.stdout.buffer)
    elif operation == "restore":
        staging = ROOT / (".restore-t%d" % goal)
        shutil.rmtree(staging, ignore_errors=True)
        try:
            restore(staging, sys.stdin.buffer, 100000 + goal)
            if root.exists():
                raise ValueError("Refusing to overwrite an existing workspace")
            staging.rename(root)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    else:
        raise ValueError("Invalid archive operation")
