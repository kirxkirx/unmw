#!/usr/bin/env python3
"""Move regular archive files without publishing an incomplete copy."""

import ctypes
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


# GNU mv can fall back to copying directly to the public name on EXDEV.
# Ask Linux for a non-overwriting rename without that fallback.
_renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


def _try_rename(source, destination):
    if _renameat2 is not None:
        if _renameat2(_AT_FDCWD, os.fsencode(source), _AT_FDCWD, os.fsencode(destination),
                      _RENAME_NOREPLACE) == 0:
            return True
        error = ctypes.get_errno()
        if error == errno.EXDEV:
            return False
        if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise OSError(error, os.strerror(error), source, None, destination)

    # Older libc or a filesystem without RENAME_NOREPLACE. A hard link
    # still moves a regular file without copying its contents or clobbering.
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK):
            return False
        raise
    try:
        source.unlink()
    except OSError:
        if os.path.samestat(source.lstat(), destination.lstat()):
            destination.unlink()
        raise
    return True


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError as exc:
        # Some filesystems only support fsync on regular files.
        if exc.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
            raise
    finally:
        os.close(fd)


def move_file(source, destination):
    before = source.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise OSError(errno.EINVAL, "Expected a regular archive file", source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _try_rename(source, destination):
        return
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)

    # The temporary and final names share a directory, including when the
    # operator links that directory to another drive.
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=".archive-move-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "rb") as stream:
            subprocess.run(["cp", "--preserve=all", "--reflink=auto", "--", source, temporary], check=True)
            os.fsync(stream.fileno())  # delayed allocation can report ENOSPC here
            copied = os.fstat(stream.fileno())
        after = source.lstat()
        if (not os.path.samestat(before, after) or before.st_size != copied.st_size
                or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
            raise OSError(errno.EIO, "Source changed or archive copy is incomplete", source)
        subprocess.run(["mv", "-nT", "--", temporary, destination], check=True)
        if temporary.exists():  # older GNU mv -n silently skips an existing file
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)
        try:
            _sync_directory(destination.parent)
            source.unlink()
        except OSError:
            # Undo our publication so a retry can use the original.
            if os.path.samestat(source.lstat(), before) and os.path.samestat(destination.lstat(), copied):
                destination.unlink()
            raise
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    if len(sys.argv) != 3:
        sys.exit("Usage: archive_move_file.py SOURCE DESTINATION")
    try:
        move_file(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR moving {sys.argv[1]} to {sys.argv[2]}: {exc}", file=sys.stderr)
        sys.exit(2)
