from pathlib import Path
import subprocess
import sys

import pytest

from review_archive_frames import geometry


PRECHECK = Path(__file__).resolve().parents[1] / "archive_geometry_precheck.py"


@pytest.fixture
def backend(tmp_path):
    vast = tmp_path / "vast"
    util = vast / "util"
    util.mkdir(parents=True)
    programs = {
        "get_image_date": """case "$1" in
  *bad_date*) exit 1 ;;
esac
printf '         JD  2461326.57888743\n        _JD 2461326.57889 (rounded)\n'
""",
        "sun_moon": """import sys
ra = round(float(sys.argv[5]))
print('target_alt_deg=' + {101: '14.8000', 103: '14.9995'}.get(ra, '35.0000'))
print('target_airmass=1.7380')
print('sun_alt_deg=' + ('-17.0000' if ra == 102 else '-25.0000'))
print('moon_alt_deg=10.0000')
print('moon_illuminated_fraction=0.65789')
print('moon_target_separation_deg=45.0000')
print('moon_sky_brightening_mag=0.2500')
""",
    }
    for name, body in programs.items():
        program = util / name
        shebang = "/bin/sh" if name == "get_image_date" else sys.executable
        program.write_text(f"#!{shebang}\n{body}")
        program.chmod(0o755)
    cameras = tmp_path / "cameras.txt"
    cameras.write_text("# example\n*Q2* default.sex 34,-102,1020 0.25 20.5\n* default.sex header 0.20 21.0\n")
    return vast, cameras


def write_frame(directory, stem, ra, compressed=False, **cards):
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"wcs_fd_{stem}.fits"
    data = np.full((112, 128), 36000, dtype=np.uint16)
    data[::8, ::8] = 41500
    image = (fits.CompImageHDU if compressed else fits.PrimaryHDU)(data)
    image.header.update({
        "TELESCOP": "Camera Q=example",
        "OBJECT": "A test",
        "EXPTIME": 20.0,
        "LAT-OBS": "33:45:00 N",
        "LONG-OBS": "101:57:30 W",
        "OBSALT": 1009.5,
        "CENTALT": 14.8,
        "AIRMASS": 3.7,
        "CTYPE1": "RA---TAN-SIP",
        "CTYPE2": "DEC--TAN-SIP",
        "CRPIX1": 64.5,
        "CRPIX2": 56.5,
        "CRVAL1": ra,
        "CRVAL2": -5.0,
        "CD1_1": -0.01,
        "CD1_2": 0,
        "CD2_1": 0,
        "CD2_2": 0.01,
        "A_ORDER": 2,
        "B_ORDER": 2,
        "A_0_2": 2e-6,
        "B_2_0": 2e-6,
        **cards,
    })
    if compressed:
        fits.HDUList([fits.PrimaryHDU(), image]).writeto(path)
    else:
        image.writeto(path)
    return path


def run_precheck(tmp_path, backend, paths, uploads=(), no_site=False):
    vast, cameras = backend
    inputs = tmp_path / "inputs.txt"
    inputs.write_text("".join(f"{path}\n" for path in paths))
    pending = tmp_path / "pending"
    pending.mkdir()
    command = [sys.executable]
    if no_site:
        command.append("-S")
    command.extend([
        PRECHECK, "--vast", vast, "--cameras", cameras, "--input", inputs, "--pending", pending,
    ])
    if uploads:
        upload_map = tmp_path / "uploads.tsv"
        upload_map.write_text("".join(f"{path}\t{upload}\n" for path, upload in uploads))
        command.extend(["--uploads", upload_map])
    result = subprocess.run(command, text=True, capture_output=True, check=True)
    return pending, result


def read_pending(pending, frame):
    text = (pending / f"{frame.name}.afq").read_text()
    assert text.endswith("\n") and text.count("\n") == 1
    return dict(item.split("=", 1) for item in text.split())


def test_precheck_caches_only_hard_geometry_rejects(tmp_path, backend):
    upload = tmp_path / "img_observations"
    low = write_frame(upload, "low", 101)
    twilight = write_frame(upload, "twilight", 102)
    boundary = write_frame(upload, "rounding_boundary", 103)
    clear = write_frame(upload, "clear", 104)
    bad_date = write_frame(upload, "bad_date", 101)
    corrupt = upload / "wcs_fd_corrupt.fits"
    corrupt.write_text("not a FITS header")
    pending, result = run_precheck(tmp_path, backend, [low, clear, twilight, boundary, bad_date, corrupt])

    assert result.stdout.splitlines() == [str(path) for path in (clear, boundary, bad_date, corrupt)]
    assert bad_date.name in result.stderr and corrupt.name in result.stderr
    assert {file.name for file in pending.iterdir()} == {f"{path.name}.afq" for path in (low, twilight)}
    row = read_pending(pending, low)
    assert list(row)[:3] == ["img_dir", "frame", "status"]
    assert row == {
        "img_dir": upload.name, "frame": low.name, "status": "GEOMETRY_ONLY",
        "camera": "Camera_Q_example", "object": "A_test", "jd": "2461326.578887",
        "exptime": "20.000", "naxis1": "128", "naxis2": "112", "site_lat": "33.750000",
        "site_lon": "-101.958333", "site_height": "1009.5", "site_source": "header",
        "center_ra": "101.00000", "center_dec": "-5.00000", "extinction": "0.200",
        "dark_sky": "21.00", "center_alt": "14.800", "center_airmass": "1.7380",
        "sun_alt": "-25.000", "moon_alt": "10.000", "moon_illumination": "0.6579",
        "moon_separation": "45.000", "moon_sky_brightening": "0.2500",
        "header_centalt": "14.800", "header_airmass": "3.7000",
        "sky": "41500.00", "sky_rate": "2075.0000", "sky_sigma": "0.00",
    }
    assert geometry(row).reason == "low_elevation"
    assert geometry(read_pending(pending, twilight)).reason == "twilight"


def test_compressed_fits_uses_original_upload_for_camera_settings(tmp_path, backend):
    frame = write_frame(tmp_path / "review" / "retry", "compressed", 101, compressed=True)
    pending, result = run_precheck(tmp_path, backend, [frame], uploads=[(frame, "img_original_Q2")])

    assert result.stdout == "" and result.stderr == ""
    row = read_pending(pending, frame)
    assert row["img_dir"] == "img_original_Q2"
    assert row["site_source"] == "option"
    assert row["site_lat"] == "34.000000" and row["site_lon"] == "-102.000000"
    assert row["extinction"] == "0.250" and row["dark_sky"] == "20.50"
    assert row["sky"] == "41500.00" and row["sky_rate"] == "2075.0000"


def test_missing_fits_libraries_fall_back_without_writing(tmp_path, backend):
    frame = tmp_path / "wcs_fd_input.fits"
    pending, result = run_precheck(tmp_path, backend, [frame], no_site=True)

    assert result.stdout.splitlines() == [str(frame)]
    assert "FITS support unavailable" in result.stderr
    assert not list(pending.iterdir())


def test_sorter_staging_through_geometry_stellar_failure_and_retry(tmp_path, backend, monkeypatch):
    vast, _ = backend
    monkeypatch.setenv("AFQ_GEOMETRY_PYTHON", sys.executable)
    workdir = tmp_path / "work"
    quality = workdir / "frame_quality"
    stage = quality / "review" / "img_new"
    low = write_frame(stage, "low", 101)
    retry = write_frame(stage, "retry", 100)
    others = [write_frame(stage, f"ready{i}", 100) for i in range(5)]
    extractor = vast / "util" / "archive_frame_quality"
    extractor.write_text("""#!/bin/sh
name=${1##*/}
echo "$name" >> calls
case "$name" in *retry*) test -e recover || exit 1 ;; esac
printf 'frame=%s status=OK camera=test object=Field center_alt=35 moon_separation=55 moon_sky_brightening=0 sun_alt=-25 center_airmass=1.7 lim_mag=16 sky_rate=10 fwhm=2 elongation=1 extinction=0.2 cells=3x3 cell_zp_corr=20,20,20,20,20,20,20,20,20 cell_airmass=1,1,1,1,1,1,1,1,1 cell_found=9/10,9/10,9/10,9/10,9/10,9/10,9/10,9/10,9/10,9/10 cell_sky=10,10,10,10,10,10,10,10,10\\n' "$name"
""")
    extractor.chmod(0o755)
    cmd = ["bash", str(PRECHECK.with_name("archive_frame_quality.sh")), "--workdir", str(workdir),
           "--vast", str(vast), "--execute"]
    first = subprocess.run(cmd, text=True, capture_output=True)
    assert first.returncode == 2, (first.stdout, first.stderr)
    assert set((vast / "calls").read_text().splitlines()) == {p.name for p in [retry, *others]}
    archive = workdir / "good_wcs_fd_images" / stage.name
    assert all((archive / p.name).is_file() for p in others)
    assert (quality / "rejected" / "low_elevation" / low.name).is_file()
    assert retry.is_file() and not (archive / retry.name).exists()
    (vast / "recover").touch()
    subprocess.run(cmd, text=True, capture_output=True, check=True)
    assert (archive / retry.name).is_file()
    assert (vast / "calls").read_text().splitlines().count(retry.name) == 2
    assert not list((quality / "pending").glob("*.err"))
