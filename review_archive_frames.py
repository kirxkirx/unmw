#!/usr/bin/env python3
"""Review FITS frames and apply the archive's elevation and Moon policy."""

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
import subprocess
import sys
from typing import NamedTuple


MIN_ELEVATION_DEG = 15.0
MIN_MOON_SEPARATION_DEG = 30.0
MAX_MOON_BRIGHTENING_MAG = 0.75
FRAME_GLOB = "wcs_fd_*.fits"


class ArchiveError(Exception):
    pass


class Geometry(NamedTuple):
    verdict: str
    reason: str
    details: str


MISSING_GEOMETRY = Geometry("REVIEW", "missing_geometry", "measurements unavailable")


def geometry(row):
    cuts = (
        ("center_alt", -90, 90, MIN_ELEVATION_DEG, "low_elevation", "minimum"),
        ("moon_separation", 0, 180, MIN_MOON_SEPARATION_DEG, "moon_separation", "minimum"),
        ("moon_sky_brightening", 0, math.inf, MAX_MOON_BRIGHTENING_MAG, "moon", "maximum"),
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


def read_measurements(quality):
    measurements = {}
    path = quality / "measurements.txt"
    if path.exists():
        with path.open() as stream:
            for line in stream:
                row = dict(item.split("=", 1) for item in line.split() if "=" in item)
                frame = row.get("frame", "")
                if filename_component(frame) and frame not in measurements:
                    img_dir = row.get("img_dir", "")
                    measurements[frame] = (img_dir if filename_component(img_dir) else "", geometry(row))
    return measurements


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
    if labels.get(frame, "none") != label:
        stream.write(f"{frame}\t{label}\t{timestamp()}\n")
        stream.flush()
        labels[frame] = label


@contextmanager
def archive_lock(quality, inherited_fd=None):
    path = quality / ".archive_frame_quality.lock"
    if inherited_fd is not None:
        if not os.path.samestat(path.stat(), os.fstat(inherited_fd)):
            raise ArchiveError("Inherited lock does not match the archive lock file")
        fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        return
    with path.open("r" if path.exists() else "a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArchiveError("Archive is busy. Retry after the current operation finishes.") from exc
        yield


def is_frame(path):
    return path.is_file() and not path.is_symlink()


def move_frame(source, destination):
    if not is_frame(source):
        raise ArchiveError(f"Frame is missing or no longer a regular file: {source}")
    if source == destination:
        return
    if os.path.lexists(destination):
        raise ArchiveError(f"Destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["mv", "-nT", "--", source, destination], check=True)
    if os.path.lexists(source) or not is_frame(destination):
        raise ArchiveError(f"Move did not complete: {source} -> {destination}")


def quality_paths(quality, pattern):
    for bucket in ("review", "rejected"):
        yield from (quality / bucket).glob(pattern)


def sorted_frames(quality, label):
    return sorted(path for path in quality_paths(quality, f"*/{label}/{FRAME_GLOB}") if is_frame(path))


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
            if result.verdict == "KEEP" and not img_dir:
                result = MISSING_GEOMETRY
            destination = (
                archive / img_dir / source.name if result.verdict == "KEEP"
                else quarantine_path(quality, source.name, result)
            )
            if execute:
                if os.path.lexists(destination):
                    print(f"WARNING: {destination} exists already. Left {source} in staging.", file=sys.stderr)
                    continue
                move_frame(source, destination)
                record_label(stream, labels, source.name, "good")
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
    if not filename_component(frame) or not frame.startswith("wcs_fd_") or not frame.endswith(".fits"):
        raise ArchiveError("Pass the exact wcs_fd_*.fits basename")
    # Filter literal basenames so a filename can never change the glob being searched.
    paths = list(archive.glob(f"*/{FRAME_GLOB}"))
    paths.extend(quality_paths(quality, f"*/{FRAME_GLOB}"))
    for label in ("good", "bad"):
        paths.extend(quality_paths(quality, f"*/{label}/{FRAME_GLOB}"))
    matches = [path for path in paths if path.name == frame and is_frame(path)]
    if len(matches) != 1:
        raise ArchiveError(f"Expected one copy of {frame} in the archive or review folders, found {len(matches)}")
    return matches[0]


def stage_destination(archive, quality, source, label):
    if label == "good":
        img_dir, result = measured_frame(read_measurements(quality), source.name)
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


def review(archive, quality, viewer, reason):
    if reason and not re.fullmatch(r"[a-z_]+", reason):
        raise ArchiveError("Pass a review folder name such as sky_structure")
    pending = quality / "review"
    images = sorted(p for p in pending.glob(f"{reason or '*'}/{FRAME_GLOB}") if is_frame(p))
    print(f"{len(images)} pending frames. In pgfv, X marks good and Q marks bad. Ctrl+C stops.", flush=True)
    for image in images:
        before = image.stat()
        print(f"Viewing {image.relative_to(pending)}", flush=True)
        status = subprocess.run([viewer, "--", image]).returncode
        if status not in (0, 150):
            raise ArchiveError(f"pgfv exited with code {status}. The frame remains pending.")
        label = "good" if status == 0 else "bad"
        with archive_lock(quality):
            if not is_frame(image) or not os.path.samestat(before, image.stat()):
                raise ArchiveError(f"Frame changed while pgfv was open: {image}")
            destination = stage_destination(archive, quality, image, label)
            change_decision(quality, "review", image, destination, label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    view = commands.add_parser("review", help="open pending REVIEW frames in pgfv")
    view.add_argument("reason", nargs="?")
    view.add_argument("--viewer", default=str(Path.home() / "vast_test/vast/pgfv"))
    commands.add_parser("undo", help="undo the most recent review decision").add_argument("frame", nargs="?")
    relabel = commands.add_parser("relabel", help="change a frame's visual label by exact FITS basename")
    relabel.add_argument("frame")
    relabel.add_argument("label", choices=("good", "bad"))
    for command, help_text in (
        ("apply-labels", "record staged decisions and return eligible good frames"),
        ("geometry", "recheck the elevation and Moon policy on visually good frames"),
    ):
        operation = commands.add_parser(command, help=help_text)
        operation.add_argument("--execute", action="store_true")
    commands.choices["apply-labels"].add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    commands.add_parser("geometry-index")
    args = parser.parse_args()
    workdir = args.workdir.resolve()
    archive = workdir / "good_wcs_fd_images"
    quality = workdir / "frame_quality"
    if not archive.is_dir() or not quality.is_dir():
        raise ArchiveError(f"Expected good_wcs_fd_images and frame_quality under {workdir}")

    if args.command == "geometry-index":
        for frame, (_, result) in read_measurements(quality).items():
            print(frame, *result, sep="\t")
    elif args.command == "review":
        review(archive, quality, args.viewer, args.reason)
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
            else:
                apply_geometry(archive, quality, args.execute)


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    try:
        main()
    except (ArchiveError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
