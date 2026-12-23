import csv
import errno
import fcntl
import os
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


def classifier(workdir, *args, check=True):
    return subprocess.run(
        ["bash", REPO / "archive_frame_quality.sh", "--workdir", workdir,
         "--vast", workdir.parent / "vast", *args],
        text=True, capture_output=True, check=check,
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


def test_full_label_ledger_keeps_visual_decision_staged(workdir, monkeypatch):
    import review_archive_frames as review

    quality = workdir / "frame_quality"
    archive = workdir / "good_wcs_fd_images"
    source = frame(workdir, "clicked", "frame_quality/review/clouds/good")
    ledger = quality / "labels.txt"
    history = "wcs_fd_previous.fits\tgood\t2026-12-01\n"
    ledger.write_text(history)
    write = os.write

    def partial_append(fd, data):
        if os.fstat(fd).st_size == len(history):
            return write(fd, data[:8])
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as fault:
        fault.setattr(os, "write", partial_append)
        with pytest.raises(OSError, match="No space left"):
            review.apply_labels(archive, quality, True)
    assert ledger.read_text() == history
    assert source.is_file() and not (archive / "img_test" / source.name).exists()

    review.apply_labels(archive, quality, True)
    assert (archive / "img_test" / source.name).is_file()
    assert effective_label(workdir, source.name) == "good"


def test_geometry_cutoffs_override_visual_acceptance_in_regular_run(workdir):
    archive = "good_wcs_fd_images/img_test"
    rejected = {
        "low_elevation": frame(workdir, "alt", archive, "good", center_alt="14.999"),
        "moon_separation": frame(workdir, "sep", archive, "good", moon_separation="29.999"),
        "moon": frame(workdir, "bright", archive, "good", moon_sky_brightening="0.7501"),
        "twilight": frame(workdir, "twilight", archive, "good", sun_alt="-17.999"),
    }
    boundary = frame(workdir, "boundary", archive, "good", sun_alt="-18")
    missing = frame(workdir, "missing", archive, "good", moon_separation="NA")
    clear = [frame(workdir, i, archive, moon_sky_brightening="0") for i in range(5)]
    result = classifier(workdir, "--execute", check=False)
    assert result.returncode == 2, (result.stdout, result.stderr)  # missing geometry retry uses a failing fixture
    quality = workdir / "frame_quality"
    assert boundary.is_file()
    assert all(path.is_file() for path in clear)
    assert (quality / "review" / "img_test" / missing.name).is_file()
    assert (quality / "pending" / (missing.name + ".afq.err")).is_file()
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
    review = helper(workdir, "review", "sky_structure", "--viewer", viewer)
    assert f'review_archive_frames.py --workdir {workdir} undo' in review.stdout
    staged = source.parent / label / source.name
    assert staged.is_file() and not source.exists()
    assert effective_label(workdir, source.name) == label

    helper(workdir, "undo")
    assert source.is_file() and not staged.exists()
    assert effective_label(workdir, source.name) == "none"


@pytest.mark.parametrize("left,right,expected", [
    ("KEEP clear", "KEEP clear", "KEEP"),
    ("KEEP clear", "REVIEW transparency", "KEEP"),
    ("KEEP clear", "REVIEW few_field_frames", "KEEP"),
    ("KEEP clear", "REVIEW sky_structure", "REVIEW"),
    ("KEEP clear", "REVIEW nearby_bad_uploads", "REVIEW"),
    ("REVIEW transparency", "REVIEW sky_structure", "REVIEW"),
    ("KEEP clear", "REJECT low_elevation", "REJECT"),
    ("REVIEW nearby_bad_uploads", "REJECT clouds", "REJECT"),
    ("REJECT patchy_extinction", "REJECT low_elevation", "REJECT"),
])
def test_ttu_automatic_pair_routing(left, right, expected):
    from archive_quality_context import Verdict, route_pairs
    from archive_quality_queue import Frame

    rows = [Verdict(name, "img_test", *result.split(), "QHY600M-TTU2", "Test", "")
            for name, result in (("a", left), ("b", right))]
    frames = {row.name: Frame(Path(row.name), "staged", row.upload) for row in rows}
    for order in (rows, rows[::-1]):
        routed = list(route_pairs(order, frames, {}))
        assert [row.verdict for row in routed] == [expected, expected]
        for before, after in zip(order, routed):
            if before.verdict != expected:
                assert f"individual={before.verdict}/{before.reason}" in after.details
            else:
                assert before == after


def test_ttu_altitude_veto_waits_for_companion_and_survives_rerun(workdir):
    folder = "frame_quality/review/img_test"
    quality = workdir / "frame_quality"
    low = frame(workdir, "low", folder, camera="QHY600M-TTU1", center_alt="14.99", status="GEOMETRY_ONLY")
    classifier(workdir, "--execute")
    assert low.is_file()
    other = frame(workdir, "boundary", folder, camera="QHY600M-TTU1", center_alt="15")
    for _ in range(2):
        classifier(workdir, "--execute")
        assert (quality / "rejected" / "low_elevation" / low.name).is_file()
        assert (quality / "rejected" / "rejected_companion" / other.name).is_file()
        assert effective_label(workdir, other.name) == "none"


def test_ttu_resume_partial_review_transfer_keeps_both_pending(workdir):
    quality = workdir / "frame_quality"
    first = frame(workdir, "a", "frame_quality/review/sky_structure", camera="QHY600M-TTU2")
    second = frame(workdir, "b", "frame_quality/review/img_test", camera="QHY600M-TTU2")
    classifier(workdir, "--execute")
    assert first.is_file()
    assert (quality / "review" / "review_companion" / second.name).is_file()
    assert not (quality / "labels.txt").read_text()


def setup_observer(workdir, monkeypatch):
    archive = workdir.parent / "Archive"
    archive.mkdir()
    config = workdir.parent / "archive.conf"
    config.write_text(f"WORKDIR={workdir}\nARCHIVE={archive}\nVAST_DIR={workdir.parent}/vast\n"
                      f"MOUNTS=(/)\nSUMMARY_DIR={workdir}\n")
    monkeypatch.setenv("UNMW_ARCHIVE_CONFIG", str(config))
    viewer = workdir.parent / "vast" / "pgfv"
    # Use one scripted viewer exit per invocation. 130 simulates a terminal interrupt.
    viewer.write_text('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\necho "$2" >> viewed\n'
                      'read -r status < keys || exit 1\nsed -i 1d keys\nexit "$status"\n')
    viewer.chmod(0o755)
    return archive


def observe(workdir, keys, menu, check=True):
    (workdir.parent / "vast" / "keys").write_text("".join(f"{k}\n" for k in keys))
    return subprocess.run([REPO / "review_images"], text=True, input=menu, capture_output=True, check=check, timeout=15)


def test_review_images_undo_resume_and_split_decisions(workdir, monkeypatch):
    archive = setup_observer(workdir, monkeypatch)
    folder = "frame_quality/review/transparency"
    a, b = [frame(workdir, k, folder, camera="QHY600M-TTU1") for k in ("a", "b")]
    other = frame(workdir, "unknown", folder)
    stale = frame(workdir, "old", folder + "/bad", "bad", camera="QHY600M-TTU1")
    session = observe(workdir, [150, 130, 0, 130, 0, 150], "URUF")
    viewed = (workdir.parent / "vast" / "viewed").read_text().splitlines()
    assert viewed == [str(p) for p in (a, b, a, b, b, b)]
    assert "archive 1 and permanently delete 1" in session.stdout
    messages = ["F received", "Checking saved decisions", "Archiving accepted images",
                "Permanently deleting rejected images", "Archived 1 FITS"]
    positions = [session.stdout.index(message) for message in messages]
    assert positions == sorted(positions)
    assert list(archive.iterdir()) == [archive / a.name]
    assert effective_label(workdir, a.name) == "good" and effective_label(workdir, b.name) == "bad"
    assert not list(workdir.rglob(b.name))
    assert not (b.parent / "bad" / b.name).exists()
    assert stale.exists() and other.exists()
    assert not (workdir / "frame_quality" / ".review_session").exists()


def test_review_images_disconnect_cron_and_early_finish(workdir, monkeypatch):
    archive = setup_observer(workdir, monkeypatch)
    a, b, c = [frame(workdir, k, "frame_quality/review/sky_structure", camera="QHY600M-TTU2")
               for k in ("a", "b", "c")]
    assert "Session saved" in observe(workdir, [0, 150, 1], "").stdout
    classifier(workdir, "--execute", "--finalize-ttu", archive)
    assert (a.parent / "good" / a.name).is_file() and (b.parent / "bad" / b.name).is_file()
    assert not list(archive.iterdir())
    (archive / a.name).write_text("existing")
    conflict = observe(workdir, [], "F", check=False)
    assert "already exists" in conflict.stderr
    assert "F received" in conflict.stdout and "Checking saved decisions" in conflict.stdout
    assert "Archiving accepted images" not in conflict.stdout
    assert "Permanently deleting rejected images" not in conflict.stdout
    assert (archive / a.name).read_text() == "existing"
    assert (b.parent / "bad" / b.name).is_file()
    (archive / a.name).unlink()
    observe(workdir, [], "F")
    assert (archive / a.name).is_file() and c.exists()
    assert not (b.parent / "bad" / b.name).exists()
    assert effective_label(workdir, c.name) == "none"


def test_daily_ttu_workflow(workdir, monkeypatch):
    archive = setup_observer(workdir, monkeypatch)
    summary = workdir / "night_summary.html"
    quality = workdir / "frame_quality"
    common = dict(camera="QHY600M-TTU1", moon_sky_brightening="0")
    for i in range(6):
        frame(workdir, f"ref{i}", "good_wcs_fd_images/img_ref", "good", img_dir="img_ref", **common)

    def upload(key, status="OK", comment="done", count=2, camera="TTUQ1b1x1"):
        name = f"img_2026-12-21_Test_{camera}_{key}"
        result = "results_20261221_" + name[4:]
        (workdir / result).mkdir()
        with summary.open("a") as stream:
            stream.write(f"<tr><td><span class='status-ok'>{status}</span></td>"
                         f"<td><a href='./{result}/' target='_blank'>log</a></td><td>{comment}</td></tr>\n")
        source = workdir / name
        source.mkdir()
        (source / "raw.fits").write_text("raw")
        (source / "catalog.cat").write_text("catalog")
        images = []
        for i in range(count):
            alt = "14.9" if key == "low" and i == 0 else "15"
            images.append(frame(workdir, f"{key}{i}", name, img_dir=name, center_alt=alt, **common))
        for p in source.iterdir():
            os.utime(p, (1, 1))
        return source, images

    good, accepted = upload("clear")
    low, rejected = upload("low")
    other, _ = upload("failure", "ERROR", "passing clouds", 0)
    noref, _ = upload("noref", "ERROR", "ERROR: too few refereence images for the field", 0)
    single, _ = upload("incomplete", count=1)
    unknown, _ = upload("other", camera="Different")
    old = workdir / "other_images_to_delete" / "existing"
    old.parent.mkdir()
    old.touch()
    pending = frame(workdir, "pending", "frame_quality/review/transparency", camera="QHY600M-TTU1")
    def daily(*args):
        return subprocess.run([REPO / "archive_images.sh", *args], text=True, capture_output=True, timeout=20)

    preview = daily("--check")
    assert preview.returncode == 0 and "PERMANENT DELETION" in preview.stdout
    assert good.exists() and other.exists()
    conflict = archive / accepted[0].name
    conflict.write_text("previous")
    failed = daily()
    assert failed.returncode == 2 and "already exists" in failed.stderr, (failed.stdout, failed.stderr)
    assert conflict.read_text() == "previous"
    assert all((quality / "automatic" / "reject" / p.name).is_file() for p in rejected)
    conflict.unlink()
    for _ in range(2):
        result = daily()
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert sorted(p.name for p in archive.iterdir()) == sorted(p.name for p in accepted)
        assert not any(p.exists() for p in (good, low, other, noref))
        assert all(p.exists() for p in (old, pending, single, unknown))
        assert (workdir / "no_reference_image" / noref.name / "raw.fits").exists()
        assert not list((quality / "automatic").glob("*/*.fits"))
        assert not list((quality / "review").glob("img_*/*.fits"))


def test_ttu_reconciliation_between_clicks_leaves_second_vote_independent(workdir):
    quality = workdir / "frame_quality"
    common = dict(camera="QHY600M-TTU1", jd="2461001.1", center_ra="100", center_dec="5",
                  site_lon="0", moon_sky_brightening="0")
    first, second = [frame(workdir, key, "frame_quality/review/img_test", **common) for key in ("a", "b")]
    classifier(workdir, "--execute")
    pending = quality / "review" / "few_field_frames"
    assert (pending / first.name).is_file() and (pending / second.name).is_file()
    viewer = workdir.parent / "pgfv"
    viewer.write_text(f'#!/bin/sh\ncase "$2" in *{first.name}) exit 150;; *) exit 1;; esac\n')
    viewer.chmod(0o755)
    review = helper(workdir, "review", "--viewer", viewer, check=False)
    assert "remains pending" in review.stderr
    assert (pending / "bad" / first.name).is_file()

    # New baselines now make the unclicked exposure look clear.
    for i in range(6):
        frame(workdir, f"ref{i}", "good_wcs_fd_images/img_ref", "good", img_dir="img_ref", **common)
    classifier(workdir, "--execute")
    assert (pending / second.name).is_file()
    assert effective_label(workdir, second.name) == "none"
    viewer.write_text("#!/bin/sh\nexit 0\n")
    helper(workdir, "review", "--viewer", viewer)
    classifier(workdir, "--execute")
    assert (workdir / "good_wcs_fd_images" / "img_test" / second.name).is_file()
    assert (pending / "bad" / first.name).is_file()
    assert effective_label(workdir, first.name) == "bad"
    assert effective_label(workdir, second.name) == "good"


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


def test_uniform_loss_and_independent_clear_nights(workdir):
    archive = "good_wcs_fd_images/img_test"
    common = dict(moon_sky_brightening="0", center_ra="100", center_dec="5", site_lon="0")
    for i in range(8):
        frame(workdir, f"reference{i}", archive, "good", jd=str(2461000.1 + i // 2), **common)
    own_night = "2461001.1"
    uniform = frame(workdir, "uniform", archive, jd=own_night, cell_zp_corr=",".join(["19"] * 9),
                    cell_found=",".join(["3/10"] * 9), lim_mag="14.5", **common)
    patchy = frame(workdir, "patchy", archive, jd=own_night, cell_zp_corr=",".join(["18"] * 4 + ["20"] * 5),
                   **common)
    twilight = frame(workdir, "day", archive, "good", sun_alt="-16", jd=own_night, **common)
    classifier(workdir)
    quality = workdir / "frame_quality"
    verdicts, = quality.glob("verdicts_*.tsv")
    with verdicts.open() as stream:
        rows = {row[0]: row for row in csv.reader(stream, delimiter="\t")}
    assert rows[uniform.name][2:4] == ["REVIEW", "transparency"]
    assert "relative_patch_mag=0.000" in rows[uniform.name][6]
    assert "visual_reference_nights=3" in rows[uniform.name][6]
    assert "clear_reference=wcs_fd_Test" in rows[uniform.name][6]
    assert rows[patchy.name][2:4] == ["REJECT", "clouds"]
    assert rows[twilight.name][2:4] == ["REJECT", "twilight"]


def test_mild_uniform_pair_needs_registered_agreeing_exposures(workdir):
    common = dict(
        moon_sky_brightening="0", center_ra="100", center_dec="5", site_lon="0",
        center_alt="35", header_centalt="35", cells="6x4",
        cell_airmass=",".join(["1.7"] * 24), cell_found=",".join(["9/10"] * 24),
        cell_sky=",".join(["100"] * 24),
    )

    def exposure(name, upload, jd, zp, label=None, **overrides):
        return frame(
            workdir, name, f"good_wcs_fd_images/{upload}", label,
            **dict(common, img_dir=upload, jd=str(jd), cell_zp_corr=",".join([zp] * 24)) | overrides,
        )

    for i in range(10):
        exposure(f"baseline{i}", f"img_baseline{i}", 2461000.1 + i, "20.00")
    first = 2461010.1

    def pair(name, mate_delta=0.0005, target_overrides=None, **mate_overrides):
        upload = f"img_{name}"
        target = exposure(f"{name}_a", upload, first, "19.89", **(target_overrides or {}))
        mate = exposure(f"{name}_b", upload, first + mate_delta, "19.89", **mate_overrides)
        return target, mate

    good, mate = pair("stable")
    bad_mate_target, bad_mate = pair("bad_mate", label="bad")
    poor_pointing, _ = pair("poor_pointing", center_ra="100.5")
    delayed, _ = pair("delayed", mate_delta=0.004)
    drifting, _ = pair("drifting", cell_zp_corr=",".join(["19.87"] * 12 + ["19.91"] * 12))
    sky = ",".join(str(100 + 10 * (-1) ** (i % 6 + i // 6)) for i in range(24))
    cloudy, _ = pair("cloudy", cell_sky=sky, target_overrides={"cell_sky": sky})
    high_moon, geometry_reject = pair("high_moon", moon_separation="29")
    unpaired = exposure("unpaired", "img_unpaired", first, "19.89")

    classifier(workdir)
    verdicts, = (workdir / "frame_quality").glob("verdicts_*.tsv")
    with verdicts.open() as stream:
        rows = {row[0]: row for row in csv.reader(stream, delimiter="\t")}
    for target, other in ((good, mate), (mate, good)):
        assert rows[target.name][2:4] == ["KEEP", "uniform_transparency_pair"]
        assert f"uniform_pair_mate={other.name}" in rows[target.name][6]
        assert "primary=REVIEW/transparency" in rows[target.name][6]
    for target in (bad_mate_target, poor_pointing, delayed, drifting, cloudy, high_moon, unpaired):
        assert rows[target.name][2:4] == ["REVIEW", "transparency"]
    assert rows[bad_mate.name][2:4] == ["REJECT", "sorted_as_bad"]
    assert rows[geometry_reject.name][2:4] == ["REJECT", "moon_separation"]


def tile_pattern(level, amplitude=0):
    return ",".join(str(level + amplitude * (-1) ** (x + y)) for y in range(4) for x in range(6))


def spatial_frame(workdir, name, night, sky, zp, label=None, **overrides):
    upload = "img_" + name
    fields = dict(img_dir=upload, cells="6x4", cell_sky=sky, cell_zp_corr=zp,
                  cell_found=",".join(["40/40"] * 24), cell_airmass=tile_pattern(1.5),
                  center_airmass="1.5", center_ra="100", center_dec="5", center_alt="45",
                  header_centalt="45", exptime="20", moon_sky_brightening="0", site_lon="0",
                  jd=str(2461000.1 + night))
    return frame(workdir, name, f"good_wcs_fd_images/{upload}", label, **(fields | overrides))


def test_repeated_sky_structure_requires_registered_independent_nights(workdir):
    flat_zp = tile_pattern(20)
    for i in range(6):
        night = i // 3
        spatial_frame(workdir, f"ref{i}", night, tile_pattern(1000, 8), flat_zp)
        # The median of a structured and a flat night can match by chance.
        spatial_frame(workdir, f"single{i}", night, tile_pattern(1000, 16 * night), flat_zp, camera="SINGLE")
    structured = tile_pattern(1000, 15)
    accepted = spatial_frame(workdir, "matched", 2, structured, flat_zp)
    waiting = [
        spatial_frame(workdir, "too_early", 1, structured, flat_zp),
        spatial_frame(workdir, "wrong_pointing", 2, structured, flat_zp, center_ra="101"),
        spatial_frame(workdir, "wrong_exposure", 2, structured, flat_zp, exptime="30"),
        spatial_frame(workdir, "high_airmass", 2, structured, flat_zp, center_airmass="2.1"),
        spatial_frame(workdir, "invalid_airmass", 2, structured, flat_zp, center_airmass="1oops"),
        spatial_frame(workdir, "missing_cell", 2, structured, flat_zp.replace("20", "NA", 1)),
        spatial_frame(workdir, "opposite", 2, tile_pattern(1000, -15), flat_zp),
        spatial_frame(workdir, "unsupported", 2, structured, flat_zp, camera="SINGLE"),
    ]
    classifier(workdir)
    report, = (workdir / "frame_quality").glob("verdicts_*.tsv")
    with report.open() as stream:
        rows = {r[0]: r for r in csv.reader(stream, delimiter="\t")}
    assert rows[accepted.name][2:4] == ["KEEP", "repeated_sky_structure"]
    assert "matched_sky_supporting_nights=2" in rows[accepted.name][6]
    assert "primary=REVIEW/sky_structure" in rows[accepted.name][6]
    assert all(rows[p.name][2] == "REVIEW" for p in waiting)


def test_cloud_rejection_requires_coincident_sky_and_stellar_structure(workdir):
    def gradient_with_patches(amplitude):
        # The smooth gradient contributes to the field-relative loss, but drops
        # out of the residual span used to detect coincident patches.
        return ",".join(str(19.7 + 0.05 * (x - 2.5) - amplitude * (-1) ** (x + y))
                        for y in range(4) for x in range(6))

    for i in range(8):
        spatial_frame(workdir, f"clear{i}", i // 3, tile_pattern(1000), tile_pattern(20))
        spatial_frame(workdir, f"crowded{i}", i // 3, tile_pattern(1000, 40), tile_pattern(20, -0.14), camera="CROWDED")
    sky = tile_pattern(1000, 40)
    losses = tile_pattern(19.7, -0.14)
    cloudy = spatial_frame(workdir, "patches", 4, sky, losses)
    moderate = spatial_frame(workdir, "moderate", 4, sky, gradient_with_patches(0.075))
    human = spatial_frame(workdir, "visual", 4, sky, losses, "good")
    waiting = [
        spatial_frame(workdir, "uniform_dust", 4, sky, tile_pattern(19.7)),
        spatial_frame(workdir, "uniform_in_crowded_field", 4, sky, losses, camera="CROWDED"),
        spatial_frame(workdir, "positive_correlation", 4, sky, tile_pattern(19.7, 0.14)),
        spatial_frame(workdir, "weak_stellar_loss", 4, sky, tile_pattern(19.7, -0.04)),
        spatial_frame(workdir, "weak_patches", 4, sky, gradient_with_patches(0.05)),
        spatial_frame(workdir, "smooth_sky", 4, tile_pattern(1000), losses),
        spatial_frame(workdir, "unmeasured", 4, sky, "bad," + losses.split(",", 1)[1]),
    ]
    classifier(workdir)
    report, = (workdir / "frame_quality").glob("verdicts_*.tsv")
    with report.open() as stream:
        rows = {r[0]: r for r in csv.reader(stream, delimiter="\t")}
    assert rows[cloudy.name][2:4] == ["REJECT", "patchy_extinction"]
    assert "cloud_sky_zp_corr=-1.0000" in rows[cloudy.name][6]
    assert "primary=REVIEW/transparency" in rows[cloudy.name][6]
    assert rows[moderate.name][2:4] == ["REJECT", "patchy_extinction"]
    assert "cloud_zp_span_mag=0.1716" in rows[moderate.name][6]
    assert rows[human.name][2:4] == ["KEEP", "sorted_as_good"]
    assert all(rows[p.name][2:4] == ["REVIEW", "transparency"] for p in waiting)


def test_review_index_refreshes_after_measurement_replacement(workdir, monkeypatch):
    import review_archive_frames as review

    source = frame(workdir, "cache", "frame_quality/review/transparency")
    quality = workdir / "frame_quality"
    index = review.MeasurementIndex(quality)
    reads = []
    original = review.read_measurements

    def count_reads(directory):
        reads.append(directory)
        return original(directory)

    monkeypatch.setattr(review, "read_measurements", count_reads)
    assert index.get(source.name)[1].verdict == "KEEP"
    assert index.get(source.name)[1].verdict == "KEEP"
    cache = quality / "measurements.txt"
    replacement = quality / "replacement"
    replacement.write_text(cache.read_text().replace("sun_alt=-30", "sun_alt=-17"))
    replacement.replace(cache)
    assert index.get(source.name)[1].reason == "twilight"
    assert reads == [quality, quality]


def test_followup_uses_two_independent_primary_uploads_and_preserves_visual_decisions(tmp_path):
    from archive_quality_context import contextual_verdicts, primary_review_origins

    rows, measurements, decisions = [], [], {}

    def add(name, upload, minutes, verdict, label="none", ra="359", camera="A"):
        rows.append([name, upload, verdict, "transparency" if verdict == "REVIEW" else "clear", camera, "field", ""])
        measurements.append(dict(frame=name, status="OK", jd=str(2461000.5 + minutes / 1440), center_ra=ra, center_dec="0",
                                 site_lon="0", center_alt="35", sun_alt="-25", moon_separation="45",
                                 moon_sky_brightening="0"))
        decisions[name] = label

    add("a", "first", -14, "REVIEW", "bad")
    add("b", "second", 11, "REVIEW", "bad", "1")
    add("mate", "first", -13, "KEEP")
    add("target", "third", 0, "KEEP")
    add("uniform", "uniform_upload", 0, "REVIEW")
    rows[-1][-1] = "uniform_pair_mate=compatible"
    add("repeated", "structured_upload", 0, "REVIEW")
    rows[-1][3] = "sky_structure"
    rows[-1][-1] = "matched_sky_nights=3"
    add("human", "fourth", -1, "KEEP", "good")
    add("distant", "fifth", 0, "KEEP", ra="80")
    add("late", "sixth", 80, "KEEP")
    add("othercam", "seventh", 0, "KEEP", camera="B")
    add("secondary", "secondary", 1, "REVIEW", "good")
    add("old_followup", "legacy", 80, "KEEP", "bad")
    add("legacy_mate", "legacy", 81, "KEEP")
    with (tmp_path / "moves_1.tsv").open("w") as stream:
        stream.write("time\tframe\tfrom\tto\tverdict\treason\n")
        for name, reason in (("a", "transparency"), ("b", "sky_structure"),
                             ("secondary", "nearby_bad_uploads"), ("old_followup", "reviewed_bad_mate")):
            stream.write(f"then\t{name}\told\t/quality/review/{reason}\tREVIEW\t{reason}\n")
    origins = primary_review_origins(tmp_path)

    def judged():
        return {r[0]: r for r in contextual_verdicts(rows, decisions, origins, measurements)}

    result = judged()
    assert result["mate"][2:4] == ("REJECT", "reviewed_bad_mate")
    assert "review_evidence=a" in result["mate"][6]
    assert "primary=KEEP/clear" in result["mate"][6]
    decisions["mate"] = "good"
    assert judged()["mate"][2:4] == ("KEEP", "sorted_as_good")
    assert result["target"][2:4] == ("REVIEW", "nearby_bad_uploads")
    assert "review_evidence=a,b" in result["target"][6]
    assert result["uniform"][2:4] == ("REVIEW", "nearby_bad_uploads")
    assert result["repeated"][2:4] == ("REVIEW", "nearby_bad_uploads")
    assert result["human"][3] == "sorted_as_good"
    assert all(result[name][2] == "KEEP" for name in ("distant", "late", "othercam", "legacy_mate"))
    add("mixed", "second", 12, "REVIEW", "good")
    origins.add("mixed")
    assert judged()["target"][2] == "KEEP"
    assert judged()["uniform"][2:4] == ("KEEP", "uniform_transparency_pair")
    assert judged()["repeated"][2:4] == ("KEEP", "repeated_sky_structure")
    (tmp_path / "label_sources.tsv").write_text("2026-12-07\ta\tnone\tbad\t/samples/batch\n")
    assert "a" not in primary_review_origins(tmp_path)


def test_measured_clouds_preserve_followup_without_a_click():
    from archive_quality_context import contextual_verdicts

    rows = []
    measurements = []

    def add(name, upload, minute, verdict, reason="clear", evidence=""):
        rows.append((name, upload, verdict, reason, "A", "field", evidence))
        measurements.append(dict(frame=name, status="OK", jd=2461000.5 + minute / 1440, center_ra=10,
                                 center_dec=0, site_lon=0, center_alt=45, sun_alt=-30,
                                 moon_separation=60, moon_sky_brightening=0))

    add("cloud1", "one", -5, "REVIEW", "transparency", "cloud_sky_zp_corr=-0.91")
    add("cloud2", "two", 8, "REVIEW", "transparency", "cloud_sky_zp_corr=-0.85")
    add("direct", "one", -4, "KEEP")
    add("nearby", "three", 0, "KEEP")
    add("reviewed", "two", 9, "REVIEW", "sky_structure")
    add("refitted", "four", 60, "KEEP")
    add("refitted_mate", "four", 61, "KEEP")
    labels = {"refitted": "bad"}
    origins = {"refitted", "reviewed"}

    def judge():
        return {r[0]: r for r in contextual_verdicts(rows, labels, origins, measurements)}

    before = judge()
    assert before["direct"][2:4] == ("REJECT", "reviewed_bad_mate")
    assert "review_evidence=cloud1" in before["direct"][6]
    assert before["nearby"][2:4] == ("REVIEW", "nearby_bad_uploads")
    assert "review_evidence=cloud1,cloud2" in before["nearby"][6]
    assert before["refitted_mate"][2:4] == ("REJECT", "reviewed_bad_mate")
    labels["reviewed"] = "good"
    assert judge()["nearby"][2] == "KEEP"  # the second upload now has a human good review
    labels["cloud1"] = "good"
    after = judge()
    assert after["cloud1"][2:4] == ("KEEP", "sorted_as_good")
    assert after["direct"][2] == "KEEP"
