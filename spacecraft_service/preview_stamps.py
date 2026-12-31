"""Survey image stamps for checking measured positions by eye.

make_preview() resamples two discovery and two reference exposures onto one
tangent-plane grid centered midway between the two measured positions, north
up and east left.  The stamps hold survey data only, without marks or text.
Cubic B-spline weights soften them slightly (sigma 0.6 pixel) but neither move
sources nor put dark rings around sharp stars.  Every stamp is stretched by
its own sky level and noise, so equal tones are not equal magnitudes.
"""

import io
import math
import re

import numpy as np
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.wcs import WCS
from PIL import Image
from scipy.ndimage import map_coordinates

SCALE = 5.9  # arcsec per grid pixel, about one camera pixel
SIDE = 49  # grid pixels across a stamp, more if the two positions need it
MARGIN = 8  # grid pixels kept between a measured position and the edge
ZOOM = 2  # two display samples per detector pixel


def _grid(ra, dec, ends):
    """Return the stamp side, both marks and the RA, Dec of every display pixel."""
    first, second = SkyCoord(ra, dec, unit="deg")
    center = first.directional_offset_by(
        first.position_angle(second), first.separation(second) / 2
    )
    # With CRPIX 0 and origin 1, pixel coordinates are offsets from the center.
    plane = WCS(naxis=2)
    plane.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    plane.wcs.crval = [center.ra.deg, center.dec.deg]
    plane.wcs.cdelt = [-SCALE / 3600, SCALE / 3600]
    plane.wcs.crpix = [0, 0]

    # Size using both ends, but mark only the two reported midpoints.
    points = np.column_stack([ra, dec])
    if ends:
        points = np.vstack((points, ends))
    offsets = plane.wcs_world2pix(points, 1).T  # west, north
    scale = SCALE
    if ends and np.abs(offsets).max() + MARGIN > 2 * SIDE:
        # Bound the stored image size even for rapid inter-frame motion.
        factor = min(4, math.ceil(np.abs(offsets).max()/(2 * SIDE - MARGIN)))
        scale *= factor
        plane.wcs.cdelt = [-scale / 3600, scale / 3600]
        offsets /= factor
    reach = np.abs(offsets).max() + MARGIN
    if not reach <= 2 * SIDE:  # also refuses NaN
        raise ValueError("the measured positions are too far apart")
    side = max(SIDE, 2 * math.ceil(reach) + 1)
    marks = np.round(0.5 + offsets.T[:2] * [1, -1] / side, 5).tolist()

    steps = (np.arange(side * ZOOM) + 0.5) / ZOOM - side / 2  # pixel centers
    west, south = np.meshgrid(steps, steps)
    return side, scale, marks, plane.wcs_pix2world(west, -south, 1)


def _render(frame, ra, dec):
    """Return one exposure, resampled at the given sky positions, as a grayscale image."""
    with fits.open(frame["path"]) as hdus:
        hdu = next(
            (h for h in hdus if h.header["NAXIS"] == 2 and hasattr(h, "section")),
            None,
        )
        if hdu is None:
            raise ValueError("no two-dimensional image")
        wcs = WCS(hdu.header)
        if not wcs.has_celestial:
            raise ValueError("no celestial WCS")
        x, y = wcs.all_world2pix(ra, dec, 0)
        dx, dy = frame.get("shift", (0, 0))
        x, y = x + dx, y + dy

        # Two more pixels on each side hold the full reach of the spline.
        left, bottom = (int(np.floor(v.min())) - 2 for v in (x, y))
        right, top = (int(np.ceil(v.max())) + 3 for v in (x, y))
        width, height = hdu.header["NAXIS1"], hdu.header["NAXIS2"]
        if min(left, bottom) < 0 or right > width or top > height:
            raise ValueError("the stamp is not entirely inside the image")
        data = np.array(hdu.section[bottom:top, left:right], dtype=float)

    if not np.isfinite(data).all():
        raise ValueError("the stamp has invalid pixels")
    sky, faint = np.percentile(data, [50, 16])
    noise = sky - faint  # stars hardly affect the faint side
    if not noise > 0:
        raise ValueError("the stamp has no sky noise")

    # Unfiltered cubic spline weights are never negative, hence no ringing.
    stamp = map_coordinates(data, [y - bottom, x - left], order=3, prefilter=False)
    black = sky - 1.5 * noise
    white = max(np.percentile(stamp, 99.5), sky + 25 * noise)
    tone = np.arcsinh((stamp - black) / (3 * noise))
    tone /= np.arcsinh((white - black) / (3 * noise))
    pixels = np.rint(255 * np.clip(tone, 0, 1)).astype(np.uint8)
    return Image.fromarray(pixels)


def encode_webp(image):
    """Encode the display samples once, using lossless WebP."""
    output = io.BytesIO()
    image.save(output, "WEBP", lossless=True, method=6)
    return output.getvalue()


def make_preview(pair):
    """Return (entry, images) for one pair of measured discovery exposures.

    pair has id, field, camera, two science frames (path, utc, ra_deg, dec_deg,
    snr, mag, mpc) and two references (path, utc).  Any frame may have a shift
    [dx, dy] in raw image pixels to add to its zero-based WCS position.

    entry is the ledger description.  Its side counts grid pixels of scale
    arcsec, and marks are the two measured positions as fractions of the stamp
    from the top left corner.  images maps each src name to its image bytes.

    ValueError is raised unless all four stamps can be made in full, and
    KeyError if the pair lacks a field.
    """
    science, references = pair["science"], pair["references"]
    if len(science) != 2 or len(references) != 2:
        raise ValueError("a pair needs two science and two reference frames")
    if len({frame["path"] for frame in [*science, *references]}) != 4:
        raise ValueError("the four frames must be different images")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", pair["id"]):
        raise ValueError("the id is not a plain file name")
    keys = "ra_deg", "dec_deg", "snr", "mag"
    measured = np.array([[f[key] for key in keys] for f in science], dtype=float)
    if not np.isfinite(measured).all():
        raise ValueError("a measured position, SNR or magnitude is not a number")
    ends = [p for frame in science for p in frame.get("trail", {}).get("endpoints_deg", [])]
    side, scale, marks, (ra, dec) = _grid(*measured[:, :2].T, ends)

    entry = {
        "field": pair["field"],
        "camera": pair["camera"],
        "id": pair["id"],
        "scale": scale,
        "side": side,
        "science": [],
        "references": [],
    }
    images = {}
    for group, frames in (("science", science), ("references", references)):
        for number, frame in enumerate(frames, 1):
            name = f"{pair['id']}-{group[0]}{number}.webp"
            try:
                images[name] = encode_webp(_render(frame, ra, dec))
            except Exception as error:
                # An OSError would quote the private path, so give its type only.
                known = isinstance(error, ValueError)
                reason = error if known else type(error).__name__
                raise ValueError(f"{name}: {reason}") from error
            item = {"utc": frame["utc"], "src": name, "marks": marks}
            if "camera" in frame:
                item["camera"] = frame["camera"]
            if group == "science":
                item["snr"] = float(frame["snr"])
                item["mag"] = float(frame["mag"])
                item["mpc"] = frame["mpc"]
                for key in ("timing", "trail"):
                    if key in frame:
                        item[key] = frame[key]  # stripped at publication
            entry[group].append(item)
    return entry, images
