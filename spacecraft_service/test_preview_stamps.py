"""Tests of preview_stamps on synthetic noisy TAN-SIP images.

Run from the UNMW checkout with python3 -m unittest spacecraft_service.test_preview_stamps
"""

import copy
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from PIL import Image

from spacecraft_service.preview_stamps import SCALE, SIDE, ZOOM, _grid, make_preview

DEC = 34.0205
COS = np.cos(np.radians(DEC))
GRID = SCALE / 3600  # degrees per grid pixel

# A slow source crosses RA 0 between field stars.  Peaks are for sky noise 10.
FIRST, SECOND = (359.998, DEC - 0.0005), (0.002, DEC + 0.0005)
NORTH = (0.0, DEC + 12 * GRID)
EAST = (10 * GRID / COS, DEC)
FAINT = (360 - 8 * GRID / COS, DEC - 10 * GRID)
FIELD = [(NORTH, 2000), (EAST, 1500), (FAINT, 80)]


def survey_header(angle, parity=-1):
    """Return a rotated or mirrored WCS where SIP moves the field by 1-3 pixels."""
    step = 5.85 / 3600
    cos, sin = step * np.cos(np.radians(angle)), step * np.sin(np.radians(angle))
    header = fits.Header()
    header.update({
        "CTYPE1": "RA---TAN-SIP", "CTYPE2": "DEC--TAN-SIP",
        "CRVAL1": 0.2, "CRVAL2": 34.1, "CRPIX1": 250.0, "CRPIX2": 200.0,
        "CD1_1": parity * cos, "CD1_2": -sin, "CD2_1": parity * sin, "CD2_2": cos,
        "A_ORDER": 2, "A_2_0": 2e-4, "A_0_2": 1e-4,
        "B_ORDER": 2, "B_2_0": 1e-4, "B_0_2": 2e-4,
    })
    return header


def near(stamp, mark):
    """Return the peak tone within 4 grid pixels of a mark, and the distance
    in grid pixels from the mark to the centroid of the light found there."""
    image = np.asarray(Image.open(io.BytesIO(stamp)).convert("L"), dtype=float)
    size = len(image)
    rows, columns = (np.mgrid[:size, :size] + 0.5) / ZOOM
    dx, dy = columns - mark[0] * size / ZOOM, rows - mark[1] * size / ZOOM
    tones = np.where(np.hypot(dx, dy) < 4, image, 0)
    light = np.clip(tones - 100, 0, None) + 1e-9
    return tones.max(), np.hypot((light * dx).sum(), (light * dy).sum()) / light.sum()


class PreviewTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.pair = {
            "id": "rg-001",
            "field": "Aur-06",
            "camera": "Q2",
            "science": [
                {
                    "path": self.write(name, angle, sources=[(position, 400)]),
                    "utc": utc,
                    "ra_deg": position[0],
                    "dec_deg": position[1],
                    "snr": 25.5,
                    "mag": 13.2,
                    "mpc": f"V line at {utc}\nv line at {utc}",
                }
                for name, angle, position, utc in (
                    ("s1.fits", 10, FIRST, "2026-12-28T01:50:14.878Z"),
                    ("s2.fits.fz", 13, SECOND, "2026-12-28T01:52:20.120Z"),
                )
            ],
            "references": [
                {
                    "path": self.write("r1.fits", 100),
                    "utc": "2024-01-05T03:10:00.000Z",
                },
                {
                    "path": self.write("r2.fits.fz", 215, parity=1),
                    "utc": "2024-01-05T03:12:00.000Z",
                },
            ],
        }

    def path(self, name):
        return os.path.join(self.folder, name)

    def write(self, name, angle, parity=-1, sources=(), shift=(0, 0)):
        """Write an exposure of the field stars and sources, moved by shift."""
        header = survey_header(angle, parity)
        rows, columns = np.mgrid[:400, :500]
        data = np.random.default_rng(angle).normal(1000, 10, rows.shape)
        for position, peak in [*FIELD, *sources]:
            x, y = WCS(header).all_world2pix(*position, 0)
            radius2 = (columns - x - shift[0]) ** 2 + (rows - y - shift[1]) ** 2
            data += peak * np.exp(-radius2 / 1.6)
        data = data.round().astype(np.uint16)
        if name.endswith(".fz"):
            hdus = [fits.PrimaryHDU(), fits.CompImageHDU(data, header)]
        else:
            hdus = [fits.PrimaryHDU(data, header)]
        fits.HDUList(hdus).writeto(self.path(name))
        return self.path(name)

    def test_pixels_survive_deletion_and_republication(self):
        from contextlib import closing
        from pathlib import Path
        import sqlite3
        from spacecraft_service import ledger, publication

        root = Path(self.folder) / "service"
        ledger.initialize(root)
        for frame in self.pair["science"] + self.pair["references"]:
            frame["camera"] = self.pair["camera"]
        for i, frame in enumerate(self.pair["science"]):
            frame["utc"] = f"2026-12-28T00:00:0{i}.000Z"
            epoch = f"2026 12 {28+i/86400:.6f}"
            frame["mpc"] = ("2019-040A     V" + epoch + "01 02 03.004+05 06 07.08         14.0 GV     247\r\n"
                            "2019-040A     v" + epoch + "1 258.041610 +33.748280   994                247")
        entry, pixels = make_preview(self.pair)
        code = "2019-040A"
        pair = ledger.prepare(root/"stamps",code,entry,pixels)
        with closing(ledger.database(root)) as db, db:
            ledger.update(db,"targets",{code:{}})
            ledger.ingest(root,db,code,pair,root/"stamps")
        # Only remove this test's own four synthetic temporary FITS fixtures.
        for f in self.pair["science"] + self.pair["references"]:
            Path(f["path"]).unlink()
        for version in ("first", "next"):
            public = root / version
            public.mkdir()
            with closing(ledger.database(root)) as db, closing(sqlite3.connect(":memory:")) as out:
                row = db.execute("SELECT payload FROM pairs").fetchone()
                out.executescript("CREATE TABLE gallery(target,i,pair); CREATE TABLE images(name);")
                publication.add_gallery(root,public,out,{code:[json.loads(row[0])]},version)
                self.assertEqual(sorted(p.read_bytes() for p in (public/"images").iterdir()),
                                 sorted(pixels.values()))

    def test_one_lossless_webp_encode_per_frame(self):
        save = Image.Image.save
        with patch.object(Image.Image, "save", autospec=True, side_effect=save) as encoder:
            _, stamps = make_preview(self.pair)
        self.assertEqual(encoder.call_count, 4)
        for call, (name, data) in zip(encoder.call_args_list, stamps.items()):
            self.assertTrue(name.endswith(".webp"))
            self.assertEqual(call.args[2], "WEBP")
            self.assertTrue(call.kwargs["lossless"])
            with Image.open(io.BytesIO(data)) as decoded:
                self.assertEqual(decoded.convert("L").tobytes(), call.args[0].tobytes())

    def test_sources_fall_on_marks_north_up_east_left(self):
        entry, stamps = make_preview(self.pair)
        self.assertEqual((entry["scale"], entry["side"]), (SCALE, SIDE))
        west, south = 7.2 * COS / SCALE / SIDE, 1.8 / SCALE / SIDE
        marks = [[0.5 + west, 0.5 + south], [0.5 - west, 0.5 - south]]
        for frame in entry["science"] + entry["references"]:
            stamp = stamps[frame["src"]]
            np.testing.assert_allclose(frame["marks"], marks, atol=1e-4)
            self.assertLess(near(stamp, [0.5, 0.5 - 12 / SIDE])[1], 0.2)
            self.assertLess(near(stamp, [0.5 - 10 / SIDE, 0.5])[1], 0.2)
            self.assertGreater(near(stamp, [0.5 + 8 / SIDE, 0.5 + 10 / SIDE])[0], 85)
        for frame, mark in zip(entry["science"], marks):
            tone, distance = near(stamps[frame["src"]], mark)
            self.assertGreater(tone, 150)
            self.assertLess(distance, 0.2)
        for frame in entry["references"]:
            for mark in marks:
                self.assertLess(near(stamps[frame["src"]], mark)[0], 85)

    def test_entry_has_only_public_fields(self):
        entry, stamps = make_preview(self.pair)
        names = list(stamps)
        self.assertEqual([n.split(".")[0] for n in names],
                         [f"rg-001-{frame}" for frame in ("s1", "s2", "r1", "r2")])
        frames = entry["science"] + entry["references"]
        self.assertEqual(list(stamps), names)
        self.assertEqual([frame["src"] for frame in frames], names)
        self.assertEqual(
            set(entry),
            {"field", "camera", "id", "scale", "side", "science", "references"},
        )
        for frame, source in zip(frames, self.pair["science"] + self.pair["references"]):
            copied = {"utc", "snr", "mag", "mpc"} & set(source)
            self.assertEqual(set(frame), {"src", "marks"} | copied)
            for key in copied:
                self.assertEqual(frame[key], source[key])
        self.assertEqual(json.loads(json.dumps(entry)), entry)
        self.assertNotIn(self.folder, json.dumps(entry))

    def test_stamps_are_plain_gray_with_a_dark_unclipped_sky(self):
        for stamp in make_preview(self.pair)[1].values():
            image = Image.open(io.BytesIO(stamp))
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(image.size, (SIDE * ZOOM, SIDE * ZOOM))
            self.assertFalse(image.getexif())
            tones = np.asarray(image.convert("L"))
            self.assertGreater(np.median(tones), 15)
            self.assertLess(np.median(tones), 60)
            self.assertLess(np.mean(tones == 0), 0.02)
            self.assertLess(np.mean(tones == 255), 0.02)

    def test_shift_is_added_to_the_wcs_position(self):
        shift = [1.5, -1.0]
        frame = self.pair["science"][0]
        frame["path"] = self.write("moved.fits", 40, sources=[(FIRST, 400)], shift=shift)
        distances = []
        for correction in ([0, 0], shift):
            frame["shift"] = correction
            entry, stamps = make_preview(self.pair)
            mark = entry["science"][0]["marks"][0]
            distances.append(near(list(stamps.values())[0], mark)[1])
        self.assertGreater(distances[0], 1)
        self.assertLess(distances[1], 0.2)

    def test_stamp_grows_to_hold_both_positions(self):
        self.pair["science"][1]["dec_deg"] += 60 * GRID
        entry, stamps = make_preview(self.pair)
        first, second = entry["science"][0]["marks"]
        self.assertEqual(entry["side"], 79)
        self.assertEqual(
            Image.open(io.BytesIO(list(stamps.values())[2])).size, (79 * ZOOM, 79 * ZOOM)
        )
        self.assertTrue(0 < second[1] < 0.5 < first[1] < 1)
        self.assertLess(near(list(stamps.values())[0], first)[1], 0.2)

    def test_fast_pair_includes_ends_and_marks_only_midpoints(self):
        # Centers 240 pixels apart, each trail 80 pixels long, crossing RA 0.
        positions = [((x*GRID/COS) % 360, DEC) for x in (-120,120,-160,-80,80,160)]
        side, scale, marks, (ra, dec) = _grid(*np.array(positions[:2]).T, positions[2:])
        self.assertLessEqual(side, 4*SIDE+1)
        self.assertGreater(scale, SCALE)
        self.assertEqual(len(marks), 2)
        for i, (x,y) in enumerate(positions):
            dist = np.hypot(((ra-x+180)%360-180)*COS, dec-y)*3600/scale
            row, col = np.unravel_index(dist.argmin(), dist.shape)
            self.assertLess(dist[row, col], .5)
            self.assertGreater(min(row,col,side*ZOOM-row,side*ZOOM-col), 6*ZOOM)
            if i < 2:
                np.testing.assert_allclose(marks[i], (np.array([col,row])+.5)/(side*ZOOM),
                                           atol=1/(side*ZOOM))

    def test_bad_frames_are_refused_without_naming_paths(self):
        noise = np.random.default_rng(0).normal(1000, 10, (400, 500)).astype(np.float32)
        holes = noise.copy()
        holes[::20, ::20] = np.nan
        for name, data, header in (
            ("no-wcs.fits", noise, None),
            ("holes.fits", holes, survey_header(10)),
            ("flat.fits", np.ones_like(noise), survey_header(10)),
        ):
            fits.PrimaryHDU(data, header).writeto(self.path(name))
        with open(self.path("text.fits"), "w") as file:
            file.write("not a FITS image")

        files = "absent.fits", "text.fits", "no-wcs.fits", "holes.fits", "flat.fits"
        changes = [("references", 1, {"path": self.path(name)}) for name in files]
        changes += [
            ("references", 0, {"shift": [400, 0]}),  # outside the image
            ("science", 0, {"snr": float("nan")}),
            ("science", 0, {"dec_deg": 95.0}),
            ("science", 1, {"dec_deg": 35.0}),  # too far from the first position
            ("science", 1, {"path": self.path("s1.fits")}),  # one image twice
        ]
        for group, index, change in changes:
            pair = copy.deepcopy(self.pair)
            pair[group][index].update(change)
            with self.subTest(change):
                with self.assertRaises(ValueError) as caught:
                    make_preview(pair)
                self.assertNotIn(self.folder, str(caught.exception))

    def test_incomplete_pair_or_unsafe_id_is_refused(self):
        for change in (
            {"science": self.pair["science"][:1]},
            {"references": self.pair["references"][:1]},
            {"id": "../rg-001"},
        ):
            with self.subTest(change), self.assertRaises(ValueError):
                make_preview({**self.pair, **change})


if __name__ == "__main__":
    unittest.main()
