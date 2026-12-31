"""Offline tests using two real NMW-TexasTech trails and local Gaia and SP3 excerpts."""
from base64 import b64decode
import contextlib
from datetime import date
import io
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
from astropy.io import fits
from astropy.utils import iers

import gnss_clock as clock
from gnss_trails import measure_trail
from gnss_orbits import Orbits
from spacecraft_trails import fit_trail

try:
    from PIL import Image, features
    WEBP = features.check('webp')
except ImportError:
    WEBP = False

DATA = Path(__file__).resolve().parent / 'fixtures' / 'gnss'
SP3 = DATA / 'orbits.sp3.gz'
NIGHT = date(2026, 2, 21)
CHICAGO = ZoneInfo('America/Chicago')


class TestNight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_real_images(self):
        # Query the saved cone for the corresponding field instead of invoking
        # local_star_catalog. Exercise the real SP3, UTC, WCS and pixel code.
        measured = {}
        def trail(path, gaia, *args, **kwargs):
            stars = fits.getdata(path, 'GAIA')
            row = measure_trail(path, lambda ra, dec: stars, *args, **kwargs)
            # Independent check of the Spektr-R endpoint fit on a real trail
            # of known velocity. Seed it at the uncorrected exposure time.
            xy, _, duration, _ = args
            shift = np.array([row['shift_x_px'], row['shift_y_px']])
            image = fits.getdata(path)
            field = clock.WCS(fits.getheader(path)).celestial
            pixels = field.all_world2pix(stars[:, :2], 0) + shift
            vector = xy[2]-xy[0]
            fit = fit_trail(image, xy[1]+shift, vector, pixels, stars[:, 2],
                            row['psf_width_px'], np.zeros_like(image, bool), search_px=10.)
            self.assertEqual(fit['status'], 'candidate')
            center = np.mean(fit['endpoints_xy'], axis=0)
            np.testing.assert_allclose(center, fit['detector_xy'], atol=1.e-6)
            dt = (center-xy[1]-shift) @ vector / (vector @ vector) * duration
            self.assertAlmostEqual(dt, row['joint_s'], delta=.04)
            measured[path.stem.split('.')[0]] = row
            return row
        html = self.directory/'night.html'
        with patch.object(clock, 'measure_trail', side_effect=trail) as mock_trail:
            result = clock.main([str(DATA), '--sp3', str(SP3), '--gaia', str(DATA),
                                 '--iers', str(DATA/'finals2000A.all.gz'),
                                 '--night', str(NIGHT), '--html', str(html)])
        self.assertEqual(result, 0)
        self.assertEqual(mock_trail.call_count, 2)
        page = html.read_text()
        self.assertIn('2 solved exposures', page)
        self.assertEqual(page.count('1 of 1 crossings usable'), 2)
        self.assertEqual(page.count('No row model applied'), 2)  # subframes
        self.assertEqual(page.count('No scatter estimate'), 2)
        self.assertNotIn('MAD 0.000', page)
        self.assertNotIn('Residual (ms)', page)
        self.assertNotIn('Expected TTU timing accuracy', page)
        if WEBP:
            self.assertEqual(page.count('src="data:image/webp;base64,'), 2)
            self.assertEqual(page.count('<figure '), 2)
        else:
            self.assertIn('Pillow with WebP support', page)
        for sat, expected in [('R20', (.82, .72, .78)), ('E36', (1.31, 1.25, 1.28))]:
            self.assertIn(f'<td>{sat}</td>', page)
            row = measured[sat]
            self.assertTrue(row['selected'])
            for key, seconds in zip(('start_s', 'end_s', 'joint_s'), expected):
                self.assertAlmostEqual(row[key], seconds, delta=.045)
            full_row = row['y_px'] + fits.getheader(DATA/(sat+'.fits.gz'))['YORGSUBF']
            self.assertAlmostEqual(clock.correction_seconds(full_row), row['joint_s'], delta=.12)

    @unittest.skipUnless(WEBP, 'Pillow with WebP support')
    def test_cutout_orientation_and_markers(self):
        pixels = np.zeros((500, 600))
        pixels[97:104, 147:154] = 60
        pixels[307:314, 467:474] = 60
        # A fractional center just below an integer used to clip the right margin.
        edges = np.array([[150.95, 100.], [470.95, 310.]])
        preview = clock.trail_cutout(pixels, edges, 0, 1)
        encoded = re.search('base64,([^"]+)', preview)[1]
        with Image.open(io.BytesIO(b64decode(encoded))) as image:
            self.assertEqual(image.format, 'WEBP')
            self.assertLessEqual(max(image.size), 256)
            gray = np.asarray(image.convert('L'))
        marks = re.findall(r'class="(start|end)" style="left:([\d.]+)%;top:([\d.]+)%"', preview)
        self.assertEqual([label for label, x, y in marks], ['start', 'end'])
        self.assertLess(float(marks[0][1]), float(marks[1][1]))
        self.assertGreater(float(marks[0][2]), float(marks[1][2]))
        width = 320 + 42  # detector pixels before downsampling
        self.assertGreaterEqual(width*float(marks[0][1])/100, 20)
        self.assertGreaterEqual(width*(1-float(marks[1][1])/100), 20)
        for label, x, y in marks:
            ix = int(float(x)*gray.shape[1]/100)
            iy = int(float(y)*gray.shape[0]/100)
            self.assertGreater(gray[iy, ix], 200, label)

    def test_compass_follows_field_orientation(self):
        w = clock.WCS(naxis=2)
        w.wcs.ctype = ['RA---TAN', 'DEC--TAN']
        w.wcs.crval = [359.9999, 50]
        w.wcs.crpix = [500., 200.]
        # Compare north and east in the displayed image, where up is negative.
        for cd, expected in [([[-1, 0], [0, 1]], [[0, -14], [-14, 0]]),
                             ([[0, 1], [-1, 0]], [[-14, 0], [0, -14]])]:
            w.wcs.cd = np.array(cd)*.001
            svg = clock.compass(w, 500, 200)
            self.assertEqual(re.findall(r'>([NE])</text>', svg), ['N', 'E'])
            directions = re.findall(r'M0 0L([-.\d]+) ([-.\d]+)', svg)
            np.testing.assert_allclose(np.asarray(directions, float), expected, atol=.1)

    def test_row_model_and_clock_step(self):
        # Exercise both endpoints at their own row, as well as the clock
        # warning. Offsets enter the report after selection.
        rows = []
        for i, y in enumerate(range(500, 6388, 900)):
            delay = .98 + .000085*(y-3194.5) + .25
            rows.append(dict(selected=True, sat='G%02d'%i, y_px=y, joint_s=delay,
                             start_y=y-50, start_s=delay-.00425, end_y=y+50, end_s=delay+.00425,
                             core_snr=70., name=str(i), utc='UTC'))
        group = ('QHY600M', 40, True, 9576, 6388)
        page = clock.section(group, rows, len(rows))
        self.assertIn('Check the clock', page)
        self.assertIn('Residual (ms)', page)
        self.assertEqual(page.count('<td>+250</td>'), len(rows))
        self.assertIn('250 ms RMS', page)
        self.assertNotIn('95th percentile', page)
        self.assertIn('95th percentile 250 ms', clock.section(group, rows*3, 3*len(rows)))
        self.assertIn('at opening +0.250 s and closing +0.250 s', page)
        self.assertIn('gives +85.0 us/row and +1.230 s at center', page)
        report = clock.report(NIGHT, CHICAGO.key, [dict(group=group)]*len(rows),
                              {group: rows}, [], 'offline', 0.)
        self.assertIn('0.05 s RMS', report)
        self.assertIn('46 ms RMS across 69 usable GNSS trails in 67 exposures', report)
        self.assertIn('27 ms and the 95th percentile was 92 ms', report)
        self.assertIn('This night after correction &middot; <b>250 ms RMS', report)

    def test_workdir(self):
        job = self.directory/'img_2026-02-22_CI_Crt-02-Q2b1x1'
        job.mkdir()
        frame = job/'wcs_fd_Crt-02-Q2b1x1_2026-02-22_00-02-05.fits'
        frame.touch()
        (job/'wcs_fd_Crt-02-Q2b1x1_2026-01-15_00-02-05.fits').touch()
        (self.directory/'fake_image_hack_123.fits').touch()
        self.assertEqual(list(clock.candidates([self.directory], NIGHT)), [frame])

    def test_sp3_and_input_errors(self):
        wrong = self.directory/'wrong.sp3'
        wrong.write_text('%c cc UTC\n')
        with self.assertRaisesRegex(ValueError, 'GPS'):
            Orbits(wrong)
        with self.assertRaisesRegex(ValueError, 'cover'):
            Orbits(SP3).tracks([dict(utc='2026-02-20T22:00:00', seconds=3., site=np.zeros(3))])
        html = self.directory/'night.html'
        html.write_text('stale report')
        with contextlib.redirect_stderr(io.StringIO()):
            result = clock.main([str(DATA), '--sp3', str(SP3), '--gaia', str(DATA),
                                 '--night', '2026-02-18', '--html', str(html)])
        self.assertEqual(result, 1)
        self.assertIn('No images found', html.read_text())
        self.assertNotIn('stale report', html.read_text())

    def test_iers_refresh_failure(self):
        import gzip
        cached = self.directory/'finals2000A.all'
        cached.write_bytes(gzip.decompress((DATA/'finals2000A.all.gz').read_bytes()))
        os.utime(cached, (0, 0))
        html = self.directory/'night.html'
        with patch.object(clock, 'download', side_effect=OSError('offline')), \
                patch.object(clock, 'nightly_orbit', return_value=SP3), \
                patch.object(clock, 'measure_trail', return_value=dict(selected=False, reason='weak')) as fit, \
                contextlib.redirect_stderr(io.StringIO()):
            result = clock.main([str(DATA), '--gaia', str(DATA), '--cache', str(self.directory),
                                 '--night', str(NIGHT), '--html', str(html)])
        self.assertEqual(result, 1)  # cron receives the refresh warning
        self.assertEqual(fit.call_count, 2)
        self.assertIn('IERS refresh failed', html.read_text())

    def test_other_camera(self):
        rows = [dict(selected=True, sat='E%02d'%i, y_px=y, joint_s=.32, start_s=.34,
                     end_s=.31, core_snr=30., name='<field>', utc='UTC')
                for i, y in enumerate(range(1, 1000, 125))]
        section = clock.section(('other', 12, False, 1200, 1000), rows, len(rows))
        self.assertIn('Constant delay estimate +0.320', section)
        self.assertIn('0.0 us/row', section)
        self.assertIn('&lt;field&gt;', section)
        self.assertNotIn('TTU', section)

    def test_evening(self):
        for night, hours in [(NIGHT, 24), (date(2026,3,7), 23), (date(2026,10,31), 25)]:
            start, end = clock.window(night, CHICAGO)
            self.assertEqual((end-start).total_seconds(), hours*3600)


if __name__ == '__main__':
    iers.conf.auto_download = False
    unittest.main()
