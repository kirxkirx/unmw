import csv
import errno
import fcntl
from pathlib import Path
import subprocess
import sys

import pytest


REPO = Path(__file__).resolve().parents[1]
UPLOAD = "img_2026-12-06_Test"


@pytest.fixture
def workdir(tmp_path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    for directory in ("good_wcs_fd_images", "frame_quality"):
        storage = tmp_path / directory
        storage.mkdir()
        (workdir / directory).symlink_to(storage, target_is_directory=True)
    return workdir


def put(path, content="fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def measure(workdir, path, **fields):
    values = dict(img_dir=UPLOAD, frame=path.name, status="OK", center_alt="40",
                  moon_separation="90", moon_sky_brightening="0", sun_alt="-30")
    values.update(fields)
    with (workdir / "frame_quality" / "measurements.txt").open("a") as stream:
        stream.write(" ".join(f"{key}={value}" for key, value in values.items()) + "\n")


def verdicts(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        for frame, verdict, reason, details in rows:
            writer.writerow((frame.name, UPLOAD, verdict, reason, "camera", "field", details))
    return path


def command(workdir, action, *arguments, check=True, pass_fds=()):
    return subprocess.run(
        [sys.executable, REPO / "archive_quality_queue.py", action, "--workdir", workdir, *arguments],
        text=True, capture_output=True, check=check, pass_fds=pass_fds,
    )


def sort(workdir, *arguments, check=True):
    return subprocess.run(
        ["bash", REPO / "sort_workdir_images.sh", "--workdir", workdir,
         "--summary-dir", workdir, "--min-age-hours", "0", *arguments],
        text=True, capture_output=True, check=check,
    )


def plan_rows(path):
    with path.open(newline="") as stream:
        return {row["frame"]: row for row in csv.DictReader(stream, delimiter="\t")}


def add_processed_upload(workdir):
    result = "results_20261206_" + UPLOAD.removeprefix("img_")
    (workdir / result).mkdir()
    put(workdir / "2026-12-06_evening_summary.html",
        f"<tr><td><span class='status-ok'>OK</span></td>"
        f"<td><a href='./{result}/' target='_blank'>log</a></td><td>done</td></tr>\n")


def test_sort_stages_solved_frames_and_optional_catalogs_for_reconciliation(workdir, tmp_path):
    add_processed_upload(workdir)
    source = workdir / UPLOAD
    fit = put(source / "wcs_fd_new.fits.fz")
    sidecars = [put(source / name) for name in ("fd_new.fits.fz.cat", "fd_new.fits.fz.cat.aperture")]
    raw = put(source / "new.fits")
    stage = workdir / "frame_quality" / "review" / UPLOAD
    archive = workdir / "good_wcs_fd_images" / UPLOAD

    preview = sort(workdir, "--keep-catalogs")
    assert str(stage.parent) in preview.stdout and fit.is_file() and not stage.exists()
    sort(workdir, "--keep-catalogs", "--execute")
    assert not source.exists()
    assert (stage / fit.name).is_file() and not archive.exists()
    assert all((stage / path.name).is_file() for path in sidecars)
    assert (workdir / "other_images_to_delete" / UPLOAD / raw.name).is_file()
    manifest, = (workdir / "sort_workdir_images_logs").glob("manifest_*.tsv")
    with manifest.open(newline="") as stream:
        moves = {row["file"]: row for row in csv.DictReader(stream, delimiter="\t")}
    assert moves[fit.name]["source"] == str(source)
    assert moves[fit.name]["destination"] == str(stage)
    assert moves[fit.name]["status"] == "moved"

    assert command(workdir, "discover").stdout.splitlines() == [str(stage / fit.name)]
    measure(workdir, fit)
    measured_verdicts = verdicts(tmp_path / "quality.tsv", [(fit, "KEEP", "clear", "")])
    report = tmp_path / "moves.tsv"
    command(workdir, "reconcile", "--verdicts", measured_verdicts, "--plan", report, "--execute")
    assert not (stage / fit.name).exists() and (archive / fit.name).is_file()
    assert all((archive / path.name).is_file() for path in sidecars)
    assert all(row["status"] == "moved" for row in plan_rows(report).values())


def test_sort_refuses_shared_lock_and_leaves_conflict_source(workdir):
    add_processed_upload(workdir)
    source = put(workdir / UPLOAD / "wcs_fd_pending.fits")
    quality = workdir / "frame_quality"
    with (quality / ".archive_frame_quality.lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        busy = sort(workdir, "--execute", check=False)
    assert busy.returncode == 1 and "quality operation in progress" in busy.stderr
    assert source.is_file() and not (quality / "review").exists()

    destination = quality / "review" / UPLOAD / source.name
    destination.parent.mkdir(parents=True)
    destination.symlink_to("missing")
    failed = sort(workdir, "--execute", check=False)
    assert failed.returncode == 2
    assert source.is_file() and destination.is_symlink()
    manifest, = (workdir / "sort_workdir_images_logs").glob("manifest_*.tsv")
    with manifest.open(newline="") as stream:
        move, = csv.DictReader(stream, delimiter="\t")
    assert move["status"] == "conflict"


def test_sort_only_good_resumes_after_the_solved_files_have_moved(workdir):
    add_processed_upload(workdir)
    source = workdir / UPLOAD
    solved = put(source / "wcs_fd_done.fits")
    raw = put(source / "raw.fits", "original")
    other = put(workdir / "other_images_to_delete" / UPLOAD / raw.name, "existing")
    args = ("--execute", "--only", "GOOD")
    assert sort(workdir, *args, check=False).returncode == 2
    staged = workdir / "frame_quality" / "review" / UPLOAD / solved.name
    assert staged.is_file() and raw.is_file() and other.read_text() == "existing"

    other.unlink()
    sort(workdir, *args)
    assert other.read_text() == "original" and not source.exists()
    assert staged.is_file()


def test_reconcile_retries_catalog_after_its_frame_was_archived(workdir, tmp_path, monkeypatch):
    import archive_quality_queue as queue

    stage = workdir / "frame_quality" / "review" / UPLOAD
    first = put(stage / "wcs_fd_a.fits", "first image")
    catalog = put(stage / "fd_a.fits.cat", "first catalog")
    later = put(stage / "wcs_fd_b.fits", "later image")
    for frame in (first, later):
        measure(workdir, frame)
    cache = verdicts(tmp_path / "verdicts.tsv", [(f, "KEEP", "clear", "") for f in (first, later)])
    arguments = ("--verdicts", cache, "--execute")
    failed = tmp_path / "failed.tsv"
    archive = workdir / "good_wcs_fd_images" / UPLOAD

    def full_on_catalog(source, destination):
        assert source == catalog
        raise OSError(errno.ENOSPC, "No space left on device", destination)

    with monkeypatch.context() as fault:
        fault.setattr(queue, "move_file", full_on_catalog)
        fault.setattr(sys, "argv", ["queue", "reconcile", "--workdir", str(workdir), "--plan", str(failed),
                                    *map(str, arguments)])
        assert queue.main() == 2
    assert {name: row["status"] for name, row in plan_rows(failed).items()} == {
        first.name: "moved", catalog.name: "error", later.name: "not_moved",
    }
    assert (archive / first.name).read_text() == "first image"
    assert catalog.is_file() and later.is_file()

    command(workdir, "reconcile", *arguments, "--plan", tmp_path / "retry.tsv")
    assert (archive / catalog.name).read_text() == "first catalog"
    assert (archive / later.name).read_text() == "later image"
    assert not list(stage.iterdir())


def test_discovery_follows_links_and_retries_only_incomplete_measurements(workdir, tmp_path):
    stage = workdir / "frame_quality" / "review" / UPLOAD
    stage.parent.mkdir()
    linked = tmp_path / "staged_upload"
    linked.mkdir()
    stage.symlink_to(linked, target_is_directory=True)
    quality = workdir / "frame_quality"
    extensions = (".fits", ".fit", ".fts", ".fits.fz", ".fit.fz", ".fts.fz")
    expected = [put(stage / ("wcs_fd_unmeasured" + extension)) for extension in extensions]
    stale = put(quality / "rejected" / "low_elevation" / "wcs_fd_stale.fits")
    missing = put(workdir / "good_wcs_fd_images" / UPLOAD / "wcs_fd_missing.fits")
    fresh = put(stage / "wcs_fd_fresh.fits")
    gated = put(stage / "wcs_fd_gated.fits")
    visually_bad = put(quality / "review" / "transparency" / "bad" / "wcs_fd_bad.fits")
    (stage / "wcs_fd_filelink.fits").symlink_to(fresh)
    measure(workdir, stale, status="GEOMETRY_ONLY", center_alt="12")
    measure(workdir, stale, status="GEOMETRY_ONLY")
    measure(workdir, missing, moon_separation="NA")
    measure(workdir, fresh)
    measure(workdir, gated, status="GEOMETRY_ONLY", center_alt="12")
    measure(workdir, visually_bad, moon_separation="NA")
    expected.extend((missing, stale))

    with (quality / ".archive_frame_quality.lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        busy = command(workdir, "discover", check=False)
        assert busy.returncode == 2 and "Archive is busy" in busy.stderr
        discovered = command(workdir, "discover", "--with-upload", "--lock-fd", str(stream.fileno()),
                             pass_fds=(stream.fileno(),))
    assert discovered.stdout.splitlines() == [f"{frame}\t{UPLOAD}" for frame in sorted(expected)]


def test_discovery_blocks_duplicate_and_conflicting_upload_identity(workdir):
    first = put(workdir / "frame_quality" / "review" / UPLOAD / "wcs_fd_repeated.fits")
    second = put(workdir / "good_wcs_fd_images" / "img_other" / first.name)
    duplicate = command(workdir, "discover", check=False)
    assert duplicate.returncode == 2 and "Duplicate frame" in duplicate.stderr
    assert not duplicate.stdout
    second.unlink()
    measure(workdir, first, img_dir="img_other")
    conflict = command(workdir, "discover", check=False)
    assert conflict.returncode == 2 and "Conflicting uploads" in conflict.stderr
    assert not conflict.stdout


def test_reconcile_reclassifies_without_promoting_unreviewed_former_rejects(workdir, tmp_path):
    quality = workdir / "frame_quality"
    review = quality / "review"
    reject = quality / "rejected"
    archive = workdir / "good_wcs_fd_images" / UPLOAD
    keep = put(review / UPLOAD / "wcs_fd_keep.fits")
    demote = put(archive / "wcs_fd_demote.fits")
    former_reject = put(reject / "clouds" / "wcs_fd_previously_rejected.fits")
    mate = put(review / "reviewed_bad_mate" / "wcs_fd_mate.fits")
    followup = put(review / UPLOAD / "wcs_fd_followup.fits")
    unmeasured = put(archive / "wcs_fd_unmeasured.fits")
    human_good = put(review / "transparency" / "good" / "wcs_fd_human_good.fits")
    human_bad = put(reject / "clouds" / "bad" / "wcs_fd_human_bad.fits")
    old_bad = put(reject / "sorted_as_bad" / "wcs_fd_old_human_bad.fits")
    for frame in (keep, demote, former_reject, mate, followup, human_good, human_bad, old_bad):
        measure(workdir, frame)
    evidence = "review_evidence=wcs_fd_reference.fits"
    classifications = verdicts(tmp_path / "quality.tsv", [
        (keep, "KEEP", "clear", ""), (demote, "REJECT", "clouds", ""),
        (former_reject, "KEEP", "clear", ""), (mate, "REJECT", "reviewed_bad_mate", evidence),
        (followup, "REVIEW", "nearby_bad_uploads", ""),
        (human_good, "KEEP", "sorted_as_good", ""), (human_bad, "KEEP", "clear", ""),
        (old_bad, "KEEP", "clear", ""),
    ])
    preview = tmp_path / "plan.tsv"
    command(workdir, "reconcile", "--verdicts", classifications, "--plan", preview)
    plans = plan_rows(preview)
    assert plans[former_reject.name]["to"] == str(review / "reassess_reject")
    assert plans[former_reject.name]["verdict"] == "KEEP"
    assert plans[human_good.name]["to"] == str(archive)
    assert plans[human_bad.name]["status"] == "retained"
    assert all(path.is_file() for path in (keep, demote, former_reject, mate, followup, unmeasured, human_good, human_bad))

    executed = tmp_path / "execute.tsv"
    command(workdir, "reconcile", "--verdicts", classifications, "--plan", executed, "--execute")
    assert (archive / keep.name).is_file() and not keep.exists()
    assert (reject / "clouds" / demote.name).is_file() and not demote.exists()
    assert (review / "reassess_reject" / former_reject.name).is_file() and not former_reject.exists()
    assert (review / UPLOAD / unmeasured.name).is_file() and not unmeasured.exists()
    assert (reject / "reviewed_bad_mate" / mate.name).is_file() and not mate.exists()
    assert (review / "nearby_bad_uploads" / followup.name).is_file() and not followup.exists()
    assert human_good.is_file() and human_bad.is_file() and old_bad.is_file()
    moved = plan_rows(executed)[mate.name]
    assert (moved["status"], moved["reason"], moved["details"]) == ("moved", "reviewed_bad_mate", evidence)

    retried = tmp_path / "retry.tsv"
    command(workdir, "reconcile", "--verdicts", classifications, "--plan", retried, "--execute")
    assert plan_rows(retried)[former_reject.name]["status"] == "pending"
    assert not (archive / former_reject.name).exists()


def test_old_reviews_and_rejections_do_not_bypass_visual_review(workdir, tmp_path):
    quality = workdir / "frame_quality"
    review = quality / "review"
    rejected = quality / "rejected"
    frames = [put(review / "high_airmass" / f"wcs_fd_high_{index}.fits") for index in range(11)]
    moon = put(rejected / "moon" / "wcs_fd_moon.fits")
    for path in [*frames, moon]:
        measure(workdir, path)
    classifications = verdicts(tmp_path / "quality.tsv", [
        *((frame, "KEEP", "clear", "") for frame in frames),
        (moon, "REJECT", "moon_separation", "moon_separation=20"),
    ])

    for iteration in range(2):
        output = tmp_path / f"moves_{iteration}.tsv"
        command(workdir, "reconcile", "--verdicts", classifications, "--plan", output, "--execute")
        rows = plan_rows(output)
        for path in frames:
            assert (review / "reassess_review" / path.name).is_file()
            assert rows[path.name]["status"] == ("moved" if iteration == 0 else "pending")
        assert not list((workdir / "good_wcs_fd_images").iterdir())
        assert moon.is_file() and rows[moon.name]["status"] == "retained"
        assert rows[moon.name]["reason"] == "moon_separation"


def test_unknown_upload_remains_pending_and_returns_error(workdir, tmp_path):
    quality = workdir / "frame_quality"
    pending = put(quality / "review" / "sky_structure" / "wcs_fd_untracked.fits")
    discovery = command(workdir, "discover", check=False)
    assert discovery.returncode == 2 and "original upload" in discovery.stderr

    empty = put(tmp_path / "quality.tsv", "")
    output = tmp_path / "moves.tsv"
    result = command(workdir, "reconcile", "--verdicts", empty, "--plan", output, "--execute", check=False)
    assert result.returncode == 2 and pending.is_file()
    assert plan_rows(output)[pending.name]["status"] == "unresolved"


def test_reconcile_applies_visual_decisions_after_global_conflict_check(workdir, tmp_path):
    quality = workdir / "frame_quality"
    good = put(quality / "review" / "clouds" / "good" / "wcs_fd_good.fits")
    gated = put(quality / "review" / "clouds" / "good" / "wcs_fd_gated.fits")
    bad = put(quality / "review" / "clouds" / "bad" / "wcs_fd_bad.fits")
    measure(workdir, good)
    measure(workdir, gated, center_alt="13")
    archive = workdir / "good_wcs_fd_images" / UPLOAD
    archive.mkdir()
    conflict = archive / good.name
    conflict.symlink_to("missing")
    labels = quality / "labels.txt"
    classifications = verdicts(tmp_path / "quality.tsv", [(good, "KEEP", "sorted_as_good", "")])
    arguments = ("--verdicts", classifications, "--execute", "--apply-visual")

    result = command(workdir, "reconcile", *arguments, "--plan", tmp_path / "failed.tsv", check=False)
    assert result.returncode == 2 and not labels.exists()
    assert good.is_file() and gated.is_file() and bad.is_file()
    conflict.unlink()

    reported = tmp_path / "moves.tsv"
    command(workdir, "reconcile", *arguments, "--plan", reported)
    assert conflict.is_file() and bad.is_file()
    assert (quality / "rejected" / "low_elevation" / gated.name).is_file()
    assert not good.exists() and not gated.exists()
    rows = plan_rows(reported)
    assert rows[good.name]["status"] == rows[gated.name]["status"] == "moved"
    assert rows[bad.name]["status"] == "labeled"
    assert dict(line.split("\t")[:2] for line in labels.read_text().splitlines()) == {
        good.name: "good", gated.name: "good", bad.name: "bad",
    }


def test_reconcile_preflights_all_destinations_and_records_conflict(workdir, tmp_path):
    stage = workdir / "frame_quality" / "review" / UPLOAD
    regular = put(stage / "wcs_fd_a.fits")
    conflict = put(stage / "wcs_fd_b.fits")
    for path in (regular, conflict):
        measure(workdir, path)
    archive = workdir / "good_wcs_fd_images" / UPLOAD
    archive.mkdir()
    (archive / conflict.name).symlink_to("missing")
    cache = verdicts(tmp_path / "quality.tsv", [(path, "KEEP", "clear", "") for path in (regular, conflict)])
    output = tmp_path / "moves.tsv"
    tried = command(workdir, "reconcile", "--verdicts", cache, "--plan", output, "--execute", check=False)

    assert tried.returncode == 2
    assert regular.is_file() and conflict.is_file()
    assert not (archive / regular.name).exists() and (archive / conflict.name).is_symlink()
    moves = plan_rows(output)
    assert moves[regular.name]["status"] == "not_moved"
    assert moves[conflict.name]["status"] == "conflict"
