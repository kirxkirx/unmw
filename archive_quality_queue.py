#!/usr/bin/env python3
"""Find archive measurements to run and reconcile FITS locations with new verdicts."""

import argparse
from collections import Counter
from contextlib import ExitStack
import csv
from dataclasses import dataclass, replace
import os
from pathlib import Path
import subprocess
import sys

from archive_move_file import move_file
from review_archive_frames import (
    AWAITING_MEASUREMENT, ArchiveError, FRAME_GLOB, Geometry, MISSING_GEOMETRY, archive_lock,
    PAIR_CAMERAS, SESSION, filename_component, finish_files, is_frame, is_frame_name, measurement_result, measurement_rows,
    move_frame, read_labels, record_label, timestamp,
)


REASSESS_REJECT = "reassess_reject"
REASSESS_REVIEW = "reassess_review"
WAITING_REASONS = {MISSING_GEOMETRY.reason, AWAITING_MEASUREMENT.reason}


@dataclass(frozen=True)
class Frame:
    path: Path
    bucket: str
    upload: str = ""

    @property
    def prior_reject(self):
        return self.bucket == "rejected" or (
            self.bucket == "review" and self.path.parent.name == REASSESS_REJECT
        )


@dataclass(frozen=True)
class Transfer:
    source: Path
    destination: Path
    result: Geometry
    status: str = "planned"
    note: str = ""
    visual_label: str = ""


def is_upload(name):
    return filename_component(name) and name.startswith("img_") and len(name) > 4


def archive_frames(archive, quality):
    """Index each active frame once, including linked operator directories."""
    frames = {}

    def scan(directory, bucket, upload=""):
        for path in sorted(directory.glob(FRAME_GLOB)):
            if not is_frame(path):
                continue
            if path.name in frames:
                raise ArchiveError(f"Duplicate frame {path.name}: {frames[path.name].path} and {path}")
            frames[path.name] = Frame(path, bucket, upload)

    for directory in sorted(archive.glob("img_*")):
        if is_upload(directory.name) and directory.is_dir():
            scan(directory, "archive", directory.name)
    for decision in ("keep", "reject"):
        scan(quality / "automatic" / decision, "automatic")
    for bucket in ("review", "rejected"):
        for directory in sorted((quality / bucket).glob("*")):
            if not directory.is_dir() or not filename_component(directory.name):
                continue
            upload = directory.name if bucket == "review" and is_upload(directory.name) else ""
            scan(directory, "staged" if upload else bucket, upload)
            for label in ("good", "bad"):
                scan(directory / label, label, upload)
    return frames


def frame_upload(frame, row, verdict_upload=""):
    measured_upload = row.get("img_dir", "")
    candidates = {upload for upload in (frame.upload, measured_upload, verdict_upload) if is_upload(upload)}
    if len(candidates) > 1:
        raise ArchiveError(f"Conflicting uploads for {frame.path}: {', '.join(sorted(candidates))}")
    return next(iter(candidates), "")


def is_sorted_bad(frame, label):
    return frame.bucket == "bad" or (frame.bucket != "good" and (
        label == "bad" or frame.bucket == "rejected" and frame.path.parent.name == "sorted_as_bad"
    ))


def discover(frames, measurements, labels, with_upload):
    candidates = []
    unresolved = False
    for name, frame in frames.items():
        if is_sorted_bad(frame, labels.get(name)):
            continue
        row = measurements.get(name, {})
        upload = frame_upload(frame, row)
        result = measurement_result(row)
        if is_upload(row.get("img_dir", "")) and result.reason not in WAITING_REASONS:
            continue
        if not upload:
            print(f"ERROR: cannot retry measurement without the original upload: {frame.path}", file=sys.stderr)
            unresolved = True
            continue
        candidates.append((frame.path, upload))
    for path, upload in sorted(candidates):
        if with_upload:
            print(path, upload, sep="\t")
        else:
            print(path)
    return 2 if unresolved else 0


def read_verdicts(path):
    verdicts = {}
    with path.open(newline="") as stream:
        for line_number, row in enumerate(csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE), 1):
            if (len(row) not in (6, 7) or not is_frame_name(row[0]) or not is_upload(row[1])
                    or row[2] not in ("KEEP", "REVIEW", "REJECT") or not filename_component(row[3])):
                raise ArchiveError(f"Invalid verdict on line {line_number} of {path}")
            name, upload, verdict, reason, _, _ = row[:6]
            if name in verdicts:
                raise ArchiveError(f"Duplicate verdict for {name} in {path}")
            verdicts[name] = (upload, Geometry(verdict, reason, row[6] if len(row) == 7 else ""))
    return verdicts


def visual_good_destination(frame, archive, quality, upload, result):
    if result.verdict == "KEEP":
        return archive / upload / frame.path.name, Geometry("KEEP", "sorted_as_good", "")
    if result.verdict == "REJECT":
        return quality / "rejected" / result.reason / frame.path.name, result
    directory = frame.upload or result.reason
    return quality / "review" / directory / frame.path.name, result


def catalog_transfers(staged_upload, destination, result):
    for name in (destination.name, destination.name.removeprefix("wcs_")):
        for suffix in (".cat", ".cat.aperture"):
            source = staged_upload / (name + suffix)
            if source.is_file() and not source.is_symlink():
                yield Transfer(source, destination.parent / source.name, result, note="FITS catalog")


def plan_transfers(archive, quality, frames, measurements, labels, verdicts, include_visual):
    for name, frame in frames.items():
        if frame.bucket == "automatic":
            continue
        source = frame.path
        label = labels.get(name)
        if frame.bucket == "bad":
            if include_visual:
                yield Transfer(source, source, Geometry("REJECT", "sorted_as_bad", ""), "retained",
                               visual_label="bad")
            continue
        if frame.bucket == "rejected" and source.parent.name == "sorted_as_bad":
            continue

        row = measurements.get(name, {})
        verdict_upload, verdict = verdicts.get(name, ("", AWAITING_MEASUREMENT))
        upload = frame_upload(frame, row, verdict_upload)
        measured = measurement_result(row)
        if frame.bucket == "good":
            if not upload:
                yield Transfer(source, source, measured, "unresolved", "original upload unknown")
                continue
            destination, result = visual_good_destination(frame, archive, quality, upload, measured)
            if include_visual:
                yield Transfer(source, destination, result, note="visual label good", visual_label="good")
                if result.verdict == "KEEP":
                    yield from catalog_transfers(quality / "review" / upload, destination, result)
            else:
                yield Transfer(source, source, result, "retained", "apply visual decision first")
            continue

        result = verdict if measured.verdict == "KEEP" or measured[:2] == verdict[:2] else measured
        # Wait for both TTU measurements before moving even a conclusive geometry reject.
        if frame.bucket == "staged" and name in verdicts and verdict.reason == AWAITING_MEASUREMENT.reason:
            result = verdict
        if label == "bad":
            result = Geometry("REJECT", "sorted_as_bad", "visual label bad")
        elif label == "good" and measured.verdict == "KEEP":
            result = Geometry("KEEP", "sorted_as_good", "visual label good")

        note = ""
        pending = False
        if result.verdict == "REJECT":
            if frame.bucket == "rejected" and label not in ("good", "bad"):
                if result.reason != source.parent.name:
                    yield Transfer(source, source, result, "retained", "already rejected")
                continue
            destination = quality / "rejected" / result.reason / name
        elif result.reason in WAITING_REASONS:
            if not upload:
                yield Transfer(source, source, result, "unresolved", "original upload unknown")
                continue
            pending = True
            destination = source
            if frame.bucket in ("archive", "staged"):
                destination = quality / "review" / upload / name
            elif frame.bucket == "review" and source.parent.name in WAITING_REASONS:
                destination = quality / "review" / result.reason / name
        elif frame.prior_reject and label != "good":
            destination = quality / "review" / REASSESS_REJECT / name
            pending = True
            note = "manual acceptance required after automatic rejection"
        elif result.verdict == "REVIEW":
            destination = quality / "review" / result.reason / name
        elif frame.bucket == "review" and source.parent.name not in WAITING_REASONS and label != "good":
            destination = quality / "review" / REASSESS_REVIEW / name
            pending = True
            note = "manual acceptance required after earlier review verdict"
        elif upload:
            destination = archive / upload / name
        else:
            yield Transfer(source, source, result, "unresolved", "original upload unknown")
            continue

        if destination != source:
            yield Transfer(source, destination, result, note=note)
        elif pending:
            yield Transfer(source, source, result, "pending", note)
        # Keep optional catalogs with their originating upload until the FITS is accepted.
        if result.verdict == "KEEP" and upload and destination.parent == archive / upload:
            yield from catalog_transfers(quality / "review" / upload, destination, result)


def finalize_ttu(args, archive, quality, frames, measurements, labels, verdicts):
    """Cron owns only TTU staging and its own two retry folders. Never sweep review or rejected."""
    destination = args.finalize_ttu.resolve()
    if not args.execute or not destination.is_dir() or not os.access(destination, os.W_OK | os.X_OK):
        raise ArchiveError(f"Execution requires an existing writable archive: {destination}")
    automatic = quality / "automatic"
    keep, reject = automatic / "keep", automatic / "reject"
    if any(p.is_symlink() for p in (automatic, keep, reject)):
        raise ArchiveError("Automatic staging folders may not be symlinks")
    staged = {}
    accepted, rejected = [], []
    for name, frame in frames.items():
        if frame.bucket not in ("staged", "automatic"):
            continue
        if (measurements.get(name, {}).get("camera") not in PAIR_CAMERAS
                or labels.get(name, "none") != "none" or name not in verdicts):
            if frame.bucket == "automatic":
                raise ArchiveError(f"Cannot confirm automatic decision for {frame.path}")
            continue
        if frame.bucket == "automatic":
            # A previous run already recorded this decision but did not finish publishing.
            (accepted if frame.path.parent == keep else rejected).append(frame.path)
        else:
            staged[name] = frame
    transfers = []
    for entry in plan_transfers(archive, quality, staged, measurements, labels, verdicts, False):
        if not is_frame_name(entry.source.name):
            continue
        if entry.status == "planned" and entry.result.verdict in ("KEEP", "REJECT"):
            good = entry.result.verdict == "KEEP"
            target = (keep if good else reject) / entry.source.name
            (accepted if good else rejected).append(target)
            entry = replace(entry, destination=target)
        transfers.append(entry)
    if write_plan(args.plan, transfers, True, quality, labels, False):
        return 2
    for directory in {f.path.parent for f in staged.values()}:
        if not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()
    finish_files(destination, accepted, rejected)
    pending = sum(f.bucket == "review" and f.path.parent.name not in WAITING_REASONS for f in frames.values())
    pending += sum(t.result.verdict == "REVIEW" and t.result.reason not in WAITING_REASONS for t in transfers)
    print(f"Awaiting visual review: {pending}")
    return 0


def transfer_conflicts(transfers):
    destinations = set()
    conflicts = set()
    for entry in transfers:
        if entry.status != "planned":
            continue
        physical = entry.destination.resolve()
        if physical in destinations or os.path.lexists(entry.destination):
            conflicts.add(entry.destination)
        destinations.add(physical)
    return conflicts


def move_transfer(entry):
    source, destination = entry.source, entry.destination
    if is_frame_name(source.name):
        move_frame(source, destination)
    else:
        if not source.is_file() or source.is_symlink() or os.path.lexists(destination):
            raise ArchiveError(f"Catalog move conflicts with a source or destination: {source} -> {destination}")
        move_file(source, destination)


def apply_transfer(entry, ledger, labels):
    moving = entry.status == "planned"
    changed = ledger is not None and entry.visual_label and labels.get(entry.source.name) != entry.visual_label
    if changed:
        # The original directory is the durable visual decision. Preserve it in
        # the ledger before a completed move can remove the last trace of a click.
        record_label(ledger, labels, entry.source.name, entry.visual_label)
    if moving:
        move_transfer(entry)
        return "moved"
    return "labeled" if changed else entry.status


def write_plan(path, transfers, execute, quality, labels, apply_visual):
    conflicts = transfer_conflicts(transfers)
    counts = Counter()
    failed = bool(conflicts) or any(entry.status == "unresolved" for entry in transfers)
    use_ledger = execute and apply_visual and not failed and any(entry.visual_label for entry in transfers)
    with ExitStack() as files:
        stream = files.enter_context(path.open("x", newline="", buffering=1))
        ledger = files.enter_context((quality / "labels.txt").open("a", buffering=1)) if use_ledger else None
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(("time", "frame", "from", "to", "verdict", "reason", "status", "details"))
        for entry in transfers:
            status = entry.status
            details = " ".join(part for part in (entry.result.details, entry.note) if part)
            if status == "unresolved":
                print(f"ERROR: {entry.source}: {entry.note}", file=sys.stderr)
            elif status == "planned" and entry.destination in conflicts:
                status = "conflict"
                print(f"ERROR: destination already exists or is shared: {entry.destination}", file=sys.stderr)
            elif status == "planned" and failed:
                status = "not_moved"
            elif execute and not failed and (status == "planned" or entry.visual_label):
                try:
                    status = apply_transfer(entry, ledger, labels)
                except (OSError, ArchiveError, subprocess.CalledProcessError) as exc:
                    status = "error"
                    failed = True
                    print(f"ERROR processing {entry.source} -> {entry.destination}: {exc}", file=sys.stderr)
                    details = f"{details} {exc}".strip()
            writer.writerow((timestamp(), entry.source.name, entry.source.parent, entry.destination.parent,
                             entry.result.verdict, entry.result.reason, status, details))
            counts[status] += 1
    report = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
    print(f"Archive reconciliation {'recorded ' + report if report else 'found no changes'} in {path}")
    return 2 if failed else 0


def main():
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        print("Content-Type: text/plain\n\nERROR: this command must not run as CGI")
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discovery = commands.add_parser("discover", help="list frames that still need measurements")
    discovery.add_argument("--with-upload", action="store_true", help="include the upload directory as a TSV column")
    reconcile = commands.add_parser("reconcile", help="preview or apply current verdicts to active frames")
    reconcile.add_argument("--verdicts", type=Path, required=True)
    reconcile.add_argument("--plan", type=Path, required=True, help="new TSV path for the plan or move manifest")
    reconcile.add_argument("--execute", action="store_true")
    reconcile.add_argument("--finalize-ttu", type=Path, help="publish staged TTU accepts and delete automatic rejects")
    reconcile.add_argument("--apply-visual", action="store_true", help="record staged visual decisions during execute")
    for command in (discovery, reconcile):
        command.add_argument("--workdir", type=Path, required=True)
        command.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    workdir = args.workdir.resolve()
    if any(character in str(workdir) for character in ("\t", "\n", "\r")):
        raise ArchiveError("Work directory cannot contain tabs or newlines")
    archive = workdir / "good_wcs_fd_images"
    quality = workdir / "frame_quality"
    if not quality.is_dir():
        raise ArchiveError(f"Expected frame_quality under {workdir}")
    with archive_lock(quality, args.lock_fd):
        frames = archive_frames(archive, quality)
        measurements = {row["frame"]: row for row in measurement_rows(quality)}
        labels = read_labels(quality)
        if args.command == "discover":
            return discover(frames, measurements, labels, args.with_upload)
        verdicts = read_verdicts(args.verdicts)
        if args.finalize_ttu:
            return finalize_ttu(args, archive, quality, frames, measurements, labels, verdicts)
        if args.execute and (quality / SESSION).exists():
            raise ArchiveError("Use archive_images.sh while a review session is open.")
        transfers = list(plan_transfers(archive, quality, frames, measurements, labels, verdicts,
                                        args.apply_visual or not args.execute))
        return write_plan(args.plan, transfers, args.execute, quality, labels, args.apply_visual)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ArchiveError, OSError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
