"""Offline tests for the TTU pair worker. Add VaST/util/experimental to PYTHONPATH."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from astropy.io import fits
from astropy.time import Time
from astropy.wcs import WCS

from spacecraft_service import ledger, measure, preview_stamps, worker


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

    def run_pair(self, predict=None):
        with patch.object(measure.tracker, 'gaia_stars', return_value=self.stars), \
                patch.object(measure, '_bright', return_value=[]):
            return measure.detect(self.frames, self.target, self.pred, self.root, self.root,
                                  self.root, predict=predict)

    def test_forecast_and_measurement_epochs(self):
        for frame in self.frames['science']:
            # Put the predicted source at y=200. Registration recovers y=201.
            fits.setval(frame['path'], 'CRPIX2', value=200.)
        expected = self.pred
        start = expected[0]['jd']
        target = dict(self.target, end=start+1, recovery_days=1, search_arcsec=45)
        db = dict(objects=[target], start=start, table_end=start+1, sites={'TTU':[]})

        def position(db, jd, site, i):
            return dict(expected[int((jd-start)*86400 > 30)], speed_as_min=24.)

        with patch.object(measure.tracker, 'eligible', return_value=True), \
                patch.object(worker, 'position', side_effect=position):
            _, self.pred = next(worker.forecast(db, 'Test', self.frames['science']))
            for p, original in zip(self.pred, expected):
                self.assertEqual(p['nominal_jd'], original['jd'])
                self.assertAlmostEqual((p['jd']-p['nominal_jd'])*86400,
                                       .98+.000085*(200-3194.5), delta=.00003)
            def predict(jd):
                return worker._prediction(db, target, jd)
            with patch.object(measure, '_consistent', wraps=measure._consistent) as check:
                result = self.run_pair(predict)
            entry, images = preview_stamps.make_preview(dict(result, id=target['cospar']))
            pair = ledger.prepare(self.root, target['cospar'], entry, images)
            for f, p in zip(pair['science'], check.call_args.args[1]):
                t = f['timing']
                self.assertAlmostEqual(t['detector_y'], 201, delta=.1)
                offset = .98+.000085*(t['detector_y']-3194.5)
                delta = (Time(f['utc'])-Time(t['nominal_utc'])).sec
                self.assertAlmostEqual(delta, offset, delta=.000001)
                self.assertEqual(p['jd'], Time(f['utc']).jd)
            # Shift only the final second prediction, inside the position
            # radius but incompatible with the pair's measured motion.
            def wrong_motion(jd):
                p = predict(jd)
                if (jd-start)*86400 > 30:
                    p['dec_deg'] += 12/3600
                return p
            self.assertIsNone(self.run_pair(wrong_motion))
            self.pred[0]['nominal_jd'] += 1/86400
            with self.assertRaisesRegex(ValueError, 'midpoint'):
                self.run_pair(predict)
            db['table_end'] = start + .7/86400
            with self.assertRaises(LookupError):
                list(worker.forecast(db, 'Test', self.frames['science']))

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

    def test_point_cannot_pass_as_long_trail(self):
        self.pred[0]['east_as_min'] = 720.  # 40 pixels per exposure
        self.assertIsNone(self.run_pair())

    def test_resolved_pair(self):
        # Brightness increases toward the closing end. Sample each of
        # 80 sub-exposures at its midpoint to integrate a 16 by 4 px sweep.
        self.frames['references'][0] = self.frame(1)
        for minute, x, y in [(3,224,194), (4,176,206)]:
            path = self.frame(minute)['path']
            signal = sum((1+t)*self.psf(x-16*t, y+4*t) for t in (np.arange(80)+.5)/80-.5)
            with fits.open(path, mode='update', memmap=False) as hdus:
                hdus[0].data[:] += np.rint(signal*20.).astype('uint16')
        base = self.pred[0]['jd']
        def predict(jd):
            seconds = (jd-base)*86400 - .725
            point = [[224-.8*seconds, 194+.2*seconds]]
            ra, dec = self.w.all_pix2world(point, 0)[0]
            return dict(ra_deg=ra, dec_deg=dec, east_as_min=288., north_as_min=72.,
                        jd=jd, search_arcsec=45.)
        self.pred = [dict(predict(p['jd']+.725/86400), nominal_jd=p['jd']) for p in self.pred]
        with patch.object(measure.tracker, 'eligible', return_value=True):
            result = self.run_pair(predict)
        self.assertTrue(measure._consistent(result['science'], self.pred))
        self.assertTrue(all(len(r['fixed_snr']) == 6 for r in result['references']))
        entry, images = preview_stamps.make_preview(dict(result, id=self.target['cospar']))
        pair = ledger.prepare(self.root, self.target['cospar'], entry, images)
        for i, frame in enumerate(pair['science']):
            self.assertEqual(len(frame['mpc'].splitlines()), 2)
            trail = frame['trail']
            ends = np.array(trail['endpoints_xy'])
            np.testing.assert_allclose(ends.mean(0), [225-i*48, 195+i*12], atol=.15)
            np.testing.assert_allclose(ends[1]-ends[0], [-16,4], atol=.25)
            self.assertAlmostEqual(trail['duration_s'], 20+.000085*(ends[1,1]-ends[0,1]))
            midpoint = .98 + .000085*(ends[:,1].mean()-3194.5)
            self.assertAlmostEqual(frame['timing']['offset_s'], midpoint)
        # Incompatible direction or partial sweep, even though the measured
        # midpoints alone would still match the forecast.
        ends = result['science'][0]['trail']['endpoints_deg']
        ends.reverse()
        self.assertFalse(measure._consistent(result['science'], self.pred))
        ends.reverse()
        ends[1] = np.mean(ends, axis=0).tolist()
        self.assertFalse(measure._consistent(result['science'], self.pred))
        # An otherwise clear midpoint must not rescue a contaminated end.
        with patch.object(measure.tracker, 'eligible', return_value=True):
            cat = Path(self.frames['references'][0]['catalog'])
            original = cat.read_text()
            cat.write_text('1 0 4 233 193 300 10 -7 .02 16\n')
            self.assertIsNone(self.run_pair(predict))
            cat.write_text(original)
            star = self.w.all_pix2world([[232,192]], 0)[0]
            with patch.object(self, 'stars', np.vstack((self.stars, [*star, 18.5]))):
                self.assertIsNone(self.run_pair(predict))
            self.mask('Q1').write_text('225 195\n')
            self.assertIsNone(self.run_pair(predict))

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
