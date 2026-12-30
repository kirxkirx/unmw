"""Offline tests for the TTU pair worker. Add VaST/util/experimental to PYTHONPATH."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from astropy.io import fits
from astropy.time import Time
from astropy.wcs import WCS

from spacecraft_service import measure, worker


class PairTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.w = WCS(naxis=2)
        self.w.wcs.ctype = ['RA---TAN', 'DEC--TAN']
        self.w.wcs.crpix = [201, 201]
        self.w.wcs.crval = [0., 4.]
        self.w.wcs.cdelt = [-6/3600, 6/3600]
        self.y, self.x = np.mgrid[:400, :400]
        self.image = np.full((400, 400), 1000.)
        xy = np.array([(x, y) for x in range(60, 350, 70) for y in (90, 310)])
        mag = np.linspace(10.5, 13, len(xy))
        self.stars = np.column_stack((self.w.all_pix2world(xy, 0), mag))
        for (x, y), m in zip(xy, mag):
            self.image += 10**((20-m)/2.5)*self.psf(x, y)
        for camera in ('Q1', 'Q2'):
            path = self.mask(camera)
            path.parent.mkdir()
            path.write_text('2 2\n')
        self.frames = dict(field='Test-01', references=[self.frame(1, cam=2), self.frame(2)],
                           science=[self.frame(3, [202]), self.frame(4, [198])])
        self.pred = [self.prediction(3, 202), self.prediction(4, 198)]
        self.target = dict(name='Spektr-RG', cospar='2019-040A')

    def mask(self, camera):
        return self.root/('TTU'+camera+'b1x1')/('TTU'+camera+'_bad_region.lst')

    def test_quality_uses_matching_detector_independently_of_reference_order(self):
        # Synthetic discovery images are Q1, with Q2 listed first.
        import nmw_frame_quality_lib as quality
        q1 = self.frames['references'][1]['catalog']
        with patch.object(quality, 'read_bright_stars', side_effect=lambda path: path), \
             patch.object(quality, 'frame_quality_metrics', return_value={}) as metrics, \
             patch.object(quality, 'frame_verdict', return_value=(False, [])) as verdict:
            for _ in range(2):
                self.assertTrue(worker.quality(self.frames))
                self.frames['references'].reverse()
            self.assertEqual([call.args[1] for call in metrics.call_args_list], [q1]*4)
            # Do not shop for a more favorable reference on failure.
            verdict.return_value = (True, ['missing'])
            self.assertFalse(worker.quality(self.frames))
            self.assertEqual(metrics.call_count, 5)

    def psf(self, x, y):
        return np.exp(-.5*((self.x-x)**2+(self.y-y)**2))

    def frame(self, minute, peaks=(), cam=1, dither=0):
        path = self.root/f'f{minute}.fits'
        header = self.w.to_header()
        header['CRPIX1'] += dither
        header.update(TELESCOP=f'QHY600M-TTU{cam}', EXPTIME=20.,
                      SITELAT=33.74824, SITELONG=-101.95839)
        header['DATE-OBS'] = f'2026-12-28T09:{minute:02d}:00'
        z = np.roll(self.image, dither, axis=1) + np.random.default_rng(minute).normal(0, 7, self.x.shape)
        for x in peaks:
            z += 300*self.psf(x, 200)
        fits.PrimaryHDU(z.astype('uint16'), header).writeto(path, overwrite=True)
        catalog = str(path)+'.wcscat'
        Path(catalog).write_text('1 0 4 61 91 500 10 -8.4 0.02 0\n')
        return dict(path=str(path), catalog=catalog)

    def prediction(self, minute, x, speed=24.):
        ra, dec = self.w.all_pix2world([[x, 200]], 0)[0]
        return dict(ra_deg=ra, dec_deg=dec, east_as_min=speed, north_as_min=0.,
                    jd=Time(f'2026-12-28T09:{minute:02d}:10').jd, search_arcsec=45)

    def run_pair(self):
        with patch.object(measure.tracker, 'gaia_stars', return_value=self.stars), \
                patch.object(measure, '_bright', return_value=[]):
            return measure.detect(self.frames, self.target, self.pred, self.root, self.root, self.root)

    def test_complete_pair_across_ra_zero(self):
        result = self.run_pair()
        self.assertEqual([r['camera'] for r in result['references']], ['Q2', 'Q1'])
        for index, frame in enumerate(result['science']):
            first, second = frame['mpc'].splitlines()
            self.assertEqual([len(first), len(second)], [80, 80])
            self.assertEqual(first[:15], '2019-040A     V')
            self.assertEqual(second[:15], '2019-040A     v')
            self.assertGreater(frame['snr'], 5.)
            self.assertAlmostEqual(frame['mag'], 13.81, delta=.2)
            self.assertLess(abs(frame['ra_deg']-self.pred[index]['ra_deg']), .0002)

    def test_zero_motion_allowed(self):
        # Same sky position, distinct physical pixels after a telescope dither.
        self.frames['science'][1] = self.frame(4, [206], dither=4)
        self.pred = [self.prediction(i, 202, 0.) for i in (3, 4)]
        self.assertIsNotNone(self.run_pair())

    def test_dither_can_make_a_hot_pixel_match_the_ephemeris(self):
        # The telescope moved four pixels. A defect at the original x=202
        # would now land at sky x=198, exactly where the spacecraft is due.
        self.frames['science'][1] = self.frame(4, [202], dither=4)
        with patch.object(measure, 'MIN_DETECTOR_SHIFT_PX', 0):
            self.assertIsNotNone(self.run_pair())
        self.assertIsNone(self.run_pair())

    def test_peak_and_detector_boundaries(self):
        a, b = [dict(p, snr=z, detector_xy=xy) for p,z,xy in
                zip(self.pred, [3.5, 4.], [[200., 100.], [200., 102.]])]
        def consistent():
            return measure._consistent((a,b), self.pred)
        self.assertTrue(consistent())
        a['detector_xy'][1] += .001
        self.assertFalse(consistent())
        a['detector_xy'][1] = 100.
        a['snr'] = 3.49999
        self.assertFalse(consistent())
        a['snr'] = b['snr'] = 3.5
        self.assertFalse(consistent())  # joint score below 5
        b['snr'] = 6.
        self.pred[1]['recovery'] = True
        self.assertFalse(consistent())
        self.pred[1]['recovery'] = False
        # Apply the tight radius to BOTH positions, even the brighter one.
        b['dec_deg'] += 6.1/3600
        self.assertFalse(consistent())
        a['snr'] = 4.99999
        self.assertFalse(consistent())
        a['snr'] = 5.
        self.assertTrue(consistent())
        b['dec_deg'] += 1/3600
        self.assertFalse(consistent())  # vector disagreement despite a wide search

    def test_reference_scores_are_separate_at_the_two_positions(self):
        # UMa-10. Both individual images are below 2.5 but their stationary
        # signal at A fails. Noise at B must not cancel that signal.
        for order in (1, -1):
            checks = [dict(fixed_snr=row[::order]) for row in
                      ([1.97, -.62], [2.16, -1.56])]
            self.assertFalse(measure._clear_references(checks))
        self.assertTrue(measure._clear_references([
            dict(fixed_snr=[2.1, 0.]), dict(fixed_snr=[0., 2.1])]))
        self.assertFalse(measure._clear_references([
            dict(fixed_snr=[np.nan, 0.]), dict(fixed_snr=[0., 0.])]))

    def test_reference_pixels_veto_even_bright_pairs_without_catalog_entry(self):
        # frame() only writes a distant star to the reference source list.
        for x in (202, 198):
            self.frames['references'] = [self.frame(1, [x], cam=2), self.frame(2, [x])]
            self.assertIsNone(self.run_pair())

    def test_recovery_and_ambiguity(self):
        for pred in self.pred:
            pred.update(ra_deg=(pred['ra_deg']-150/3600) % 360, search_arcsec=300)
        self.assertIsNotNone(self.run_pair())
        self.frames['science'] = [self.frame(3, [202, 222]), self.frame(4, [198, 218])]
        self.assertIsNone(self.run_pair())

    def test_missing_partner_or_wrong_motion(self):
        self.frames['science'][1] = self.frame(4)
        self.assertIsNone(self.run_pair())
        self.frames['science'][1] = self.frame(4, [202])
        self.assertIsNone(self.run_pair())

    def test_each_position_on_each_reference(self):
        for ref in self.frames['references']:
            catalog = Path(ref['catalog'])
            for x in (203, 199):
                catalog.write_text(f'1 0 4 {x} 201 300 10 -7 .02 16\n')
                self.assertIsNone(self.run_pair())
            catalog.write_text('1 0 4 61 91 500 10 -8.4 0.02 0\n')

    def test_missing_catalog_and_actual_reference_camera_mask(self):
        self.mask('Q2').write_text('201 80 320 280\n')
        self.assertIsNone(self.run_pair())
        self.mask('Q2').write_text('2 2\n')
        Path(self.frames['references'][1]['catalog']).unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_pair()

    def test_long_trail(self):
        self.pred[0]['east_as_min'] = 720.  # 40 pixels per exposure
        self.assertIsNone(self.run_pair())

    def test_catalog_cuts(self):
        sky = np.array([0., 0.])
        stars = np.array([[359.999, 0., 14.], [.01, 0., 13.]])
        self.assertFalse(measure._clear(sky, stars, 6., 14., []))
        stars[:, 0] = [359.997, .003]
        self.assertFalse(measure._clear(sky, stars, 6., 14., []))
        self.assertTrue(measure._clear(sky, stars, 6., 11., []))
        self.assertFalse(measure._clear(sky, stars, 6., 11., [(stars, 20)]))
        stars = np.array([[.001, 0., 19.], [.003, 0., 18.]])
        self.assertFalse(measure._clear(sky, stars, 6., 14., []))
        stars[0, 2] = 19.01
        self.assertTrue(measure._clear(sky, stars, 6., 14., []))
        stars[0] = [359.997, 0., 18.]
        self.assertTrue(measure._clear(sky, stars, 6., 14., []))


if __name__ == '__main__':
    unittest.main()
