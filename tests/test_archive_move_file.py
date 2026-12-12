import errno
import os
from pathlib import Path
import stat
import subprocess

import pytest

import archive_move_file as mover


def test_same_filesystem_fallback_preserves_inode_and_existing_files(tmp_path, monkeypatch):
    source = tmp_path / "source.fits"
    destination = tmp_path / "destination.fits"
    source.write_bytes(b"image")
    destination.write_bytes(b"existing")
    inode = source.stat().st_ino
    monkeypatch.setattr(mover, "_renameat2", None)
    with pytest.raises(FileExistsError):
        mover.move_file(source, destination)
    assert source.read_bytes() == b"image" and destination.read_bytes() == b"existing"

    destination.unlink()
    mover.move_file(source, destination)
    assert not source.exists() and destination.stat().st_ino == inode


@pytest.mark.parametrize("failure", ["copy", "file sync", "directory sync"])
def test_full_destination_keeps_source_and_allows_retry(tmp_path, monkeypatch, failure):
    source = tmp_path / "frame.fits"
    contents = b"complete image" * 1024
    source.write_bytes(contents)
    source.chmod(0o640)
    before = source.stat()
    destination = tmp_path / "archive" / source.name

    # Exercise the cross-device path even when CI provides just one filesystem.
    monkeypatch.setattr(mover, "_try_rename", lambda *_: False)
    with monkeypatch.context() as fault:
        if failure == "copy":
            def partial_copy(command, check):
                assert command[0] == "cp"
                Path(command[-1]).write_bytes(contents[:1024])
                raise subprocess.CalledProcessError(1, command)

            fault.setattr(subprocess, "run", partial_copy)
        else:
            fsync = os.fsync

            def full_on_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode) == (failure == "directory sync"):
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                fsync(fd)

            fault.setattr(os, "fsync", full_on_sync)

        with pytest.raises((OSError, subprocess.CalledProcessError)):
            mover.move_file(source, destination)

    assert source.read_bytes() == contents
    assert list(destination.parent.iterdir()) == []
    mover.move_file(source, destination)
    assert not source.exists() and destination.read_bytes() == contents
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640
    assert destination.stat().st_mtime_ns == before.st_mtime_ns


def test_destination_created_during_copy_is_preserved(tmp_path, monkeypatch):
    source = tmp_path / "frame.fits"
    source.write_bytes(b"original")
    destination = tmp_path / "archive" / source.name
    monkeypatch.setattr(mover, "_try_rename", lambda *_: False)
    actual_run = subprocess.run

    def run(command, check):
        if command[0] == "mv":
            destination.write_bytes(b"already present")
        return actual_run(command, check=check)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises((FileExistsError, subprocess.CalledProcessError)):
        mover.move_file(source, destination)

    assert source.read_bytes() == b"original"
    assert destination.read_bytes() == b"already present"
    assert list(destination.parent.iterdir()) == [destination]
