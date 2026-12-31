"""Offline numerical checks. See README.md for the optional frozen fit."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from . import bootstrap, ledger, manage, orbit, publication
from .ephemeris import line_of_sight, metadata, open_release, position, query


class OrbitTest(unittest.TestCase):
    def test_station_weight_follows_robust_two_dimensional_loss(self):
        x = np.array([[0., 0.], [12., -16.], [20., 0.], [20., 0.]])
        adjusted = orbit.residuals_with_loss(x, np.array([1., 1., 1., .25])).reshape(-1, 2)
        length = np.linalg.norm(adjusted, axis=1)
        self.assertEqual(length[0], 0.)
        self.assertAlmostEqual(length[1], length[2])
        self.assertAlmostEqual(length[2], 4*length[3])
        self.assertLess(length[2], 10.)
        self.assertAlmostEqual(adjusted[1, 0]/adjusted[1, 1], -.75)

    @unittest.skipUnless(os.environ.get('NMW_SPACECRAFT_FIXTURE'), 'private optical fixture not configured')
    def test_cutoff_cannot_strand_an_impulse(self):
        data = Path(os.environ['NMW_SPACECRAFT_FIXTURE']).resolve()/'bootstrap/data'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bootstrap.bootstrap(root, data)
            cli = ['--state', tmp]
            code = '2019-040A'
            policy = cli + ['policy', code]
            manage.main(policy + ['--impulse-utc','2026-11-07','--impulse-utc','2026-12-08T01:02:03Z'])
            with closing(ledger.database(root)) as db:
                original = ledger.read(db,'targets')[code]
            self.assertEqual(original['impulses_utc'], ['2026-11-07T00:00:00Z','2026-12-08T01:02:03Z'])
            path = data/'Project-Pluto-Spektr-RG.json'
            new = json.loads(path.read_bytes())
            new.update(observations_through='2026-11-30', mjd_tt=61375.)
            update = cli + ['optical-state', code, str(path), ledger.digest(path.read_bytes())]
            with patch('spacecraft_service.sources.optical_state',return_value=new):
                with self.assertRaisesRegex(ValueError,'Clear or revise'):
                    manage.main(update)
                with closing(ledger.database(root)) as db:
                    self.assertEqual(original, ledger.read(db,'targets')[code])
                manage.main(policy + ['--clear-impulses'])
                manage.main(update)
            with closing(ledger.database(root)) as db:
                obj = publication.inputs(db)[0][1]
                self.assertEqual(obj['fit_from_utc'], '2026-12-01')
                self.assertEqual(len(obj['records']), 22)

    @unittest.skipUnless(os.environ.get('NMW_SPACECRAFT_FIXTURE'), 'private optical fixture not configured')
    def test_reviewed_fit(self):
        # Use the bootstrap directory and compiled library, never a live ledger.
        base = Path(os.environ['NMW_SPACECRAFT_FIXTURE']).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bootstrap.bootstrap(root, base/'bootstrap/data')
            with closing(ledger.database(root)) as db:
                objects, sites, _, gallery, _ = publication.inputs(db)
            self.assertEqual([len(gallery[obj['cospar']]) for obj in objects], [13, 11])
            with redirect_stdout(StringIO()) as output:
                manage.main(['--state', tmp, 'fit', '--date', '2026-12-31',
                             '--kernel', str(base/'bootstrap/de440s.bsp'), '--library', str(base/'gravity.so')])
            version = (root/'last-build').read_text().strip()
            self.assertEqual(output.getvalue().splitlines()[-1], './spacecraft_admin.sh promote '+version)
            with closing(open_release(root/'releases'/version)[1]) as conn:
                self.check_release(metadata(conn), sites, objects[1]['state'], base)

    def check_release(self, db, sites, initial_rg, base):
        objects = db['objects']
        self.assertEqual([o['inputs'] for o in objects],
                         [dict(public=220, TTU=14), dict(public=31, TTU=22)])
        self.assertNotEqual(objects[1]['state'], initial_rg)
        # The public table includes all of April 30 UTC. The cutoff for
        # ordinary measurements still comes from the observations.
        start, end = 2461402.5, 2461526.5
        self.assertEqual((db['start'], db['table_end']), (start, end))
        params = dict(site=['TTU'], jd=[str(start), str(end-0.00001), str(end)])
        response = query(db, params)
        self.assertEqual(response['sources']['2019-040A']['dynamics']['orbit_fit'], 'NMW-TexasTech')
        first, last, outside = [e['targets'] for e in response['epochs']]
        for a, b, c in zip(first, last, outside):
            self.assertFalse(a['recovery'])
            self.assertEqual(b['mode'], 'combined')
            self.assertTrue(b['recovery'])
            self.assertEqual(b['status'], 'warning_only')
            self.assertLess(b['nominal_end'], b['end'])
            self.assertEqual(c['status'], 'outside_validity')
            self.assertNotIn('ra', c)
        # Compare the last day's off-grid direction with direct integration
        # of the fitted Spektr-RG state, independently of the stored samples.
        rg = objects[1]
        utc = orbit.Time([end-.12345], format='jd', scale='utc')
        epoch = orbit.Time(rg['dynamics']['epoch_tt'], format='isot', scale='tt')
        times = (utc.tt-epoch).sec
        observer = orbit.earth_matrix(utc).transpose(0,2,1) @ sites['TTU']
        with closing(orbit.SPK.open(str(base/'bootstrap/de440s.bsp'))) as kernel:
            model = orbit.Dynamics(kernel, base/'gravity.so', epoch, times)
            ray = model.look(np.array(rg['state']), 0., times, observer)[0][0]
        table = line_of_sight(db, utc.jd[0], sites['TTU'], 1)
        angle = np.arctan2(orbit.norm(np.cross(ray,table)), np.dot(ray,table))
        self.assertLess(angle * orbit.ARCSEC, .001)
        # Includes the TTU station, light time and interpolation between samples.
        jd = 2461402.57656
        for i, (ra, dec) in enumerate([(134.27990427, 2.77265467), (87.57057306, 30.75895308)]):
            obj = objects[i]
            self.assertLess(obj['ttu_fit_as'][0], 2.5)
            self.assertLess(obj['public_fit_as'][0], 1.)
            self.assertEqual(bool(obj['diagnostics']['coherent_offsets']), i == 1)
            self.assertEqual(obj['diagnostics']['maneuver_suspected'], i == 1)
            self.assertFalse(obj['uncertainty']['calibrated'])
            self.assertTrue(obj['uncertainty']['daily'])
            result = position(db, jd, sites['TTU'], i)
            self.assertAlmostEqual(result['ra_deg'], ra, delta=.5/3600)
            self.assertAlmostEqual(result['dec_deg'], dec, delta=.5/3600)
        # Neither expiration nor suspension suppresses a different spacecraft.
        objects[0]['end'] = start
        for suspended, status in [(False, 'outside_validity'), (True, 'suspended')]:
            objects[0]['suspended'] = suspended
            rows = query(db, dict(site=['TTU'], jd=[str(jd)]))['epochs'][0]['targets']
            self.assertEqual([r['status'] for r in rows], [status, 'warning_only'])
            self.assertNotIn('ra', rows[0])
