"""Apply human decisions and add independent review evidence to primary archive verdicts."""

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
import math
import os
from pathlib import Path
import sys
from typing import NamedTuple

from review_archive_frames import FOLLOWUP_REASONS, measurement_result, measurement_rows


class Pointing(NamedTuple):
    jd: float
    ra: float
    dec: float
    night: int


def pointing(row):
    try:
        jd, ra, dec, lon = (float(row[key]) for key in ("jd", "center_ra", "center_dec", "site_lon"))
        if jd > 0 and 0 <= ra <= 360 and -90 <= dec <= 90 and -180 <= lon <= 180 and math.isfinite(jd):
            return Pointing(jd, math.radians(ra), math.radians(dec), math.floor(jd + lon / 360))
    except (KeyError, ValueError):
        pass
    return None


def close_on_sky(a, b):
    haversine = (math.sin((a.dec - b.dec) / 2) ** 2
                 + math.cos(a.dec) * math.cos(b.dec) * math.sin((a.ra - b.ra) / 2) ** 2)
    return haversine <= math.sin(math.radians(15)) ** 2


def primary_review_origins(quality):
    """Track actual queue assignments. Blind samples and previous follow-ups cannot seed flags."""
    origin = {}
    excluded = FOLLOWUP_REASONS | {"reassess_reject", "reassess_review", "missing_geometry", "awaiting_measurement"}
    for path in sorted(quality.glob("moves_*.tsv")):
        with path.open(newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t"):
                destination = Path(row["to"])
                if (row.get("verdict") == "REVIEW" and destination.parent.name == "review"
                        and row.get("status", "moved") == "moved"):
                    origin[row["frame"]] = destination.name not in excluded
    # Sample imports have their own provenance and can never serve as a primary review.
    # A subsequent explicit review from a primary queue can supply fresh evidence.
    events = []
    for file, kind in (("review_actions.tsv", "click"), ("label_sources.tsv", "import")):
        path = quality / file
        if path.exists():
            with path.open(newline="") as stream:
                events.extend((r[0], kind, r) for r in csv.reader(stream, delimiter="\t") if r)
    provenance_history = defaultdict(list)
    for _, kind, row in sorted(events, key=lambda event: event[0]):
        if kind == "import":
            if row[2] != row[3]:
                origin[row[1]] = False
        else:
            _, action, name, source, _, _, _ = row
            if action == "undo":
                if provenance_history[name]:
                    origin[name] = provenance_history[name].pop()
            else:
                provenance_history[name].append(origin.get(name, False))
                if action == "review":
                    folder = Path(source).parent
                    origin[name] = folder.parent.name == "review" and folder.name not in excluded
    return {name for name, primary in origin.items() if primary}


def contextual_verdicts(rows, labels, origins, measurements):
    positions, eligibility = {}, {}
    for measurement in measurements:
        name = measurement["frame"]
        positions[name] = pointing(measurement)
        eligibility[name] = measurement_result(measurement)
    sources = defaultdict(list)
    for name, upload, verdict, _, camera, _, _ in rows:
        point = positions[name]
        if (name in origins and labels.get(name) in ("good", "bad") and verdict == "REVIEW"
                and eligibility[name].verdict == "KEEP" and point):
            sources[camera, point.night, upload].append((point, name, labels[name]))
    neighborhoods = defaultdict(list)
    for (camera, night, upload), members in sources.items():
        point, name, _ = min(members)
        neighborhoods[camera, night].append((point.jd, upload, point, name, all(m[2] == "bad" for m in members)))
    times = {}
    for group, members in neighborhoods.items():
        members.sort()
        times[group] = [m[0] for m in members]

    for name, upload, verdict, reason, camera, field, details in rows:
        label = labels.get(name, "none")
        geo = eligibility[name]
        point = positions[name]
        primary = f"primary={verdict}/{reason}"
        if (label == "none" and geo.verdict == "KEEP" and point and verdict == "REVIEW"
                and reason == "transparency" and " uniform_pair_mate=" in f" {details}"):
            verdict, reason = "KEEP", "uniform_transparency_pair"
        if label == "bad":
            verdict, reason = "REJECT", "sorted_as_bad"
        elif label == "good" and geo.verdict == "KEEP":
            verdict, reason = "KEEP", "sorted_as_good"
        elif label == "none" and verdict == "KEEP" and point:
            group = camera, point.night
            evidence = [n for _, n, decision in sources.get((*group, upload), ()) if decision == "bad"]
            if evidence:
                verdict, reason = "REVIEW", "reviewed_bad_mate"
            else:
                dates = times.get(group, [])
                window = 20 / 1440
                start = bisect_left(dates, point.jd - window)
                end = bisect_right(dates, point.jd + window)
                candidates = [r for r in neighborhoods[group][start:end] if r[1] != upload and close_on_sky(point, r[2])]
                candidates.sort(key=lambda r: (abs(point.jd - r[0]), r[1]))
                if len(candidates) >= 2 and all(r[4] for r in candidates[:2]):
                    evidence = [r[3] for r in candidates[:2]]
                    verdict, reason = "REVIEW", "nearby_bad_uploads"
            if evidence:
                details += " review_evidence=" + ",".join(sorted(evidence))
        yield (name, upload, verdict, reason, camera, field, (details + " " + primary).strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quality", required=True, type=Path)
    parser.add_argument("--primary", required=True, type=Path)
    parser.add_argument("--labels", required=True, type=Path)
    args = parser.parse_args()
    with args.labels.open(newline="") as stream:
        labels = dict((r[0], r[1]) for r in csv.reader(stream, delimiter="\t"))
    with args.primary.open(newline="") as stream:
        rows = list(csv.reader(stream, delimiter="\t"))
    output = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    output.writerows(contextual_verdicts(rows, labels, primary_review_origins(args.quality), measurement_rows(args.quality)))


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    main()
