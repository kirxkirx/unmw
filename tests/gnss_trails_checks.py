"""Offline GNSS timing tests using synthetic detector pixels."""
from pathlib import Path
import tempfile
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from scipy.special import erf

from gnss_trails import fit_trail, measure_trail


class TestGnssTrails(unittest.TestCase):
    def setUp(self):
        self.points = np.array([[143., 51.], [93., 81.], [43., 111.]])
        self.duration = 20.
        self.shape = (170, 194)

    def image(self, start, end, shift=(0., 0.), amplitude=180.):
        """Render a uniform line convolved with a 1 pixel Gaussian."""
        y, x = np.indices(self.shape)
        a, _, b = self.points + shift
        length = np.linalg.norm(b-a)
        dx, dy = (b-a)/length
        u = (x-a[0])*dx+(y-a[1])*dy
        v = (y-a[1])*dx-(x-a[0])*dy
        first = start*length/self.duration
        last = length+end*length/self.duration
        profile = (erf((u-first)/np.sqrt(2))-erf((u-last)/np.sqrt(2)))/2
        background = np.random.default_rng(64).normal(850., 6., self.shape)
        return background + amplitude*profile*np.exp(-.5*v*v)

    def fit(self, image, expected_delay=0.):
        return fit_trail(image, self.points, np.empty((0, 2)), np.empty(0), 1., .1,
                         self.duration, expected_delay)

    def test_register_small_fits_and_measure_negative_delay(self):
        w = WCS(naxis=2)
        w.wcs.crval = [0., 20.]
        w.wcs.crpix = self.points[1]+1
        w.wcs.cdelt = [-.0017, .0017]
        w.wcs.ctype = ['RA---TAN', 'DEC--TAN']
        sky = w.all_pix2world(self.points, 0)
        stars = np.array([[30, 25], [70, 30], [100, 25], [155, 140],
                          [124, 135], [93, 138], [93, 81]])
        catalog = np.column_stack((w.all_pix2world(stars, 0), np.full(len(stars), 10.5)))
        shift = np.array([1.25, -.75])
        image = self.image(-.72, -.72, shift)
        y, x = np.indices(self.shape)
        for sx, sy in stars+shift:
            image += 2500*np.exp(-.5*((x-sx)**2+(y-sy)**2))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'trail.fits'
            fits.PrimaryHDU(image.astype('uint16'), w.to_header()).writeto(path)
            original = path.read_bytes()
            row = measure_trail(path, lambda ra, dec: catalog, self.points, sky, self.duration,
                                cutout=lambda pixels, edges, bg, noise: edges)
            missing = measure_trail(path, lambda ra, dec: catalog[:3],
                                    self.points, sky, self.duration)
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(missing['reason'], 'few_stars')
        self.assertTrue(row['selected'], row)
        velocity = (self.points[2]-self.points[0])/self.duration
        np.testing.assert_allclose(row['cutout'], self.points[[0, 2]] + shift - .72*velocity, atol=.12)
        self.assertAlmostEqual(row['x_px'], 94 + shift[0] - .72*velocity[0], delta=.12)
        for key, y in [('start_y', 52.), ('y_px', 82.), ('end_y', 112.)]:
            self.assertAlmostEqual(row[key], y + shift[1] - .72*3, delta=.12)
        self.assertAlmostEqual(row['background'], 850, delta=2)
        self.assertAlmostEqual(row['shift_x_px'], shift[0], delta=.02)
        self.assertAlmostEqual(row['shift_y_px'], shift[1], delta=.02)
        for field in ('start_s', 'end_s', 'joint_s'):
            self.assertAlmostEqual(row[field], -.72, delta=.03)

    def test_reject_mismatched_endpoints_and_blank_sky(self):
        row = self.fit(self.image(-.4, .8))
        self.assertFalse(row['selected'])
        self.assertAlmostEqual(row['start_s'], -.4, delta=.03)
        self.assertAlmostEqual(row['end_s'], .8, delta=.03)
        self.assertEqual(self.fit(self.image(0, 0, amplitude=0))['reason'], 'weak')
        self.assertEqual(self.fit(np.zeros(self.shape))['reason'], 'bad_pixels')

    def test_reject_clipped_or_off_track_trail(self):
        self.assertEqual(self.fit(self.image(.5, .5)[:, :150])['reason'], 'edge')
        vector = self.points[2]-self.points[0]
        normal = vector[::-1]*[-1., 1.]/np.linalg.norm(vector)
        self.assertEqual(self.fit(self.image(.5, .5, normal))['reason'], 'off_track')
        row = self.fit(self.image(.5, .5, 5*normal))
        self.assertFalse(row['selected'])
        self.assertGreater(row['plus_snr'], 100)

    def test_finer_plate_scale_and_shifted_search_window(self):
        self.points = np.array([[92., 52.], [242., 81.], [392., 110.]])
        self.shape = (175, 510)
        self.duration = 15.
        image = self.image(3.9, 3.9)
        self.assertFalse(self.fit(image)['selected'])
        row = self.fit(image, expected_delay=2.5)
        self.assertTrue(row['selected'], row)
        self.assertAlmostEqual(row['joint_s'], 3.9, delta=.02)


if __name__ == '__main__':
    unittest.main()
