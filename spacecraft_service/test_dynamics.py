"""Tests of orbit.py on synthetic observations. All sites and states are invented.

    ORBIT_KERNEL=/path/de440s.bsp python3 -m unittest -v spacecraft_service.test_dynamics

Without ORBIT_KERNEL only the tests that need no integration run. Set
ORBIT_LIBRARY to test a compiled gravity.so. Otherwise cc and GSL build one in a
temporary directory.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import numpy as np

from . import orbit

KERNEL = os.environ.get('ORBIT_KERNEL')
EPOCH = '2028-03-20T00:00:00'  # TT, deliberately far from any real fit
EPOCH_JD = 2461850.5
DRIFTER = np.array([250000., 60000., 90000., -.1, .75, .25, .018])
CRUISER = np.array([1.0e6, 9.0e5, 3.0e5, .05, -.03, .04, .017])
NIGHTS = [1, 3, 5, 8, 11, 14, 17, 20]


def site(longitude, latitude):
    lon, lat = np.radians([longitude, latitude])
    return (6371*np.array([np.cos(lat)*np.cos(lon), np.cos(lat)*np.sin(lon),
                           np.sin(lat)])).tolist()


SITES = {'500': [0, 0, 0], 'TTU': site(-60, 20), 'Z01': site(15, 45), 'Z02': site(140, -30)}


def record(station, jd, ra, dec):
    """Format a position in radians as a station and an 80 column line."""
    midnight = np.floor(jd - .5) + .5
    year, month, day = orbit.Time(midnight, format='jd', scale='utc').isot[:10].split('-')
    clock = round(float(np.degrees(ra) % 360)/15*3.6e6) % 86400000
    arc = round(float(abs(np.degrees(dec)))*3.6e5)
    line = (f'     TEST001  C{year} {month} {int(day) + jd - midnight:09.6f}'
            f'{clock//3600000:02d} {clock//60000 % 60:02d} {clock % 60000/1000:06.3f}'
            f"{'-' if dec < 0 else '+'}{arc//360000:02d} {arc//6000 % 60:02d} {arc % 6000/100:05.2f}"
            f"{'':9}18.0 V{'':6}{'247' if station == 'TTU' else station}")
    return [station, line]


class FormatTest(unittest.TestCase):

    def test_record_round_trip(self):
        station, line = record('Z01', EPOCH_JD + 3.123456, 4.5, -.004)
        self.assertEqual(len(line), 80)
        midnight, fraction, ra, dec = orbit.decode(station, line)
        self.assertEqual(midnight, EPOCH_JD + 3)
        self.assertAlmostEqual(fraction, .123456, 9)
        self.assertAlmostEqual(ra, 4.5, 6)
        self.assertAlmostEqual(dec, -.004, 6)
        self.assertEqual(orbit.sexagesimal('-00 30 00.0'), -.5)

    def test_bad_records(self):
        _, line = record('Z01', EPOCH_JD, 1, 1)
        orbit.decode('TTU', record('TTU', EPOCH_JD, 1, 1)[1])
        for station, text in (('Z02', line), ('Z01', line[:-1]),
                              ('Z01', line[:14] + 'S' + line[15:])):
            with self.assertRaises(ValueError):
                orbit.decode(station, text)

    def test_trail_covariance_is_local_to_the_matching_measurement(self):
        records = [record(name, EPOCH_JD+day, .5, .2)
                   for day, name in enumerate(('TTU','TTU','Z01'))]
        epoch = orbit.Time(EPOCH, scale='tt')
        extra = np.array([[4.,1.],[1.,2.]])
        errors = {records[0][1]: extra, records[2][1]: extra}
        raw = orbit.Observations(records, SITES, epoch)
        fitted = orbit.Observations(records, SITES, epoch, errors)
        np.testing.assert_array_equal(fitted.position_cov[0], raw.position_cov[0]+extra)
        np.testing.assert_array_equal(fitted.position_cov[1:], raw.position_cov[1:])
        np.testing.assert_array_equal(fitted.clock, raw.clock)
        self.assertEqual(fitted.clock[0], 1.)

    def test_offsets_grow_with_separation(self):
        frame = orbit.tangent(np.zeros(2), np.zeros(2))
        angle = np.radians([1/3600, 170])
        line = 5e5*np.column_stack([np.cos(angle), np.sin(angle), 0*angle])
        result = orbit.offsets(line, *frame)
        np.testing.assert_allclose(result, [[1, 0], [170*3600, 0]], rtol=1e-6, atol=1e-6)

    def test_sites(self):
        self.assertEqual(set(orbit.check_sites(SITES)), set(SITES))
        for bad in ({'247': SITES['Z01']}, {'Z01': [1, 2, 3]}, {'Z01': [np.nan]*3}):
            with self.assertRaises(ValueError):
                orbit.check_sites(bad)

    def test_rotation_beyond_the_ut1_table(self):
        times = orbit.Time([EPOCH_JD, EPOCH_JD + 4000], format='jd', scale='utc')
        matrix = orbit.earth_matrix(times)
        np.testing.assert_allclose(matrix @ matrix.transpose(0, 2, 1), [np.eye(3)]*2, atol=1e-12)
        self.assertTrue((matrix[:, 2, 2] > .999).all())


@unittest.skipUnless(KERNEL, 'set ORBIT_KERNEL to the DE440s kernel')
class FitTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.library = os.environ.get('ORBIT_LIBRARY')
        if not cls.library:
            folder = tempfile.TemporaryDirectory()
            cls.addClassCleanup(folder.cleanup)
            cls.library = str(Path(folder.name)/'gravity.so')
            source = Path(__file__).resolve().parent/'gravity.c'
            subprocess.run(['cc', '-O2', '-Wall', '-shared', '-fPIC', str(source), '-o',
                            cls.library, '-lgsl', '-lgslcblas', '-lm'], check=True)
        cls.ephemeris = orbit.SPK.open(KERNEL)
        cls.addClassCleanup(cls.ephemeris.close)
        cls.epoch = orbit.Time(EPOCH, format='isot', scale='tt')

    def world(self, days):
        return orbit.Dynamics(self.ephemeris, self.library, self.epoch,
                              np.atleast_1d(days)*orbit.DAY)

    def observe(self, state, nights, start=0., repeat=4, outlier=None):
        """Records with 0.3 arcsec noise. state is valid at start, in s from EPOCH."""
        visits = [(name, night + hour/24 + .01*k) for night in nights
                  for name, hour in (('TTU', 4), ('Z02', 12), ('Z01', 20)) for k in range(repeat)]
        names, days = zip(*visits)
        utc = orbit.Time(np.round(EPOCH_JD + np.array(days), 6), format='jd', scale='utc')
        ground = np.array([SITES[name] for name in names])
        observer = np.einsum('nji,nj->ni', orbit.earth_matrix(utc), ground)
        times = (utc.tt - self.epoch).sec
        line, _ = self.world(times/orbit.DAY).look(state, start, times, observer)
        noise = np.random.default_rng(1).normal(0, .3, (len(times), 2))
        if outlier is not None:
            noise[outlier, 1] += 30
        dec = np.arctan2(line[:, 2], np.hypot(line[:, 0], line[:, 1]))
        ra = np.arctan2(line[:, 1], line[:, 0]) + noise[:, 0]/orbit.ARCSEC/np.cos(dec)
        return [record(*row) for row in zip(names, utc.jd, ra, dec + noise[:, 1]/orbit.ARCSEC)]

    def run_build(self, state, records, first=21, days=5, **extra):
        start = EPOCH_JD + first
        obj = dict(name='Test', cospar='2000-001A', norad=1, active=False, state=list(state),
                   dynamics=dict(epoch_tt=EPOCH), records=records, fit_from_utc='2028-03-20',
                   start=start, end=start + days, note='kept')
        obj.update(extra)
        before = copy.deepcopy(obj)
        table = orbit.build([obj], SITES, start, start + days, KERNEL, self.library)
        self.assertEqual(obj, before)
        json.dumps(table, allow_nan=False)
        return table, table['objects'][0]

    def error(self, table, truth, start=0.):
        """Largest geocentric error of a table in arcsec."""
        jd = table['start'] + (np.arange(len(table['samples'])) - table['pad'])*table['step']/orbit.DAY
        times = (orbit.Time(jd, format='jd', scale='utc').tt - self.epoch).sec
        true = self.world(times/orbit.DAY).propagate(truth, times, start)[:, :3]
        fit = np.array(table['samples'])[:, 9:12]
        return orbit.ARCSEC*orbit.norm(true/orbit.norm(true)[:, None]
                                       - fit/orbit.norm(fit)[:, None]).max()

    def test_integration_is_reversible(self):
        world = self.world([0, 40])
        far = world.propagate(DRIFTER, [40*orbit.DAY])[0]
        back = world.propagate(np.r_[far, DRIFTER[6]], [0.], 40*orbit.DAY)[0]
        np.testing.assert_allclose(back[:3], DRIFTER[:3], rtol=0, atol=.01)
        with self.assertRaises(orbit.FitError):
            world.propagate(DRIFTER, [90*orbit.DAY])  # outside the ephemeris table

    def test_drifter(self):
        seed = DRIFTER + [8, -5, 6, 2e-5, -1e-5, 3e-5, -.001]
        records = self.observe(DRIFTER, NIGHTS)
        table, obj = self.run_build(seed, records, trail_errors={records[0][1]: [[2.,0.],[0.,0.]]})
        self.assertEqual(np.shape(table['samples']), (5*480 + 1 + 2*orbit.PAD, 15))
        self.assertLess(self.error(table, DRIFTER), 5)
        self.assertEqual(obj['dynamics']['pressure_parameter'], 'fitted')
        self.assertEqual(obj['dynamics']['epoch_tt'], EPOCH)
        self.assertEqual(obj['inputs'], {'TTU': 32, 'public': 64})
        self.assertEqual(len(obj['survey_nights']), len(NIGHTS))
        self.assertEqual(obj['note'], 'kept')
        self.assertFalse({'records', 'active', 'trail_errors'} & set(obj))
        self.assertTrue(obj['diagnostics']['promotable'], obj['diagnostics']['review'])
        self.assertFalse(obj['uncertainty']['calibrated'])
        self.assertEqual(np.shape(obj['uncertainty']['covariance']), (7, 7))

    def test_one_outlier_in_a_dense_night(self):
        clean, _ = self.run_build(DRIFTER, self.observe(DRIFTER, NIGHTS, repeat=12))
        dirty, obj = self.run_build(DRIFTER, self.observe(DRIFTER, NIGHTS, repeat=12, outlier=5))
        self.assertEqual(obj['diagnostics']['outliers'], 1)
        self.assertLess(abs(self.error(dirty, DRIFTER) - self.error(clean, DRIFTER)), 1)

    def test_holdout_does_not_count_towards_nightly_weight(self):
        obs = orbit.Observations(self.observe(CRUISER, [1], repeat=22), SITES, self.epoch)
        keep = obs.survey.copy()
        self.assertAlmostEqual(obs.weights(keep).sum(), 4.)
        keep[np.flatnonzero(keep)[4:]] = False
        np.testing.assert_array_equal(obs.weights(keep), np.ones(4))

    def test_one_pair_across_midnight_is_one_night(self):
        # The synthetic TTU exposure series begins at 04 UTC.
        records = self.observe(CRUISER, [1 - 4/24 - .005])[:2]
        self.assertNotEqual(records[0][1][15:25], records[1][1][15:25])
        _, obj = self.run_build(CRUISER, records, active=True)
        self.assertEqual(obj['diagnostics']['nights'], 1)
        self.assertIn('fewer than four positions', obj['diagnostics']['review'])
        self.assertFalse(obj['diagnostics']['promotable'])
        _, obj = self.run_build(CRUISER, self.observe(CRUISER, [.1])[:2] + records,
                                active=True, impulses_utc=['2028-03-20T12:00:00Z'])
        self.assertEqual(obj['diagnostics']['post_impulse_nights'], 1)

    def test_maneuver_is_held_for_review(self):
        records = self.observe(CRUISER, [1, 4, 7])
        quiet = records + self.observe(CRUISER, [10, 14, 18])
        _, obj = self.run_build(CRUISER, quiet, active=True)
        self.assertEqual(obj['dynamics']['pressure_parameter'], 'fixed')
        self.assertTrue(obj['diagnostics']['promotable'], obj['diagnostics']['review'])

        # An impulse of 0.2 m/s across the line of sight on day 8.
        burn = 8*orbit.DAY
        after = np.r_[self.world([0, 8]).propagate(CRUISER, [burn])[0], CRUISER[6]]
        after[3:5] += 2e-4*np.array([-.9, 1.])/np.hypot(.9, 1)
        _, obj = self.run_build(CRUISER, records + self.observe(after, [10, 14, 18], burn),
                                active=True)
        self.assertTrue(obj['diagnostics']['maneuver_suspected'])
        self.assertFalse(obj['diagnostics']['promotable'])
        self.assertIn('TTU 2028-04-07', obj['diagnostics']['seed_misses'])

        # Fit the same data without changing the weights. Use a UTC epoch
        # specified independently of the optimizer and retain the TT offset.
        when = (self.epoch + orbit.TimeDelta(burn, format='sec')).utc.isot+'Z'
        table, corrected = self.run_build(
            CRUISER, records + self.observe(after, [10, 14, 18], burn), active=True,
            impulses_utc=[when])
        self.assertFalse(corrected['diagnostics']['promotable'])
        self.assertLess(corrected['ttu_fit_as'][0], .7)
        self.assertLess(corrected['public_fit_as'][0], .7)
        self.assertLess(self.error(table, after, burn), 3)
        self.assertEqual(corrected['inputs'], obj['inputs'])
        # The 04 UTC TTU visit and the 12/20 UTC eastern visits fall
        # on consecutive local observing nights for each of three dates.
        self.assertEqual(corrected['diagnostics']['post_impulse_nights'], 6)
        self.assertEqual(corrected['dynamics']['impulses'][0]['assumed_utc'], when)
        self.assertEqual(np.shape(corrected['uncertainty']['covariance']), (6, 6))
        self.assertTrue(np.all(np.linalg.eigvalsh(corrected['uncertainty']['covariance']) > 0))
        self.assertEqual(len(corrected['uncertainty']['timing_trials']), 4)
        self.assertGreater(corrected['uncertainty']['daily'][-1]['timing_trial_as'], 0.)
        # A private rolling table starts from the corrected state. The
        # velocity change must not disappear or get applied a second time.
        replay, rolled = self.run_build(
            corrected['state'], [], active=True, propagate_only=True,
            dynamics=corrected['dynamics'], uncertainty=corrected['uncertainty'],
            latest=corrected['latest'])
        np.testing.assert_allclose(np.array(replay['samples'])[:,9:12],
                                   np.array(table['samples'])[:,9:12], atol=.001, rtol=0)
        self.assertAlmostEqual(corrected['uncertainty']['daily'][-1]['timing_trial_as'],
                               rolled['uncertainty']['daily'][-1]['timing_trial_as'], delta=.002)
        with self.assertRaisesRegex(ValueError, 'cannot precede the last impulse'):
            self.run_build(corrected['state'], [], first=5, active=True, propagate_only=True,
                           dynamics=corrected['dynamics'])

    def test_maneuver_policy_requires_an_active_target_and_bracketing(self):
        records = self.observe(CRUISER, [1, 4, 7, 11])
        for active, dates in [(False, ['2028-03-25']), (True, ['2028-03-21']),
                              (True, ['2028-04-03']), (True, ['2028-03-25']*2),
                              (True, ['2028-03-25', '2028-03-26'])]:
            with self.subTest(active=active, dates=dates), self.assertRaises(ValueError):
                self.run_build(CRUISER, records, active=active, impulses_utc=dates)

    def test_multiple_impulses_are_continuous_in_position(self):
        times = np.array([13., 2., 5., 11., 8.])*orbit.DAY
        world = self.world([0, 13])
        t1, t2 = times[2], times[3]
        dv1 = np.array([1., -1., 0.])*1e-4
        dv2 = np.array([0., .5, -.5])*1e-4
        state1 = np.r_[world.propagate(CRUISER, [t1])[0], CRUISER[6]]
        state1[3:6] += dv1
        state2 = np.r_[world.propagate(state1, [t2], t1)[0], CRUISER[6]]
        state2[3:6] += dv2
        jumps = orbit.Dynamics(self.ephemeris, self.library, self.epoch, times, [t1, t2])
        trajectory = jumps.propagate(np.r_[CRUISER, dv1, dv2], times)
        np.testing.assert_allclose(trajectory[2], state1[:6], atol=1e-8, rtol=0)
        np.testing.assert_allclose(trajectory[3], state2[:6], atol=1e-8, rtol=0)
        np.testing.assert_allclose(trajectory[0], world.propagate(state2,[times[0]],t2)[0],
                                   atol=1e-8, rtol=0)

    def test_old_seed_moves_to_the_data(self):
        seed = DRIFTER + [5, 0, 0, 0, 1e-5, 0, 0]
        table, obj = self.run_build(seed, self.observe(DRIFTER, [98 + n for n in NIGHTS]), first=119)
        self.assertEqual(obj['dynamics']['epoch_tt'], '2028-07-16T00:00:00')
        self.assertEqual(obj['uncertainty']['epoch_tt'], '2028-07-16T00:00:00')
        self.assertLess(self.error(table, DRIFTER), 5)

    def test_propagation_across_a_gap(self):
        covariance = np.diag([1., 1, 1, 1e-10, 1e-10, 1e-10]).tolist()
        table, obj = self.run_build(
            DRIFTER, [], first=250, days=1, propagate_only=True,
            uncertainty=dict(epoch_tt=EPOCH, covariance=covariance))
        self.assertLess(self.error(table, DRIFTER), .01)
        self.assertEqual(obj['state'], DRIFTER.tolist())
        self.assertFalse(obj['diagnostics']['promotable'])
        self.assertGreater(obj['uncertainty']['daily'][0]['search_radius_as'], 0)
        _, obj = self.run_build(DRIFTER, [], first=250, days=1, propagate_only=True)
        self.assertIsNone(obj['uncertainty']['daily'][0]['search_radius_as'])
        # A state given at an epoch after the last observation must
        # still support pressure trials starting on the observation date.
        _, obj = self.run_build(CRUISER, [], propagate_only=True, active=True,
                                latest='2028-03-15T00:00:00Z')
        self.assertTrue(obj['uncertainty']['daily'])

    def test_contradictory_requests(self):
        records = self.observe(DRIFTER, [1])
        for given, extra in (([], {}), (records, dict(propagate_only=True)),
                             (records + records[:1], {}), (records, dict(fit_from_utc='2028-04-01'))):
            with self.assertRaises(ValueError):
                self.run_build(DRIFTER, given, **extra)


if __name__ == '__main__':
    unittest.main()
