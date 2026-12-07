import csv
import fcntl
from pathlib import Path
import subprocess
import sys

import pytest


REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def workdir(tmp_path):
    work = tmp_path / "workdir"
    work.mkdir()
    for directory in ("good_wcs_fd_images", "frame_quality"):
        storage = tmp_path / directory
        storage.mkdir()
        (work / directory).symlink_to(storage, target_is_directory=True)
    measure = tmp_path / "vast" / "util" / "archive_frame_quality"
    measure.parent.mkdir(parents=True)
    measure.write_text("#!/bin/sh\nexit 1\n")
    measure.chmod(0o755)
    return work


def helper(workdir, *args, check=True):
    return subprocess.run(
        [sys.executable, REPO / "review_archive_frames.py", "--workdir", workdir, *args],
        text=True, capture_output=True, check=check,
    )


def classifier(workdir, *args):
    return subprocess.run(
        ["bash", REPO / "archive_frame_quality.sh", "--workdir", workdir,
         "--vast", workdir.parent / "vast", *args],
        text=True, capture_output=True, check=True,
    )


def frame(workdir, suffix, folder, label=None, **fields):
    name = f"wcs_fd_Test_2026-12-06_{suffix}.fits"
    path = workdir / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("FITS fixture")
    row = dict(
        img_dir="img_test", frame=name, camera="TEST", object="Test", status="OK",
        sun_alt="-30", moon_alt="-2", moon_separation="30", moon_sky_brightening="0.75",
        center_alt="15", header_centalt="15", center_airmass="3.8", lim_mag="16",
        fwhm="1.5", elongation="1.1", sky_rate="10", extinction="0.15",
        cell_zp_corr=",".join(["20"] * 9), cell_airmass=",".join(["3.8"] * 9),
        cell_found=",".join(["9/10"] * 9), cells="3x3", cell_sky=",".join(["10"] * 9),
    )
    row.update(fields)
    quality = workdir / "frame_quality"
    with (quality / "measurements.txt").open("a") as stream:
        stream.write(" ".join(f"{key}={value}" for key, value in row.items()) + "\n")
    if label:
        with (quality / "labels.txt").open("a") as stream:
            stream.write(f"{name}\t{label}\t2026-12-06\n")
    return path


def effective_label(workdir, name):
    labels = (workdir / "frame_quality" / "labels.txt").read_text().splitlines()
    return {row.split("\t")[0]: row.split("\t")[1] for row in labels}.get(name, "none")


def test_geometry_cutoffs_override_visual_acceptance_in_regular_run(workdir):
    archive = "good_wcs_fd_images/img_test"
    rejected = {
        "low_elevation": frame(workdir, "alt", archive, "good", center_alt="14.999"),
        "moon_separation": frame(workdir, "sep", archive, "good", moon_separation="29.999"),
        "moon": frame(workdir, "bright", archive, "good", moon_sky_brightening="0.7501"),
    }
    boundary = frame(workdir, "boundary", archive, "good")
    missing = frame(workdir, "missing", archive, "good", moon_separation="NA")
    clear = [frame(workdir, i, archive, moon_sky_brightening="0") for i in range(5)]
    classifier(workdir, "--execute")
    quality = workdir / "frame_quality"
    assert boundary.is_file()
    assert all(path.is_file() for path in clear)
    assert (quality / "review" / "missing_geometry" / missing.name).is_file()
    for reason, path in rejected.items():
        assert not path.exists()
        assert (quality / "rejected" / reason / path.name).is_file()
        assert effective_label(workdir, path.name) == "good"


def test_geometry_only_moves_visual_selections_and_preserves_labels(workdir):
    archive = "good_wcs_fd_images/img_test"
    physical = workdir.parent / "upload_on_other_disk"
    physical.mkdir()
    (workdir / archive).symlink_to(physical, target_is_directory=True)
    visual = frame(workdir, "visual", archive, "good", center_alt="14")
    automatic = frame(workdir, "automatic", archive, center_alt="14")
    staged = frame(workdir, "staged", "frame_quality/review/sky_structure/good", moon_separation="29")
    assert "Geometry rejects: 2" in classifier(workdir, "--geometry-only").stdout
    assert visual.is_file() and staged.is_file()

    classifier(workdir, "--geometry-only", "--execute")
    quality = workdir / "frame_quality"
    assert automatic.is_file()
    assert (quality / "rejected" / "low_elevation" / visual.name).is_file()
    assert (quality / "rejected" / "moon_separation" / staged.name).is_file()
    assert effective_label(workdir, staged.name) == "good"
    manifest, = quality.glob("geometry_moves_*.tsv")
    with manifest.open() as stream:
        assert {row["frame"] for row in csv.DictReader(stream, delimiter="\t")} == {visual.name, staged.name}
    assert "Geometry rejects: 0" in classifier(workdir, "--geometry-only", "--execute").stdout


def test_label_apply_checks_geometry_and_uses_latest_bad_label(workdir):
    low = frame(workdir, "stagedlow", "frame_quality/review/sky_structure/good", center_alt="13")
    ok = frame(workdir, "stagedok", "frame_quality/review/sky_structure/good")
    bad = frame(workdir, "stagedbad", "frame_quality/review/sky_structure/bad", "bad")
    with (workdir / "frame_quality" / "labels.txt").open("a") as stream:
        stream.write(f"{bad.name}\tgood\t2026-12-06\n")
    classifier(workdir, "--execute", "--measure-only")
    assert (workdir / "good_wcs_fd_images" / "img_test" / ok.name).is_file()
    assert (workdir / "frame_quality" / "rejected" / "low_elevation" / low.name).is_file()
    assert effective_label(workdir, bad.name) == "bad"


@pytest.mark.parametrize("status,label", [(0, "good"), (150, "bad")])
def test_pgfv_click_can_be_undone(workdir, status, label):
    source = frame(workdir, "click", "frame_quality/review/sky_structure")
    viewer = workdir.parent / "pgfv"
    viewer.write_text(f"#!/bin/sh\nexit {status}\n")
    viewer.chmod(0o755)
    helper(workdir, "review", "sky_structure", "--viewer", viewer)
    staged = source.parent / label / source.name
    assert staged.is_file() and not source.exists()
    assert effective_label(workdir, source.name) == label

    helper(workdir, "undo")
    assert source.is_file() and not staged.exists()
    assert effective_label(workdir, source.name) == "none"


def test_relabel_and_undo_applied_good_decision(workdir):
    source = frame(workdir, "formerlybad", "frame_quality/review/sky_structure/bad", "bad")
    helper(workdir, "relabel", source.name, "good")
    helper(workdir, "apply-labels", "--execute")
    archived = workdir / "good_wcs_fd_images" / "img_test" / source.name
    assert archived.is_file()

    helper(workdir, "undo", source.name)
    assert not archived.exists() and source.is_file()
    assert effective_label(workdir, source.name) == "bad"
    helper(workdir, "relabel", source.name, "good")
    helper(workdir, "relabel", source.name, "bad")
    assert source.is_file()
    assert effective_label(workdir, source.name) == "bad"


def test_relabel_handles_lock_contention_and_destination_conflict(workdir):
    source = frame(workdir, "busy", "frame_quality/review/sky_structure/bad", "bad")
    lock = workdir / "frame_quality" / ".archive_frame_quality.lock"
    with lock.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        result = helper(workdir, "relabel", source.name, "good", check=False)
        assert result.returncode == 2
        assert "Archive is busy" in result.stderr
        assert source.is_file()

    conflict = source.parent.parent / "good" / source.name
    conflict.parent.mkdir()
    conflict.symlink_to("missing_target")
    result = helper(workdir, "relabel", source.name, "good", check=False)
    assert result.returncode == 2
    assert "Destination already exists" in result.stderr
    assert source.is_file() and conflict.is_symlink()
    assert effective_label(workdir, source.name) == "bad"
