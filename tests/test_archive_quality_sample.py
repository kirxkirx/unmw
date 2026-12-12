import csv
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


def test_registered_draw_is_excluded_before_review(tmp_path, sample_fixture):
    _, _, add = sample_fixture
    for name in ("first", "second", "third"):
        add(name)
    previous, current = tmp_path / "previous", tmp_path / "current"
    make(sample_fixture, previous, "--count", "2", "--remember")
    make(sample_fixture, current, "--count", "2")
    picked = {row["frame"] for row in table(previous / "key.tsv")}
    remaining = {row["frame"] for row in table(current / "key.tsv")}
    assert len(picked) == 2 and len(remaining) == 1 and picked.isdisjoint(remaining)


SCRIPT = Path(__file__).resolve().parents[1] / "archive_quality_sample.py"


@pytest.fixture
def sample_fixture(tmp_path):
    workdir = tmp_path / "workdir"
    quality = workdir / "frame_quality"
    archive = workdir / "good_wcs_fd_images"
    quality.mkdir(parents=True)
    archive.mkdir()
    verdicts = tmp_path / "replay" / "verdicts.tsv"
    verdicts.parent.mkdir()

    def add(name, verdict="KEEP", reason="clear", upload=None, location=None,
            evidence="", label=None, camera="TTU1"):
        upload = upload or f"img_{name}"
        frame = f"wcs_fd_{name}.fits"
        source = workdir / (location or f"good_wcs_fd_images/{upload}") / frame
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("FITS fixture")
        with verdicts.open("a") as stream:
            print(frame, upload, verdict, reason, camera, name, evidence, sep="\t", file=stream)
        with (quality / "measurements.txt").open("a") as stream:
            print(f"img_dir={upload} frame={frame} jd=2461350.8 site_lon=-101.9 "
                  "center_alt=30 center_ra=210 center_dec=40", file=stream)
        if label:
            with (quality / "labels.txt").open("a") as stream:
                print(frame, label, "2026-12-07", sep="\t", file=stream)
        return source

    return workdir, verdicts, add


def invoke(*args, check=True):
    return subprocess.run([sys.executable, "-B", SCRIPT, *args], check=check, capture_output=True, text=True)


def make(sample_fixture, output, *args):
    workdir, verdicts, _ = sample_fixture
    return invoke("make", "--workdir", workdir, "--verdicts", verdicts,
                  "--output", output, "--seed", "15", *args)


def operation(command, sample, *args, check=True):
    return invoke(command, "--sample", sample, *args, check=check)


def table(path):
    with path.open() as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def test_reviewers_use_config_beside_scripts_from_another_directory(tmp_path, sample_fixture, monkeypatch):
    workdir, _, add = sample_fixture
    frame = add("cloud", "REVIEW", "sky_structure", location="frame_quality/review/sky_structure")
    sample = tmp_path / "sample"
    make(sample_fixture, sample)

    install = tmp_path / "installed unmw"
    install.mkdir()
    for name in ("archive_quality_sample.py", "review_archive_frames.py", "archive_move_file.py", "nmw_coord_lib.py"):
        shutil.copyfile(SCRIPT.parent / name, install / name)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "local_config.sh").write_text("exit 1\n")
    viewer = install / "site data" / "vast" / "pgfv"
    viewer.parent.mkdir(parents=True)
    viewer.write_text('#!/bin/sh\n[ "$1" = -- ] && [ -f "$2" ] || exit 1\nexit 150\n')
    viewer.chmod(0o755)
    (install / "local_config.sh").write_text(
        'echo "Loading site config"\n'
        'DATA_PROCESSING_ROOT="site data"\n'
        'VAST_REFERENCE_COPY="$DATA_PROCESSING_ROOT/vast"\n'
    )

    subprocess.run([sys.executable, install / SCRIPT.name, "review", "--sample", sample], check=True)
    assert [row["label"] for row in table(sample / "results.tsv")] == ["bad"]
    subprocess.run([sys.executable, install / "review_archive_frames.py", "--workdir", workdir,
                    "review", "--pass", "primary"], check=True)
    assert (frame.parent / "bad" / frame.name).is_file()


def test_make_respects_strata_prior_samples_and_uploads(tmp_path, sample_fixture):
    workdir, _, add = sample_fixture
    sky = add("sky", "REVIEW", "sky_structure", location="frame_quality/review/sky_structure")
    mate = add("mate", "REVIEW", "reviewed_bad_mate", evidence="review_evidence=earlier.fits")
    nearby = add("nearby", "REVIEW", "nearby_bad_uploads", camera="TTU2")
    uniform = add("uniform", "REVIEW", "transparency", evidence="median_cell_deficit=0.31 relative_patch_mag=0.04")
    transparent = add("transparency", "REVIEW", "transparency",
                      evidence="median_cell_deficit=0.33 patch_deficit=0.534")
    options = {add("first", upload="img_pair").name, add("second", upload="img_pair").name}
    add("override", label="good")
    add("ledger_bad", label="bad")
    add("stage", "REVIEW", "sky_structure", location="frame_quality/review/sky_structure/bad")
    add("quarantine", location="frame_quality/rejected/clouds")
    add("reject", "REJECT", "clouds")
    prior_frame = add("old")
    legacy = tmp_path / "old"
    (legacy / "clear").mkdir(parents=True)
    prior_table = legacy / "cloud_key.tsv"
    prior_table.write_text(f"sample\tframe\n01A\t{prior_frame.name}\n")
    (legacy / "clear" / "01A.fits").symlink_to("obsolete_source.fits")
    cleared = add("cleared", label="good")
    with (workdir / "frame_quality" / "labels.txt").open("a") as stream:
        print(cleared.name, "none", "2026-12-07", sep="\t", file=stream)

    sample = tmp_path / "sample"
    result = make(sample_fixture, sample, "--count", "15", "--prior-sample", prior_table)
    assert "7 independent uploads" in result.stderr
    key = table(sample / "key.tsv")
    selected = {row["frame"]: row for row in key}
    assert set(selected) - options == {p.name for p in (sky, mate, nearby, uniform, transparent, cleared)}
    assert len(set(selected) & options) == 1
    assert selected[uniform.name]["stratum"] == "uniform_transparency"
    assert selected[transparent.name]["stratum"] == "transparency"
    assert selected[mate.name]["evidence"] == "review_evidence=earlier.fits"
    assert selected[nearby.name]["camera"] == "TTU2"
    assert len({row["upload"] for row in key}) == len(key)
    assert all(row["observing_night_jd"] == "2461350" and row["galactic_latitude_deg"] for row in key)
    assert all(row["prior_labels"] == "[]" for row in key)
    assert all((sample / "frames" / (row["sample_id"] + ".fits")).readlink() == Path(row["source"]) for row in key)
    assert {p.name for p in (sample / "frames").iterdir()} == {f"{n:04}.fits" for n in range(1, 8)}
    assert table(sample / "results.tsv") == []

    repeated = tmp_path / "repeated"
    make(sample_fixture, repeated, "--count", "15", "--prior-sample", prior_table)
    assert table(repeated / "key.tsv") == key
    only_new = tmp_path / "only-new"
    make(sample_fixture, only_new, "--count", "15", "--prior-sample", sample)
    assert set(row["frame"] for row in table(only_new / "key.tsv")) == {prior_frame.name, *(options - set(selected))}


def test_review_resume_undo_score_and_export(tmp_path, sample_fixture):
    workdir, _, add = sample_fixture
    for suffix in ("a", "b", "c"):
        add(suffix)
    sample = tmp_path / "sample"
    make(sample_fixture, sample, "--count", "3")
    entry = table(sample / "key.tsv")[2]
    source = Path(entry["source"])
    relocated = workdir / "frame_quality" / "review" / "sky_structure" / source.name
    relocated.parent.mkdir(parents=True)
    source.rename(relocated)

    viewer = tmp_path / "pgfv"
    viewer.write_text("""#!/bin/sh
[ "$1" = -- ] || exit 1
case "${2##*/}" in
  0001.fits) exit 0 ;;
  0002.fits) exit 150 ;;
  0003.fits) exit 1 ;;
esac
exit 2
""")
    viewer.chmod(0o755)
    result = operation("review", sample, "--viewer", viewer, check=False)
    assert result.returncode == 2
    assert "0003 remains pending" in result.stderr
    assert "wcs_fd_" not in result.stdout + result.stderr
    assert (sample / "frames" / "0003.fits").readlink() == relocated
    assert [(row["sample_id"], row["label"]) for row in table(sample / "results.tsv")] == [
        ("0001", "good"), ("0002", "bad"),
    ]
    assert operation("labels", sample, check=False).stdout == ""
    scored = operation("score", sample).stdout
    assert "ordinary_keep\t3\t1\t1\t1" in scored

    operation("undo", sample, "0001")
    assert not (sample / "scored.tsv").exists()
    viewer.write_text("#!/bin/sh\nexit 0\n")
    result = operation("review", sample, "--viewer", viewer)
    assert "0001.fits" in result.stdout and "0003.fits" in result.stdout and "0002.fits" not in result.stdout
    key = table(sample / "key.tsv")
    labels = {row["frame"]: label for row, label in zip(key, ("good", "bad", "good"))}
    assert dict(line.split("\t") for line in operation("labels", sample).stdout.splitlines()) == labels
    assert "ordinary_keep\t3\t2\t1\t0" in operation("score", sample).stdout
    output = tmp_path / "exported"
    operation("export", sample, "--output", output)
    assert {(label, item.name) for label in ("good", "bad") for item in (output / label).glob("*.fits")} == {
        (label, frame) for frame, label in labels.items()
    }
    assert (output / "good" / relocated.name).readlink() == relocated
    assert not (workdir / "frame_quality" / "labels.txt").exists()


def test_recheck_preserves_conflicting_observations_without_export(tmp_path, sample_fixture):
    _, _, add = sample_fixture
    frame = add("compare", label="good")
    old = tmp_path / "old"
    (old / "patchy").mkdir(parents=True)
    (old / "patchy" / "02B.fits").symlink_to(frame)
    prior_key = old / "cloud_key.tsv"
    prior_key.write_text(f"sample\tframe\n02B\t{frame.name}\n")
    sample = tmp_path / "recheck"
    make(sample_fixture, sample, "--recheck", frame.name, "--prior-sample", prior_key)
    key, = table(sample / "key.tsv")
    assert key["kind"] == "recheck" and key["stratum"] == "recheck"
    assert [(row["label"], Path(row["source"]).name) for row in json.loads(key["prior_labels"])] == [
        ("good", "labels.txt:1"), ("patchy", "02B.fits"),
    ]
    viewer = tmp_path / "pgfv"
    viewer.write_text("#!/bin/sh\nexit 150\n")
    viewer.chmod(0o755)
    operation("review", sample, "--viewer", viewer)
    operation("score", sample)
    result, = table(sample / "scored.tsv")
    assert result["label"] == "bad"
    assert result["acceptability_disagreement"] == result["appearance_disagreement"] == "yes"
    assert "Recheck batches" in operation("labels", sample, check=False).stderr


def test_lock_interrupt_and_replaced_source_leave_sample_pending(tmp_path, sample_fixture):
    _, _, add = sample_fixture
    source = add("protect")
    sample = tmp_path / "sample"
    make(sample_fixture, sample)
    viewer = tmp_path / "pgfv"
    viewer.write_text("#!/bin/sh\nkill -INT \"$PPID\"\n")
    viewer.chmod(0o755)
    with (sample / ".sample.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "sample is busy" in operation("review", sample, "--viewer", viewer, check=False).stderr
    interrupted = operation("review", sample, "--viewer", viewer, check=False)
    assert interrupted.returncode == 130
    assert table(sample / "results.tsv") == []

    source.write_text("A different FITS at the same pathname")
    viewer.write_text("#!/bin/sh\nexit 0\n")
    result = operation("review", sample, "--viewer", viewer, check=False)
    assert result.returncode == 2 and "Source FITS changed" in result.stderr
    assert table(sample / "results.tsv") == []
