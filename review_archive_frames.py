#!/usr/bin/env python3
"""Review archive frames in pgfv and apply the site geometry cuts."""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
import csv
from datetime import datetime
import fcntl
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import tty
from typing import NamedTuple

from archive_move_file import move_file
from nmw_coord_lib import read_config_vars


MIN_ELEVATION_DEG = 15.0
MIN_MOON_SEPARATION_DEG = 30.0
MAX_MOON_BRIGHTENING_MAG = 0.75
MAX_SUN_ALT_DEG = -18.0
FRAME_GLOB = "wcs_fd_*"
FRAME_EXTENSIONS = (".fits", ".fit", ".fts", ".fits.fz", ".fit.fz", ".fts.fz")
FOLLOWUP_REASONS = {"reviewed_bad_mate", "nearby_bad_uploads", "review_companion"}
PAIR_CAMERAS = {"QHY600M-TTU1", "QHY600M-TTU2"}
SESSION = ".review_session"


class ArchiveError(Exception):
    pass


class Geometry(NamedTuple):
    verdict: str
    reason: str
    details: str


MISSING_GEOMETRY = Geometry("REVIEW", "missing_geometry", "measurements unavailable")
AWAITING_MEASUREMENT = Geometry("REVIEW", "awaiting_measurement", "stellar measurements required")


def geometry(row):
    cuts = (
        ("center_alt", -90, 90, MIN_ELEVATION_DEG, "low_elevation", "minimum"),
        ("moon_separation", 0, 180, MIN_MOON_SEPARATION_DEG, "moon_separation", "minimum"),
        ("moon_sky_brightening", 0, math.inf, MAX_MOON_BRIGHTENING_MAG, "moon", "maximum"),
        ("sun_alt", -90, 90, MAX_SUN_ALT_DEG, "twilight", "maximum"),
    )
    missing = []
    for key, low, high, limit, reason, direction in cuts:
        raw = row.get(key, "")
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if not math.isfinite(value) or not low <= value <= high:
            missing.append(key)
        elif (direction == "minimum" and value < limit) or (direction == "maximum" and value > limit):
            return Geometry("REJECT", reason, f"{key}={raw} {direction}={limit:g}")
    if missing:
        return Geometry("REVIEW", "missing_geometry", "missing=" + ",".join(missing))
    return Geometry("KEEP", "", "")


def filename_component(value):
    return bool(value) and value not in (".", "..") and not re.search(r"[/\s]", value)


def measurement_result(row):
    if not row:
        return MISSING_GEOMETRY
    result = geometry(row)
    if result.verdict == "KEEP" and row.get("status") not in ("OK", "NO_ZEROPOINT_STARS"):
        return AWAITING_MEASUREMENT
    return result


def measurement_rows(quality):
    path = quality / "measurements.txt"
    latest = {}
    if path.exists():
        with path.open() as stream:
            for line in stream:
                fields = line.split(None, 2)
                if len(fields) >= 2 and fields[1].startswith("frame="):
                    name = fields[1][6:]
                else:
                    name = next((f[6:] for f in line.split() if f.startswith("frame=")), "")
                if filename_component(name):
                    latest[name] = line
    for line in latest.values():
        yield dict(item.split("=", 1) for item in line.split() if "=" in item)


def read_measurements(quality):
    measurements = {}
    for row in measurement_rows(quality):
        img_dir = row.get("img_dir", "")
        measurements[row["frame"]] = (img_dir if filename_component(img_dir) else "", measurement_result(row))
    return measurements


class MeasurementIndex:
    """A reviewer can leave pgfv open while the archive owner refreshes the cache."""

    def __init__(self, quality):
        self.path = quality / "measurements.txt"
        self.signature = None
        self.frames = {}

    def get(self, frame):
        try:
            stat = self.path.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            signature = None
        if signature != self.signature:
            self.frames = read_measurements(self.path.parent)
            self.signature = signature
        return measured_frame(self.frames, frame)


def measured_frame(measurements, frame):
    return measurements.get(frame, ("", MISSING_GEOMETRY))


def read_labels(quality):
    labels = {}
    path = quality / "labels.txt"
    if path.exists():
        with path.open() as stream:
            for line in stream:
                columns = line.rstrip("\n").split("\t")
                if len(columns) >= 2 and columns[1] in ("good", "bad", "none"):
                    labels[columns[0]] = columns[1]
    return labels


def timestamp():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def record_label(stream, labels, frame, label):
    if labels.get(frame, "none") == label:
        return
    # Under the archive lock, a short append on a full disk can be rolled
    # back before another decision or frame move uses this ledger.
    fd = stream.fileno()
    end = os.fstat(fd).st_size
    row = f"{frame}\t{label}\t{timestamp()}\n".encode(stream.encoding)
    try:
        while row:
            written = os.write(fd, row)
            if not written:
                raise OSError(f"Could not append a label to {stream.name}")
            row = row[written:]
        os.fsync(fd)
    except OSError:
        os.ftruncate(fd, end)
        raise
    labels[frame] = label


@contextmanager
def archive_lock(quality, inherited_fd=None, *, wait=False):
    path = quality / ".archive_frame_quality.lock"
    if inherited_fd is not None:
        if not os.path.samestat(path.stat(), os.fstat(inherited_fd)):
            raise ArchiveError("Inherited lock does not match the archive lock file")
        fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        return
    with path.open("r" if path.exists() else "a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArchiveError("Archive is busy. Retry after the current operation finishes.") from exc
        yield


def is_frame(path):
    return is_frame_name(path.name) and path.is_file() and not path.is_symlink()


def is_frame_name(name):
    return filename_component(name) and name.startswith("wcs_fd_") and name.endswith(FRAME_EXTENSIONS)


def move_frame(source, destination):
    if not is_frame(source):
        raise ArchiveError(f"Frame is missing or no longer a regular file: {source}")
    if source == destination:
        return
    if os.path.lexists(destination):
        raise ArchiveError(f"Destination already exists: {destination}")
    move_file(source, destination)


def quality_paths(quality, pattern):
    for bucket in ("review", "rejected"):
        yield from (quality / bucket).glob(pattern)


def sorted_frames(quality, label):
    return sorted(path for path in quality_paths(quality, f"*/{label}/{FRAME_GLOB}") if is_frame(path))


def effective_labels(quality):
    labels = read_labels(quality)
    staged = {}
    for label in ("good", "bad"):
        for path in sorted_frames(quality, label):
            if path.name in staged:
                raise ArchiveError(f"Multiple visually sorted copies of {path.name}")
            staged[path.name] = label
    labels.update(staged)
    return labels


def import_labels(quality, directory):
    if (directory / "key.tsv").is_file():
        command = [sys.executable, Path(__file__).with_name("archive_quality_sample.py"),
                   "labels", "--sample", directory]
        output = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE).stdout
        decisions = [line.split("\t") for line in output.splitlines()]
    else:
        if not any((directory / label).is_dir() for label in ("good", "bad")):
            raise ArchiveError(f"No sample or visual label folders in {directory}")
        decisions = [(path.name, label) for label in ("good", "bad")
                     for path in sorted((directory / label).glob(FRAME_GLOB))
                     if is_frame_name(path.name) and path.is_file()]
    if len({row[0] for row in decisions}) != len(decisions):
        raise ArchiveError(f"Duplicate sample labels in {directory}")
    labels = read_labels(quality)
    source = str(directory.resolve())
    latest = {}
    provenance = quality / "label_sources.tsv"
    if provenance.exists():
        with provenance.open(newline="") as stream:
            for row in csv.reader(stream, delimiter="\t"):
                if len(row) == 5 and row[4] == source:
                    latest[row[1]] = row[3]
    with (quality / "labels.txt").open("a") as ledger, provenance.open("a", newline="") as sources:
        history = csv.writer(sources, delimiter="\t", lineterminator="\n")
        for frame, label in decisions:
            if label not in ("good", "bad") or not is_frame_name(frame):
                raise ArchiveError(f"Invalid sample decision for {frame}")
            if latest.get(frame) != label:
                previous = labels.get(frame, "none")
                record_label(ledger, labels, frame, label)
                history.writerow((timestamp(), frame, previous, label, source))
    print(f"Read {len(decisions)} sample decisions from {directory}")


def merge_pending(quality):
    """Publish complete measurements together. A retried FITS replaces its old row."""
    pending = sorted((quality / "pending").glob("*.afq"))
    if not pending:
        return
    replacements = {}
    for path in pending:
        line = path.read_text()
        row = dict(field.split("=", 1) for field in line.split() if "=" in field)
        name = path.name[:-4]
        if (line.count("\n") != 1 or not line.endswith("\n") or row.get("frame") != name
                or not is_frame_name(name) or not filename_component(row.get("img_dir", ""))
                or row.get("status") not in ("OK", "NO_ZEROPOINT_STARS", "GEOMETRY_ONLY")
                or not row.get("camera")):
            raise ArchiveError(f"Incomplete pending measurement in {path}")
        replacements[name] = line
    path = quality / "measurements.txt"
    with tempfile.NamedTemporaryFile(mode="w", dir=quality, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            with path.open() as previous:
                for line in previous:
                    # The cache starts with img_dir= and frame=, including its legacy format.
                    fields = line.split(None, 2)
                    if len(fields) < 2 or fields[1].removeprefix("frame=") not in replacements:
                        stream.write(line)
            stream.writelines(replacements.values())
            stream.flush()
            os.fsync(stream.fileno())
            shutil.copystat(path, temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    for item in pending:
        item.unlink()
        for suffix in (".afq.err", ".afq.tmp"):
            item.with_suffix(suffix).unlink(missing_ok=True)


def quarantine_path(quality, frame, result):
    bucket = "rejected" if result.verdict == "REJECT" else "review"
    return quality / bucket / result.reason / frame


def apply_labels(archive, quality, execute):
    measurements = read_measurements(quality)
    labels = read_labels(quality)
    count = Counter()
    with (quality / "labels.txt").open("a", buffering=1) as stream:
        for source in sorted_frames(quality, "good"):
            img_dir, result = measured_frame(measurements, source.name)
            if not img_dir:
                raise ArchiveError(f"Original upload unknown for {source}. Visual decision remains staged.")
            destination = (
                archive / img_dir / source.name if result.verdict == "KEEP"
                else quarantine_path(quality, source.name, result)
            )
            if execute:
                if os.path.lexists(destination):
                    raise ArchiveError(f"Destination already exists: {destination}. Left {source} in staging.")
                record_label(stream, labels, source.name, "good")
                move_frame(source, destination)
                count[result.verdict] += 1
            else:
                print(f"would move (sorted as good): {source} -> {destination}")
        for source in sorted_frames(quality, "bad"):
            record_label(stream, labels, source.name, "bad")
    if count:
        print(
            f"Processed visually good frames. Returned {count['KEEP']}, "
            f"rejected by geometry {count['REJECT']}, missing geometry {count['REVIEW']}."
        )


def apply_geometry(archive, quality, execute):
    """Recheck archived visual selections and any good labels still in staging."""
    measurements = read_measurements(quality)
    labels = read_labels(quality)
    archived = (p for p in archive.glob(f"*/{FRAME_GLOB}") if labels.get(p.name) == "good" and is_frame(p))
    reviewed = sorted(archived) + sorted_frames(quality, "good")
    count = Counter()
    moves = []
    for source in reviewed:
        img_dir, result = measured_frame(measurements, source.name)
        if source.parent.parent == archive and source.parent.name != img_dir:
            result = MISSING_GEOMETRY
        count[result.reason or "passes"] += 1
        if result.verdict == "REJECT":
            moves.append((source, quarantine_path(quality, source.name, result), result))
    print(f"Visually good frames checked: {len(reviewed)}. Geometry rejects: {len(moves)}.")
    for reason, number in sorted(count.items()):
        print(f"  {reason}: {number}")
    if not execute or not moves:
        return

    destinations = set()
    for _, destination, _ in moves:
        key = destination.resolve()
        if key in destinations or os.path.lexists(destination):
            raise ArchiveError(f"Geometry move conflicts with a destination: {destination}")
        destinations.add(key)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest = quality / f"geometry_moves_{stamp}.tsv"
    print(f"Recording geometry moves in {manifest}", flush=True)
    with manifest.open("x", newline="", buffering=1) as stream, (quality / "labels.txt").open("a", buffering=1) as ledger:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(("time", "frame", "from", "to", "verdict", "reason", "details"))
        for source, destination, result in moves:
            record_label(ledger, labels, source.name, "good")
            move_frame(source, destination)
            writer.writerow((timestamp(), source.name, source.parent, destination.parent, *result))
    print(f"Moved {len(moves)} frames into geometry rejection folders.")


def frame_location(archive, quality, frame):
    if not is_frame_name(frame):
        raise ArchiveError("Pass the exact wcs_fd_ FITS basename")
    # Filter literal basenames so a filename can never change the glob being searched.
    paths = list(archive.glob(f"*/{FRAME_GLOB}"))
    paths.extend(quality_paths(quality, f"*/{FRAME_GLOB}"))
    for label in ("good", "bad"):
        paths.extend(quality_paths(quality, f"*/{label}/{FRAME_GLOB}"))
    matches = [path for path in paths if path.name == frame and is_frame(path)]
    if len(matches) != 1:
        raise ArchiveError(f"Expected one copy of {frame} in the archive or review folders, found {len(matches)}")
    return matches[0]


def stage_destination(archive, quality, source, label, index=None):
    if source.parent.parent == quality / "review" and source.parent.name.startswith("img_"):
        raise ArchiveError("This upload is awaiting its first quality verdict")
    if label == "good":
        img_dir, result = (index or MeasurementIndex(quality)).get(source.name)
        if result.verdict == "KEEP" and not img_dir:
            result = MISSING_GEOMETRY
        if result.verdict != "KEEP":
            print(f"Visual label good. {result.reason}: {result.details}.")
            return quarantine_path(quality, source.name, result)
        if source.parent.parent == archive:
            return source
    if source.parent.parent == archive:
        folder = quality / "rejected" / "sorted_as_bad"
    elif source.parent.name in ("good", "bad"):
        folder = source.parent.parent
    else:
        folder = source.parent
    return folder / label / source.name


def open_review_journal(quality):
    path = quality / "review_actions.tsv"
    if not path.exists():
        with path.open("x"):
            pass
        # The reviewer and archive owner both need to append decisions. The
        # directory's default ACL already gives the reviewer access when the
        # archive owner creates the file.
        owner = quality.stat().st_uid
        if owner != os.geteuid():
            try:
                subprocess.run(["setfacl", "-m", f"u:{owner}:rw", "--", path], check=True)
            except (OSError, subprocess.CalledProcessError):
                path.unlink()
                raise
    return path.open("a", newline="", buffering=1)


def change_decision(quality, action, source, destination, label):
    labels = read_labels(quality)
    previous = labels.get(source.name, "none")
    if source == destination and label == previous and action != "undo":
        print(f"{source.name} is already labeled {label} at {destination.parent}")
        return
    ledger_path = quality / "labels.txt"
    with open_review_journal(quality) as journal, ledger_path.open("a", buffering=1) as ledger:
        move_frame(source, destination)
        try:
            record_label(ledger, labels, source.name, label)
            csv.writer(journal, delimiter="\t", lineterminator="\n").writerow(
                (timestamp(), action, source.name, source, destination, previous, label)
            )
        except OSError:
            move_frame(destination, source)
            record_label(ledger, labels, source.name, previous)
            raise
    print(f"{source.name} -> {destination.parent} (visual label {label})")


def undo_decision(archive, quality, frame):
    history = defaultdict(list)
    journal = quality / "review_actions.tsv"
    if journal.exists():
        with journal.open(newline="") as stream:
            for index, row in enumerate(csv.reader(stream, delimiter="\t")):
                if len(row) != 7:
                    raise ArchiveError(f"Incomplete review journal row {index + 1} in {journal}")
                _, action, name, original, destination, previous, label = row
                if action == "undo":
                    if not history[name]:
                        raise ArchiveError(f"No matching decision for undo on row {index + 1} in {journal}")
                    history[name].pop()
                else:
                    history[name].append((index, name, Path(original), Path(destination), previous, label))
    actions = history[frame] if frame else [stack[-1] for stack in history.values() if stack]
    if not actions:
        raise ArchiveError("No review action to undo. Use relabel FRAME good|bad for an earlier decision.")
    _, name, original, destination, previous, label = max(actions)
    current = frame_location(archive, quality, name)
    if read_labels(quality).get(name, "none") != label:
        raise ArchiveError(f"{name} has been relabeled since the decision. Use relabel {name} good|bad.")
    if current != destination:
        img_dir, result = measured_frame(read_measurements(quality), name)
        applied = archive / img_dir / name if result.verdict == "KEEP" else quarantine_path(quality, name, result)
        if destination.parent.name != "good" or current != applied:
            raise ArchiveError(f"{name} has moved since the decision. Use relabel {name} good|bad.")
    if original.parent.parent == archive or original.parent.name == "good":
        _, result = measured_frame(read_measurements(quality), name)
        if result.verdict != "KEEP":
            raise ArchiveError(f"Cannot restore {name} to a good folder: {result.reason}, {result.details}")
    change_decision(quality, "undo", current, original, previous)


def configured_pgfv():
    config_dir = Path(__file__).resolve().parent
    config = config_dir / "local_config.sh"
    vast_dir = read_config_vars("VAST_REFERENCE_COPY", config_dir=config_dir)["VAST_REFERENCE_COPY"]
    if not vast_dir:
        raise ArchiveError(f"Cannot read VAST_REFERENCE_COPY from {config}. Set it there or pass --viewer.")
    viewer = config_dir / vast_dir / "pgfv"
    if not viewer.is_file() or not os.access(viewer, os.X_OK):
        raise ArchiveError(f"Cannot execute {viewer}. Check VAST_REFERENCE_COPY in {config} or pass --viewer.")
    return viewer


def review_context(archive, quality):
    reports = sorted(quality.glob("verdicts_*.tsv"))
    if not reports:
        return {}, {}
    details = {}
    with reports[-1].open(newline="") as stream:
        for row in csv.reader(stream, delimiter="\t"):
            if len(row) >= 7:
                details[row[0]] = dict(item.split("=", 1) for item in row[6].split() if "=" in item)
    paths = {p.name: p for p in archive.glob(f"*/{FRAME_GLOB}") if is_frame(p)}
    for pattern in (f"*/{FRAME_GLOB}", f"*/good/{FRAME_GLOB}", f"*/bad/{FRAME_GLOB}"):
        paths.update((p.name, p) for p in quality_paths(quality, pattern) if is_frame(p))
    return details, paths


def pending_images(quality, reason=None, review_pass="all"):
    if reason and not re.fullmatch(r"[a-z_]+", reason):
        raise ArchiveError("Pass a review folder name such as sky_structure")
    pending = quality / "review"
    images = []
    for path in pending.glob(f"{reason or '*'}/{FRAME_GLOB}"):
        bucket = path.parent.name
        if bucket.startswith("img_") or bucket in ("missing_geometry", "awaiting_measurement"):
            continue
        if review_pass == "primary" and bucket in FOLLOWUP_REASONS:
            continue
        if review_pass == "followup" and bucket not in FOLLOWUP_REASONS:
            continue
        if is_frame(path):
            images.append(path)
    images.sort(key=lambda p: (p.parent.name in FOLLOWUP_REASONS, p))
    return images


def review(archive, quality, viewer, reason, with_context=False, review_pass="all"):
    pending = quality / "review"
    images = pending_images(quality, reason, review_pass)
    index = MeasurementIndex(quality)
    details, paths = review_context(archive, quality) if with_context else ({}, {})
    print(f"{len(images)} pending frames. In pgfv, X or right-click accepts and Q rejects this image only.", flush=True)
    if images and viewer is None:
        viewer = configured_pgfv()
    for image in images:
        if not is_frame(image):
            continue
        before = image.stat()
        context = details.get(image.name, {})
        for key in ("clear_reference", "review_evidence"):
            for name in context.get(key, "").split(","):
                reference = paths.get(name)
                if reference and is_frame(reference):
                    print(f"Comparison ({key}) {name}. X or Q closes it.", flush=True)
                    status = subprocess.run([viewer, "--", reference]).returncode
                    if status not in (0, 150):
                        raise ArchiveError(f"Comparison viewer exited with code {status}")
        print(f"Viewing {image.relative_to(pending)}", flush=True)
        status = subprocess.run([viewer, "--", image]).returncode
        if status not in (0, 150):
            raise ArchiveError(f"pgfv exited with code {status}. The frame remains pending.")
        label = "good" if status == 0 else "bad"
        with archive_lock(quality):
            if not is_frame(image) or not os.path.samestat(before, image.stat()):
                raise ArchiveError(f"Frame changed while pgfv was open: {image}")
            destination = stage_destination(archive, quality, image, label, index)
            change_decision(quality, "review", image, destination, label)


def finish_files(destination, accepted, rejected, *, show_progress=False):
    """Publish regular FITS files directly at the archive root before deleting any rejects."""
    def progress(action, done, total):
        if not show_progress or not total:
            return
        if sys.stdout.isatty():
            print(f"\r{action}  {done}/{total}", end="\n" if done == total else "", flush=True)
        elif done == 0:
            print(f"{action} ({total} total)...", flush=True)

    if not destination.is_dir() or not os.access(destination, os.W_OK | os.X_OK):
        raise ArchiveError(f"Archive unavailable or not writable: {destination}")
    seen = set()
    for path in accepted + rejected:
        if not is_frame(path) or path.name in seen or path.parent.is_symlink():
            raise ArchiveError(f"Missing, unsafe or duplicate FITS file: {path}")
        if os.path.lexists(destination / path.name):
            raise ArchiveError(f"Archive name already exists: {destination / path.name}")
        seen.add(path.name)
    progress("Archiving accepted images", 0, len(accepted))
    for number, path in enumerate(accepted, 1):
        move_frame(path, destination / path.name)
        progress("Archiving accepted images", number, len(accepted))
    progress("Permanently deleting rejected images", 0, len(rejected))
    for number, path in enumerate(rejected, 1):
        if not is_frame(path):
            raise ArchiveError(f"Reject changed before removal: {path}")
        path.unlink()
        progress("Permanently deleting rejected images", number, len(rejected))
    print(f"Archived {len(accepted)} FITS files. Permanently deleted {len(rejected)} rejects.", flush=True)


def session_votes(quality, start):
    """Replay just this session's clicks. Finished files disappear from the staging folders."""
    votes = {}
    with (quality / "review_actions.tsv").open(newline="") as journal:
        if not 0 <= start <= os.fstat(journal.fileno()).st_size:
            raise ArchiveError("Review journal was truncated during the session")
        journal.seek(start)
        for _, action, name, original, target, _, label in csv.reader(journal, delimiter="\t"):
            if action == "undo":
                votes.pop(name, None)
                continue
            source = Path(original)
            if (action != "review" or not is_frame_name(name) or label not in ("good", "bad")
                    or source.name != name or source.parent.parent != quality / "review"
                    or not filename_component(source.parent.name) or source.parent.name.startswith("img_")
                    or source.parent.is_symlink() or Path(target) != source.parent / label / name):
                raise ArchiveError(f"Unexpected review entry for {name}. Check review_actions.tsv.")
            votes[name] = Path(target)
    return [p for p in votes.values() if os.path.lexists(p)]


def menu_key():
    if not sys.stdin.isatty():
        return sys.stdin.read(1).upper()
    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        return sys.stdin.read(1).upper()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, settings)


def review_session(archive, quality, destination, viewer):
    marker = quality / SESSION
    with archive_lock(quality, wait=True):
        if marker.exists():
            start = int(marker.read_text())
            votes = session_votes(quality, start)
        else:
            with open_review_journal(quality) as journal:
                start = journal.tell()
            votes = []
        eligible = {r["frame"] for r in measurement_rows(quality)
                    if r.get("camera") in PAIR_CAMERAS and measurement_result(r).verdict == "KEEP"}
        images = [p for p in pending_images(quality) if p.name in eligible]
        if not images and not votes:
            marker.unlink(missing_ok=True)
            print("No TTU images awaiting visual review.")
            return
        if not marker.exists():
            marker.write_text(str(start))
    print(f"{len(images)} pending. {len(votes)} decisions saved. X/right-click accepts, Q rejects.")
    print("Ctrl+C in this terminal opens Undo / Resume / Finish.", flush=True)
    index = MeasurementIndex(quality)
    images.reverse()
    paused = bool(votes)
    while True:
        if paused or not images:
            good = [p for p in votes if p.parent.name == "good"]
            bad = [p for p in votes if p.parent.name == "bad"]
            if votes:
                print(f"Last decision   {votes[-1].parent.name.upper()}   {votes[-1].name}")
            print(f"{len(images)} pending. Finish will archive {len(good)} and permanently delete {len(bad)}.")
            print("[U] Undo last    [R] Resume    [F] Finish", flush=True)
            key = menu_key()
            if not key:
                print("Session saved. Run review_images to resume.")
                return
            if key == "F":
                print("F received. Waiting for access to the archive...", flush=True)
                with archive_lock(quality, wait=True):
                    print("Checking saved decisions and FITS files...", flush=True)
                    labels = read_labels(quality)
                    if (votes != session_votes(quality, start)
                            or any(labels.get(p.name) != p.parent.name for p in votes)
                            or any(index.get(p.name)[1].verdict != "KEEP" for p in good)):
                        raise ArchiveError("Decisions or measurements changed. Check staged files before finishing.")
                    finish_files(destination, good, bad, show_progress=True)
                    marker.unlink()
                return
            if key == "U" and votes:
                last = votes[-1]
                with archive_lock(quality, wait=True):
                    undo_decision(archive, quality, last.name)
                images.append(last.parent.parent / last.name)
                votes.pop()
            elif key != "R" or not images:
                continue
            paused = False
        image = images[-1]
        before = image.stat()
        print(f"Viewing {image.name}  ({len(images)} left)", flush=True)
        try:
            status = subprocess.run([viewer, "--", image]).returncode
        except KeyboardInterrupt:
            status = -signal.SIGINT
        if status not in (0, 150):
            if status not in (-signal.SIGINT, 130):
                print(f"pgfv exited with code {status}. The image remains pending.", file=sys.stderr)
            paused = True
            continue
        label = "good" if status == 0 else "bad"
        with archive_lock(quality, wait=True):
            if not is_frame(image) or not os.path.samestat(before, image.stat()):
                raise ArchiveError(f"Frame changed while pgfv was open: {image}")
            target = stage_destination(archive, quality, image, label, index)
            if target != image.parent / label / image.name:
                raise ArchiveError(f"Geometry changed for {image}. Left pending.")
            change_decision(quality, "review", image, target, label)
        votes.append(target)
        images.pop()
        print("Ctrl+C in terminal for Undo / Resume / Finish.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sun-limit", action="version", version=str(MAX_SUN_ALT_DEG), help=argparse.SUPPRESS)
    parser.add_argument("--workdir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    session = commands.add_parser("session", help="review individual TTU frames and finish in the terminal")
    session.add_argument("--archive", type=Path, required=True)
    session.add_argument("--viewer", required=True)
    view = commands.add_parser("review", help="open pending REVIEW frames in pgfv")
    view.add_argument("reason", nargs="?")
    view.add_argument("--viewer", help="pgfv executable (default: VAST_REFERENCE_COPY/pgfv from local_config.sh)")
    view.add_argument("--with-context", action="store_true", help="open available comparison frames before the target")
    view.add_argument("--pass", dest="review_pass", choices=("all", "primary", "followup"), default="all")
    commands.add_parser("undo", help="undo the most recent review decision").add_argument("frame", nargs="?")
    relabel = commands.add_parser("relabel", help="change a frame's visual label by exact FITS basename")
    relabel.add_argument("frame")
    relabel.add_argument("label", choices=("good", "bad"))
    for command, help_text in (
        ("apply-labels", "record staged decisions and return eligible good frames"),
        ("geometry", "recheck the elevation, Sun and Moon cuts on visually good frames"),
    ):
        operation = commands.add_parser(command, help=help_text)
        operation.add_argument("--execute", action="store_true")
    commands.choices["apply-labels"].add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    commands.add_parser("geometry-index").add_argument("--measurements-output", type=Path)
    commands.add_parser("verify-measurements").add_argument("attempted", type=Path)
    commands.add_parser("effective-labels")
    commands.add_parser("merge-pending").add_argument("--lock-fd", type=int, required=True)
    importer = commands.add_parser("import-labels")
    importer.add_argument("directory", type=Path)
    importer.add_argument("--lock-fd", type=int, required=True)
    args = parser.parse_args()
    workdir = args.workdir.resolve()
    archive = workdir / "good_wcs_fd_images"
    quality = workdir / "frame_quality"
    if not quality.is_dir():
        raise ArchiveError(f"Expected frame_quality under {workdir}")

    if args.command == "session":
        with (quality / ".review.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ArchiveError("Another observer is reviewing images.") from exc
            review_session(archive, quality, args.archive.resolve(), args.viewer)
    elif (quality / SESSION).exists() and args.command in ("review", "relabel", "undo", "apply-labels", "geometry", "import-labels"):
        raise ArchiveError("A review session is open. Use review_images to resume or finish it.")
    elif args.command == "geometry-index":
        with args.measurements_output.open("w") if args.measurements_output else nullcontext() as output:
            for row in measurement_rows(quality):
                print(row["frame"], *measurement_result(row), sep="\t")
                if output is not None:
                    print(" ".join(f"{key}={value}" for key, value in row.items()), file=output)
    elif args.command == "verify-measurements":
        measurements = read_measurements(quality)
        incomplete = []
        with args.attempted.open() as paths:
            for path in paths:
                name = Path(path.rstrip("\n")).name
                if measured_frame(measurements, name)[1].verdict == "REVIEW":
                    incomplete.append(name)
        if incomplete:
            raise ArchiveError(f"{len(incomplete)} incomplete measurements will be retried. First: {incomplete[0]}")
    elif args.command == "review":
        undo = shlex.join(["python3", __file__, "--workdir", str(workdir), "undo"])
        hint = f"To undo the last decision, run\n  {undo}"
        print(f"Ctrl+C in the terminal stops review. {hint}", flush=True)
        try:
            review(archive, quality, args.viewer, args.reason, args.with_context, args.review_pass)
        except KeyboardInterrupt:
            print(f"\nReview stopped. {hint}")
            raise
    elif args.command == "effective-labels":
        for name, label in effective_labels(quality).items():
            print(name, label, sep="\t")
    else:
        preview = args.command == "geometry" and not args.execute
        with nullcontext() if preview else archive_lock(quality, getattr(args, "lock_fd", None)):
            if args.command == "undo":
                undo_decision(archive, quality, args.frame)
            elif args.command == "relabel":
                source = frame_location(archive, quality, args.frame)
                destination = stage_destination(archive, quality, source, args.label)
                change_decision(quality, "relabel", source, destination, args.label)
            elif args.command == "apply-labels":
                apply_labels(archive, quality, args.execute)
            elif args.command == "merge-pending":
                merge_pending(quality)
            elif args.command == "import-labels":
                import_labels(quality, args.directory)
            else:
                apply_geometry(archive, quality, args.execute)


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    try:
        main()
    except (ArchiveError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
