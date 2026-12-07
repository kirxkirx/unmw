#!/usr/bin/env python3
"""Cache conclusive archive geometry rejects before doing source extraction."""

import argparse
from collections import Counter
from fnmatch import fnmatchcase
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

from review_archive_frames import filename_component, geometry

try:
    from astropy.io import fits
    from astropy.wcs import WCS
    import numpy as np
except (ImportError, OSError, ValueError) as exc:
    OPTIONAL_IMPORT_ERROR = str(exc)
else:
    OPTIONAL_IMPORT_ERROR = ""


# VaST src/archive_frame_quality.c samples every eighth row and column from FITS pixel (1, 1).
SKY_SAMPLE_STEP = 8
GEOMETRY_COLUMNS = (
    ("target_alt_deg", "center_alt", 3, -90, 90),
    ("target_airmass", "center_airmass", 4, 0, 40),
    ("sun_alt_deg", "sun_alt", 3, -90, 90),
    ("moon_alt_deg", "moon_alt", 3, -90, 90),
    ("moon_illuminated_fraction", "moon_illumination", 4, 0, 1),
    ("moon_target_separation_deg", "moon_separation", 3, 0, 180),
    ("moon_sky_brightening_mag", "moon_sky_brightening", 4, 0, math.inf),
)
SITE_KEYS = (
    ("SITELAT", "SITELONG"), ("LAT-OBS", "LONG-OBS"), ("OBSLAT", "OBSLONG"),
    ("LATITUDE", "LONGITUD"), ("OBSGEO-B", "OBSGEO-L"),
)


def finite(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Nonfinite value {value!r}")
    return result


def header_number(header, *keys, default=None):
    for key in keys:
        try:
            return finite(header[key])
        except (KeyError, TypeError, ValueError):
            continue
    return default


def header_angle(value):
    text = str(value).strip()
    suffix = text[-1:].upper()
    direction = 1
    if suffix in ("N", "S", "E", "W"):
        direction = -1 if suffix in ("S", "W") else 1
        text = text[:-1].strip()
    if text.startswith("-"):
        direction *= -1
    parts = text.lstrip("+-").replace(":", " ").replace(",", " ").split()
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"Cannot read site angle {value!r}")
    degrees, minutes, seconds = [finite(part) for part in parts] + [0.0] * (3 - len(parts))
    if not (degrees >= 0 and 0 <= minutes < 60 and 0 <= seconds < 60):
        raise ValueError(f"Cannot read site angle {value!r}")
    return direction * (degrees + minutes / 60 + seconds / 3600)


def observing_site(header, setting):
    if setting != "header":
        lat, lon, height = (finite(value) for value in setting.split(","))
        return lat, lon, height, "option"

    for lat_key, lon_key in SITE_KEYS:
        if lat_key not in header or lon_key not in header:
            continue
        latitude, longitude = header_angle(header[lat_key]), header_angle(header[lon_key])
        if abs(latitude) > 90 or abs(longitude) > 360:
            continue
        for key in ("SITEELEV", "ALT-OBS", "OBSALT", "OBSGEO-H"):
            height = header_number(header, key)
            if height is not None and -500 < height < 10000:
                return latitude, longitude, height, "header"
        return latitude, longitude, 0.0, "header"
    raise ValueError("No observing site in FITS header")


def frame_center(header, width, height):
    projection = (header["CTYPE1"], header["CTYPE2"])
    if projection not in (("RA---TAN", "DEC--TAN"), ("RA---TAN-SIP", "DEC--TAN-SIP")):
        raise ValueError(f"Unsupported FITS projection {projection!r}")

    # Select the same cards as VaST's TAN/TAN-SIP transform. In particular, a
    # complete CD matrix takes precedence over other representations of the scale.
    wcs_header = fits.Header()
    wcs_header["CTYPE1"], wcs_header["CTYPE2"] = projection
    for key in ("CRVAL1", "CRVAL2", "CRPIX1", "CRPIX2"):
        wcs_header[key] = finite(header[key])
    cd_keys = ("CD1_1", "CD1_2", "CD2_1", "CD2_2")
    if all(key in header for key in cd_keys):
        cd = tuple(finite(header[key]) for key in cd_keys)
    else:
        scale_x, scale_y = finite(header["CDELT1"]), finite(header["CDELT2"])
        angle = math.radians(header_number(header, "CROTA2", default=0.0))
        cosine, sine = math.cos(angle), math.sin(angle)
        cd = (scale_x * cosine, -scale_y * sine, scale_x * sine, scale_y * cosine)
    for key, value in zip(cd_keys, cd):
        wcs_header[key] = value
    if projection[0].endswith("-SIP"):
        for axis in ("A", "B"):
            order_key = f"{axis}_ORDER"
            order = int(header[order_key])
            if not 0 <= order <= 9:
                raise ValueError(f"Unsupported FITS SIP order {order}")
            wcs_header[order_key] = order
            for i in range(order + 1):
                for j in range(order + 1 - i):
                    key = f"{axis}_{i}_{j}"
                    if key in header:
                        wcs_header[key] = finite(header[key])
    wcs = WCS(wcs_header)
    ra, dec = wcs.all_pix2world((width + 1) / 2, (height + 1) / 2, 1)
    return finite(ra) % 360, finite(dec)


def command_output(vast, binary, *args):
    result = subprocess.run(
        [vast / "util" / binary, *args], cwd=vast, check=True,
        capture_output=True, text=True, errors="replace", timeout=60,
    )
    return result.stdout


def observing_jd(vast, path):
    output = command_output(vast, "get_image_date", path)
    match = re.search(r"^[ \t]*JD[ \t]+([^\s]+)[ \t]*$", output, re.MULTILINE)
    if not match:
        raise ValueError("VaST get_image_date did not report a Julian date")
    return finite(match[1])


def geometry_measurements(vast, jd, lat, lon, height, ra, dec, extinction, dark_sky):
    output = command_output(vast, "sun_moon", *(str(value) for value in (
        jd, lat, lon, height, ra, dec, extinction, dark_sky,
    )))
    result = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    measured = {}
    for source, column, digits, low, high in GEOMETRY_COLUMNS:
        value = finite(result[source])
        if not low <= value <= high:
            raise ValueError(f"Implausible VaST {source}: {value}")
        measured[column] = (value, digits)
    return measured


def conclusive_reject(row, measured):
    result = geometry(row)
    if result.verdict != "REJECT":
        return False
    # The moonlight model switches to zero when the Moon crosses the horizon.
    if abs(measured["moon_alt"][0]) <= 0.0001 and result.reason in ("moon", "twilight"):
        return False
    # The utilities round JD and ephemeris values before we see them. Defer
    # a boundary case if one unit in the utility's fourth decimal could
    # change its verdict or the reason chosen by the shared policy.
    for shift in (-0.0001, 0.0001):
        shifted = {
            "center_alt": f"{measured['center_alt'][0] + shift:.3f}",
            "sun_alt": f"{measured['sun_alt'][0] + shift:.3f}",
            "moon_separation": f"{max(0, min(180, measured['moon_separation'][0] + shift)):.3f}",
            "moon_sky_brightening": f"{max(0, measured['moon_sky_brightening'][0] + shift):.4f}",
        }
        variant = geometry({**row, **shifted})
        if (variant.verdict, variant.reason) != (result.verdict, result.reason):
            return False
    return True


def sky_statistics(image):
    selection = np.s_[::SKY_SAMPLE_STEP, ::SKY_SAMPLE_STEP]
    if isinstance(image, fits.CompImageHDU):
        sample = image.section[selection]
    else:
        sample = image.data[selection]
    sample = sample.astype(np.float64, copy=True)
    sample *= finite(image.header.get("BSCALE", 1))
    sample += finite(image.header.get("BZERO", 0))
    if not np.isfinite(sample).all():
        raise ValueError("Nonfinite FITS sky sample")
    median = float(np.median(sample))
    return median, 1.4826 * float(np.median(np.abs(sample - median)))


def header_label(header, *keys):
    value = next((header[key] for key in keys if key in header), "unknown")
    return re.sub(r"[\s=]", "_", str(value).strip()) or "unknown"


def geometry_row(path, upload, vast, site, extinction, dark_sky):
    with fits.open(path, memmap=True, do_not_scale_image_data=True) as hdus:
        image = next((hdu for hdu in hdus if hdu.is_image and hdu.header.get("NAXIS", 0)), None)
        if image is None or image.header["NAXIS"] != 2:
            raise ValueError("Expected a two-dimensional FITS image")
        header = image.header
        width, height = header["NAXIS1"], header["NAXIS2"]
        exposure = header_number(header, "EXPTIME", "EXPOSURE")
        if min(width, height) < 100 or exposure is None or exposure <= 0:
            raise ValueError("Invalid FITS dimensions or exposure")
        latitude, longitude, elevation, site_source = observing_site(header, site)
        ra, dec = frame_center(header, width, height)
        jd = observing_jd(vast, path)
        measured = geometry_measurements(vast, jd, latitude, longitude, elevation, ra, dec, extinction, dark_sky)
        row = {
            "img_dir": upload,
            "frame": path.name,
            "status": "GEOMETRY_ONLY",
            "camera": header_label(header, "TELESCOP", "INSTRUME"),
            "object": header_label(header, "OBJECT"),
            "jd": f"{jd:.6f}",
            "exptime": f"{exposure:.3f}",
            "naxis1": width,
            "naxis2": height,
            "site_lat": f"{latitude:.6f}",
            "site_lon": f"{longitude:.6f}",
            "site_height": f"{elevation:.1f}",
            "site_source": site_source,
            "center_ra": f"{ra:.5f}",
            "center_dec": f"{dec:.5f}",
            "extinction": f"{extinction:.3f}",
            "dark_sky": f"{dark_sky:.2f}",
        }
        for key, (value, digits) in measured.items():
            row[key] = f"{value:.{digits}f}"
        for source, key, digits in (("CENTALT", "header_centalt", 3), ("AIRMASS", "header_airmass", 4)):
            value = header_number(header, source)
            row[key] = "NA" if value is None else f"{value:.{digits}f}"
        if not conclusive_reject(row, measured):
            return None
        sky, sigma = sky_statistics(image)
        row.update(sky=f"{sky:.2f}", sky_rate=f"{sky / exposure:.4f}", sky_sigma=f"{sigma:.2f}")
        return row


def camera_settings(path):
    settings = []
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pattern, _, site, extinction, dark_sky = line.split()
        settings.append((pattern, site, finite(extinction), finite(dark_sky)))
    return settings


def write_pending(pending, row):
    destination = pending / f"{row['frame']}.afq"
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=pending, prefix=".geometry-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(" ".join(f"{key}={value}" for key, value in row.items()) + "\n")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("vast", "cameras", "input", "pending"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--uploads", type=Path, help="Optional absolute FITS path to original upload basename TSV")
    args = parser.parse_args()
    paths = [line for line in args.input.read_text().splitlines() if line]
    if not paths:
        return

    def warn(message):
        print(f"WARNING: archive geometry precheck: {message}", file=sys.stderr)

    try:
        if OPTIONAL_IMPORT_ERROR:
            raise ValueError(f"FITS support unavailable ({OPTIONAL_IMPORT_ERROR})")
        vast = args.vast.resolve()
        for binary in ("get_image_date", "sun_moon"):
            if not os.access(vast / "util" / binary, os.X_OK):
                raise ValueError(f"VaST util/{binary} unavailable")
        settings = camera_settings(args.cameras)
        uploads = dict(line.split("\t") for line in args.uploads.read_text().splitlines()) if args.uploads else {}
    except (OSError, ValueError) as exc:
        warn(f"{exc}. Sending frames to full measurement.")
        print(*paths, sep="\n")
        return

    names = Counter(Path(path).name for path in paths)
    for raw_path in paths:
        path = Path(raw_path)
        upload = uploads.get(raw_path, path.parent.name)
        try:
            if not path.is_absolute() or not filename_component(path.name) or not filename_component(upload):
                raise ValueError("Invalid FITS path or upload name")
            if names[path.name] != 1:
                raise ValueError("FITS basename occurs multiple times")
            config = next((entry[1:] for entry in settings if fnmatchcase(upload, entry[0])), None)
            if config is None:
                raise ValueError(f"No camera settings match {upload}")
            row = geometry_row(path, upload, vast, *config)
            if row is not None:
                write_pending(args.pending, row)
                continue
        except Exception as exc:
            # This pass is optional. Native FITS libraries can raise several
            # exception types on partial input. Retry through the normal tool.
            warn(f"{path}: {exc}. Sending frame to full measurement.")
        print(raw_path)


if __name__ == "__main__":
    if os.environ.get("GATEWAY_INTERFACE") or os.environ.get("REQUEST_METHOD"):
        sys.exit("Run this script from a terminal.")
    main()
