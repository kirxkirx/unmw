#!/usr/bin/env python3
"""Draw and review a blind validation sample of archived FITS frames."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
import csv
import fcntl
from glob import escape
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile

from review_archive_frames import (
    ArchiveError, FRAME_EXTENSIONS, FRAME_GLOB, archive_lock, filename_component, is_frame, is_frame_name,
    configured_pgfv, measurement_rows, quality_paths, timestamp,
)


STRATUM_WEIGHTS = {
    "ordinary_keep": 16,
    "reviewed_bad_mate": 7,
    "nearby_bad_uploads": 7,
    "sky_structure": 6,
    "uniform_transparency": 4,
    "transparency": 5,
    "other_review": 3,
}
VISUAL_LABELS = ("good", "bad")
LEGACY_LABELS = (*VISUAL_LABELS, "clear", "patchy", "diffuse", "unsure")
VERDICT_COLUMNS = ("frame", "upload", "verdict", "reason", "camera", "field", "evidence")
SOURCE_COLUMNS = ("device", "inode", "size", "mtime_ns")
KEY_COLUMNS = (
    "sample_id", "kind", "stratum", *VERDICT_COLUMNS, "source", *SOURCE_COLUMNS,
    "observing_night_jd", "altitude_deg", "galactic_latitude_deg", "prior_labels",
)
ACTION_COLUMNS = ("time", "sample_id", "action", "label")
SCORE_COLUMNS = (*KEY_COLUMNS, "label", "acceptability_disagreement", "appearance_disagreement")


def read_table(path, columns=None):
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if columns and tuple(reader.fieldnames or ()) != columns:
            raise ArchiveError(f"Invalid TSV header in {path}")
        rows = list(reader)
    if columns and any(tuple(row) != columns or any(value is None for value in row.values()) for row in rows):
        raise ArchiveError(f"Invalid TSV row in {path}")
    return rows


def write_table(path, columns, rows):
    with path.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def replace_table(path, columns, rows):
    with tempfile.TemporaryDirectory(prefix=".sample-results-", dir=path.parent) as temp:
        updated = Path(temp) / path.name
        write_table(updated, columns, rows)
        updated.replace(path)


@contextmanager
def new_directory(output):
    if os.path.lexists(output):
        raise ArchiveError(f"Sample output must be a new directory: {output}")
    with tempfile.TemporaryDirectory(prefix=".archive-sample-", dir=output.parent) as temp:
        directory = Path(temp) / "sample"
        directory.mkdir()
        yield directory
        directory.rename(output)


@contextmanager
def sample_lock(sample, exclusive=True):
    with (sample / ".sample.lock").open("r+" if exclusive else "r") as stream:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(stream, operation | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ArchiveError("The sample is busy. Stop the active review and retry.") from error
        yield


def verdict_rows(path):
    verdicts = {}
    with path.open(newline="") as stream:
        for number, row in enumerate(csv.reader(stream, delimiter="\t"), 1):
            if number == 1 and row and row[0] == "frame":
                continue
            if (len(row) != len(VERDICT_COLUMNS) or not is_frame_name(row[0])
                    or not filename_component(row[1]) or row[2] not in ("KEEP", "REVIEW", "REJECT")):
                raise ArchiveError(f"Invalid verdict at {path}:{number}")
            if row[0] in verdicts:
                raise ArchiveError(f"Repeated frame in {path}: {row[0]}")
            verdicts[row[0]] = dict(zip(VERDICT_COLUMNS, row))
    return verdicts


def source_paths(workdir, frame=None):
    archive = workdir / "good_wcs_fd_images"
    quality = workdir / "frame_quality"
    pattern = escape(frame) if frame is not None else FRAME_GLOB
    paths = list(archive.glob(f"*/{pattern}"))
    paths.extend(quality_paths(quality, f"*/{pattern}"))
    for label in VISUAL_LABELS:
        paths.extend(quality_paths(quality, f"*/{label}/{pattern}"))
    by_frame = defaultdict(list)
    for path in paths:
        if (frame is None or path.name == frame) and is_frame(path):
            by_frame[path.name].append(path)
    return by_frame


def archive_labels(quality):
    observations = defaultdict(list)
    ledger = quality / "labels.txt"
    if ledger.is_file():
        with ledger.open(newline="") as stream:
            for number, row in enumerate(csv.reader(stream, delimiter="\t"), 1):
                if len(row) >= 2 and row[1] in VISUAL_LABELS:
                    origin = row[3] if len(row) >= 4 and row[3] else f"{ledger}:{number}"
                    observations[row[0]].append({"label": row[1], "source": origin})
                elif len(row) >= 2 and row[1] == "none":
                    observations.pop(row[0], None)
    return observations


def image_stem(name):
    return Path(name.removesuffix(".fz")).stem


def prior_sample(path):
    if path.is_dir() and (path / "key.tsv").is_file():
        path = path / "key.tsv"
    if path.is_file():
        key = read_table(path)
        if any(not is_frame_name(row.get("frame", "")) for row in key):
            raise ArchiveError(f"Expected a frame column with archive FITS names in {path}")
        if (path.parent / "results.tsv").is_file() and (path.parent / ".sample.lock").is_file():
            with sample_lock(path.parent, exclusive=False):
                _, labels = load_actions(path.parent, key)
            return {row["frame"]: [{"label": labels[row["sample_id"]], "source": str(path.parent)}]
                    if row["sample_id"] in labels else [] for row in key}
        names = {row["frame"]: image_stem(row.get("sample", row["frame"])) for row in key}
        directory = path.parent
    elif path.is_dir():
        names = {file.name: image_stem(file.name) for folder in (path, *(path / label for label in LEGACY_LABELS))
                 for file in folder.glob(FRAME_GLOB) if is_frame_name(file.name)}
        directory = path
    else:
        raise ArchiveError(f"Prior sample is missing: {path}")

    by_sample = defaultdict(list)
    for label in LEGACY_LABELS:
        for file in sorted((directory / label).glob("*")):
            if file.name.endswith(FRAME_EXTENSIONS):
                by_sample[image_stem(file.name)].append({"label": label, "source": str(file)})
    return {frame: by_sample[name] for frame, name in names.items()}


def finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def fields(line):
    return dict(token.split("=", 1) for token in line.split() if "=" in token)


def galactic_latitude(ra, dec):
    if ra is None or dec is None:
        return None
    pole_ra, pole_dec = map(math.radians, (192.85948, 27.12825))
    ra, dec = map(math.radians, (ra, dec))
    sine = math.sin(dec) * math.sin(pole_dec) + math.cos(dec) * math.cos(pole_dec) * math.cos(ra - pole_ra)
    return math.degrees(math.asin(min(1, max(-1, sine))))


def sample_stratum(verdict):
    reason = verdict["reason"]
    if reason in {"sorted_as_good", "sorted_as_bad", "missing_geometry", "awaiting_measurement", "reassess_reject"}:
        return ""
    if verdict["verdict"] == "KEEP" and reason == "clear":
        return "ordinary_keep"
    if verdict["verdict"] != "REVIEW":
        return ""
    if reason in ("reviewed_bad_mate", "nearby_bad_uploads", "sky_structure", "uniform_transparency"):
        return reason
    if reason == "transparency":
        details = fields(verdict["evidence"])
        median = finite(details.get("median_cell_deficit"))
        patch = finite(details.get("patch_deficit"))
        relative = finite(details.get("relative_patch_mag"))
        if relative is None and patch is not None and median is not None:
            relative = patch - median
        if median is not None and relative is not None and median >= 0.30 and abs(relative) <= 0.05 + 1e-9:
            return "uniform_transparency"
        return reason
    return "other_review"


def fingerprint(path):
    stat = path.stat()
    return tuple(str(value) for value in (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))


def candidate(verdict, source, measurements, stratum, kind, prior_labels):
    row = measurements.get(verdict["frame"], {})
    latitude = galactic_latitude(finite(row.get("center_ra")), finite(row.get("center_dec")))
    jd, longitude = (finite(row.get(name)) for name in ("jd", "site_lon"))
    return dict(
        verdict, kind=kind, stratum=stratum, source=str(source),
        observing_night_jd=str(math.floor(jd + (longitude or 0) / 360)) if jd is not None else "",
        altitude_deg=row.get("center_alt", ""),
        galactic_latitude_deg=f"{latitude:.3f}" if latitude is not None else "",
        prior_labels=json.dumps(prior_labels),
        **dict(zip(SOURCE_COLUMNS, fingerprint(source))),
    )


def bins(row):
    altitude = finite(row["altitude_deg"])
    galactic = finite(row["galactic_latitude_deg"])
    return (row["camera"], row["observing_night_jd"],
            bisect_right((25, 40, 60), altitude) if altitude is not None else "",
            bisect_right((10, 30), abs(galactic)) if galactic is not None else "",
            row["field"])


def stratified_draw(pools, count, rng):
    # Interleave strata by their target shares and balance common observing properties within each.
    balance = defaultdict(Counter)
    overall = Counter()
    drawn = Counter()
    uploads = set()
    selection = []
    remaining = {}
    for stratum, rows in pools.items():
        options = [(row, tuple(enumerate(bins(row)))) for row in sorted(rows, key=lambda item: item["frame"])]
        rng.shuffle(options)
        remaining[stratum] = options

    while len(selection) < count and remaining:
        stratum = min(remaining, key=lambda name: drawn[name] / STRATUM_WEIGHTS[name])
        options = remaining[stratum] = [item for item in remaining[stratum] if item[0]["upload"] not in uploads]
        if not options:
            del remaining[stratum]
            continue
        local = balance[stratum]

        def rank(option):
            _, properties = option
            camera = properties[0]
            weights = (0, 3, 2, 2, 1)
            return (local[camera], overall[camera],
                    sum(weight * local[prop] + overall[prop] for weight, prop in zip(weights, properties)))

        row, properties = min(options, key=rank)
        selection.append(row)
        uploads.add(row["upload"])
        drawn[stratum] += 1
        local.update(properties)
        overall.update(properties)
    rng.shuffle(selection)
    return selection


def make_sample(args):
    workdir = args.workdir.resolve()
    quality = workdir / "frame_quality"
    archive = workdir / "good_wcs_fd_images"
    if not quality.is_dir() or not archive.is_dir():
        raise ArchiveError(f"Expected frame_quality and good_wcs_fd_images in {workdir}")
    verdicts = verdict_rows(args.verdicts)
    sources = source_paths(workdir)
    measurements = {row["frame"]: row for row in measurement_rows(quality)}
    prior = archive_labels(quality)
    draw_history = quality / "sample_draws.tsv"
    earlier_draws = read_table(draw_history, ("frame", "batch")) if draw_history.is_file() else []
    for row in earlier_draws:
        prior.setdefault(row["frame"], [])
    prior_paths = [p.resolve() for p in args.prior_sample]
    if (quality / "label_sample").is_dir():
        prior_paths.append((quality / "label_sample").resolve())
    for path in dict.fromkeys(prior_paths):
        for frame, observations in prior_sample(path).items():
            prior[frame].extend(observations)
    rng = random.Random(args.seed)
    pools = {stratum: [] for stratum in STRATUM_WEIGHTS}
    if args.recheck:
        selection = []
        for frame in dict.fromkeys(args.recheck):
            matches = sources[frame]
            if len(matches) != 1 or frame not in verdicts or not prior.get(frame):
                raise ArchiveError(f"Recheck needs an existing, previously labeled verdict frame: {frame}")
            selection.append(candidate(verdicts[frame], matches[0], measurements, "recheck", "recheck", prior[frame]))
        rng.shuffle(selection)
    else:
        for frame, row in verdicts.items():
            stratum = sample_stratum(row)
            matches = sources[frame]
            if not stratum or frame in prior or len(matches) != 1:
                continue
            source, = matches
            if source.parent.name in VISUAL_LABELS:
                continue
            if stratum == "ordinary_keep" and source.parent != archive / row["upload"]:
                continue
            pools[stratum].append(candidate(row, source, measurements, stratum, "blind", []))
        count = args.count or sum(STRATUM_WEIGHTS.values())
        selection = stratified_draw(pools, count, rng)
        if not selection:
            raise ArchiveError("No eligible frames with unique, readable archive locations.")
        if len(selection) < count:
            print(f"Only {len(selection)} independent uploads were available for {count} requested frames.",
                  file=sys.stderr)

    with new_directory(args.output) as directory:
        (directory / ".sample.lock").touch()
        (directory / "frames").mkdir()
        for number, row in enumerate(selection, 1):
            row["sample_id"] = f"{number:04d}"
            (directory / "frames" / (row["sample_id"] + ".fits")).symlink_to(row["source"])
        write_table(directory / "key.tsv", KEY_COLUMNS, selection)
        write_table(directory / "results.tsv", ACTION_COLUMNS, [])
        metadata = {
            "workdir": str(workdir), "verdicts": str(args.verdicts.resolve()), "seed": args.seed,
            "eligible_by_stratum": json.dumps({name: len(rows) for name, rows in pools.items()}),
            "prior_samples": json.dumps(list(dict.fromkeys(map(str, prior_paths)))),
        }
        write_table(directory / "sample.tsv", ("key", "value"),
                    ({"key": key, "value": value} for key, value in metadata.items()))
    if args.remember:
        earlier_draws.extend({"frame": row["frame"], "batch": str(args.output.resolve())} for row in selection)
        replace_table(draw_history, ("frame", "batch"), earlier_draws)
    print(f"Prepared {len(selection)} {'frame' if len(selection) == 1 else 'frames'} in {args.output}")


def load_key(sample):
    key = read_table(sample / "key.tsv", KEY_COLUMNS)
    if not key:
        raise ArchiveError("The sample key is empty.")
    identifiers = set()
    frames = set()
    for row in key:
        if (not re.fullmatch(r"[0-9]{4,}", row["sample_id"])
                or not is_frame_name(row["frame"]) or row["sample_id"] in identifiers or row["frame"] in frames):
            raise ArchiveError("The sample key has invalid or duplicate entries.")
        identifiers.add(row["sample_id"])
        frames.add(row["frame"])
    return key


def load_actions(sample, key):
    actions = read_table(sample / "results.tsv", ACTION_COLUMNS)
    identifiers = {row["sample_id"] for row in key}
    labels = {}
    for row in actions:
        identifier, label = row["sample_id"], row["label"]
        if identifier not in identifiers or label not in VISUAL_LABELS:
            raise ArchiveError("The sample result journal has an invalid frame or label.")
        if row["action"] == "label" and identifier not in labels:
            labels[identifier] = label
        elif row["action"] == "undo" and labels.get(identifier) == label:
            del labels[identifier]
        else:
            raise ArchiveError(f"The sample result journal has an inconsistent action for {identifier}.")
    return actions, labels


def log_action(sample, actions, identifier, action, label):
    actions.append(dict(zip(ACTION_COLUMNS, (timestamp(), identifier, action, label))))
    (sample / "scored.tsv").unlink(missing_ok=True)
    replace_table(sample / "results.tsv", ACTION_COLUMNS, actions)


def sample_workdir(sample):
    metadata = {row["key"]: row["value"] for row in read_table(sample / "sample.tsv", ("key", "value"))}
    if not metadata.get("workdir"):
        raise ArchiveError("The sample is missing its work directory.")
    return Path(metadata["workdir"])


def matching_source(path, expected):
    try:
        return is_frame(path) and fingerprint(path) == expected
    except OSError:
        return False


def current_source(workdir, row):
    original = Path(row["source"])
    expected = tuple(row[field] for field in SOURCE_COLUMNS)
    if original.name == row["frame"] and matching_source(original, expected):
        return original
    matches = source_paths(workdir, row["frame"]).get(row["frame"], [])
    if len(matches) == 1 and matching_source(matches[0], expected):
        return matches[0]
    raise ArchiveError(f"Source FITS changed or is unavailable for {row['sample_id']}.")


def review_sample(sample, key, actions, labels, viewer):
    workdir = sample_workdir(sample)
    pending = [row for row in key if row["sample_id"] not in labels]
    print(f"{len(pending)} pending frames. X marks good. Q marks bad. Ctrl+C pauses.", flush=True)
    if pending and viewer is None:
        viewer = configured_pgfv()
    for row in pending:
        identifier = row["sample_id"]
        image = sample / "frames" / (identifier + ".fits")
        source = current_source(workdir, row)
        if not image.is_symlink():
            raise ArchiveError(f"The viewer link for {identifier} is missing or invalid.")
        if image.readlink() != source:
            with tempfile.TemporaryDirectory(prefix=".sample-link-", dir=image.parent) as temp:
                updated = Path(temp) / image.name
                updated.symlink_to(source)
                updated.replace(image)
        print(f"Viewing {image.name}", flush=True)
        result = subprocess.run([viewer, "--", image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode not in (0, 150):
            raise ArchiveError(f"pgfv exited with code {result.returncode}. {identifier} remains pending.")
        if not image.is_symlink() or image.readlink() != source or current_source(workdir, row) != source:
            raise ArchiveError(f"The viewer link for {identifier} changed during review.")
        log_action(sample, actions, identifier, "label", "good" if result.returncode == 0 else "bad")
    print("Review complete. Run score to see the results.")


def undo_sample(sample, actions, labels, identifier):
    identifier = identifier or (next(reversed(labels)) if labels else None)
    if identifier not in labels:
        raise ArchiveError("There is no current decision to undo for that sample ID.")
    log_action(sample, actions, identifier, "undo", labels[identifier])
    print(f"{identifier} is pending again.")


def score_sample(sample, key, labels):
    rows = []
    counts = Counter()
    for row in key:
        label = labels.get(row["sample_id"], "")
        judgements = {observation["label"] for observation in json.loads(row["prior_labels"])}
        judgements.add(label)
        different_appearance = (
            ("good" in judgements and bool(judgements & {"patchy", "diffuse"}))
            or ("bad" in judgements and "clear" in judgements)
        )
        rows.append(dict(row, label=label,
                         acceptability_disagreement="yes" if set(VISUAL_LABELS) <= judgements else "",
                         appearance_disagreement="yes" if different_appearance else ""))
        counts[row["stratum"], label] += 1
    replace_table(sample / "scored.tsv", SCORE_COLUMNS, rows)
    print("Stratum\tTotal\tGood\tBad\tPending")
    for stratum in sorted({row["stratum"] for row in key}):
        good, bad, pending = (counts[stratum, label] for label in (*VISUAL_LABELS, ""))
        print(stratum, good + bad + pending, good, bad, pending, sep="\t")
    print(f"Per-frame results in {sample / 'scored.tsv'}")


def completed_results(key, labels):
    if any(row["kind"] != "blind" for row in key):
        raise ArchiveError("Recheck batches cannot be imported as blind validation labels.")
    if len(key) != len(labels):
        raise ArchiveError(f"{len(key) - len(labels)} frames remain pending. Finish the review before exporting labels.")
    return [(row, labels[row["sample_id"]]) for row in key]


def export_labels(sample, output, decisions):
    workdir = sample_workdir(sample)
    with new_directory(output) as directory:
        for label in VISUAL_LABELS:
            (directory / label).mkdir()
        for row, label in decisions:
            (directory / label / row["frame"]).symlink_to(current_source(workdir, row))
    print(f"Exported {len(decisions)} labels to {output}")


def positive_int(value):
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("make", help="draw a blind sample or create a separate recheck")
    make.add_argument("--workdir", type=Path, required=True)
    make.add_argument("--verdicts", type=Path, required=True)
    make.add_argument("--output", type=Path, required=True, help="new sample directory")
    purpose = make.add_mutually_exclusive_group()
    purpose.add_argument("--count", type=positive_int, help="number of blind frames, default 48")
    purpose.add_argument("--recheck", action="append", help="exact basename of a previously labeled frame")
    make.add_argument("--seed", type=int, help="set a seed for a repeatable draw")
    make.add_argument("--remember", action="store_true", help="record selected IDs for future draws in this archive")
    make.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    make.add_argument("--prior-sample", type=Path, action="append", default=[],
                      help="prior sample directory or key TSV, repeat as needed")
    for command, description in (
        ("review", "open pending frames in pgfv"),
        ("undo", "return a previous decision to the pending list"),
        ("score", "write per-frame results with classifier and prior-label evidence"),
        ("labels", "print completed blind review labels as frame and label TSV rows"),
        ("export", "export completed blind labels as good and bad links for legacy readers"),
    ):
        operation = commands.add_parser(command, help=description)
        operation.add_argument("--sample", type=Path, required=True)
    commands.choices["review"].add_argument(
        "--viewer", help="pgfv executable (default: VAST_REFERENCE_COPY/pgfv from local_config.sh)"
    )
    commands.choices["undo"].add_argument("sample_id", nargs="?")
    commands.choices["export"].add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "make":
        if args.seed is None:
            args.seed = random.SystemRandom().getrandbits(64)
        quality = args.workdir.resolve() / "frame_quality"
        with archive_lock(quality, args.lock_fd) if args.remember else nullcontext():
            make_sample(args)
        return

    sample = args.sample.resolve()
    with sample_lock(sample, exclusive=args.command in {"review", "undo", "score"}):
        key = load_key(sample)
        actions, labels = load_actions(sample, key)
        if args.command == "review":
            review_sample(sample, key, actions, labels, args.viewer)
        elif args.command == "undo":
            undo_sample(sample, actions, labels, args.sample_id)
        elif args.command == "score":
            score_sample(sample, key, labels)
        else:
            decisions = completed_results(key, labels)
            if args.command == "labels":
                workdir = sample_workdir(sample)
                for row, _ in decisions:
                    current_source(workdir, row)
                for row, label in decisions:
                    print(row["frame"], label, sep="\t")
            else:
                export_labels(sample, args.output, decisions)


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    try:
        main()
    except (ArchiveError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("Review paused. Resume with the same command.", file=sys.stderr)
        sys.exit(130)
