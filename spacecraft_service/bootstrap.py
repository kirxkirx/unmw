"""One-time import of the reviewed optical study, independent of its Python code."""
from collections import defaultdict
from contextlib import closing
import io
import json

from . import ledger


def optical_seed(target, state, through):
    """A Project Pluto optical H state in mean-of-date axes, never orbital elements."""
    import numpy as np
    import erfa
    from astropy.time import Time

    if not (state['format']=='Project Pluto H' and target['cospar']==state['cospar']
            and target['active'] and state['source'].startswith('https://www.projectpluto.com/tles/')):
        raise ValueError('Wrong optical H state')
    stamp = Time(state['mjd_tt'], format='mjd', scale='tt')
    rotation = erfa.pmat06(stamp.jd1,stamp.jd2).T
    target['state'] = np.r_[rotation @ state['position_km'],rotation @ state['velocity_km_s'],
                            target['state'][6]].tolist()
    target['dynamics']['epoch_tt'] = stamp.isot
    target['provenance']['prior'] = dict(
        source='Bill Gray, Project Pluto', url=state['source'], sha256=state['source_sha256'],
        epoch_tt=stamp.isot[:10], observations_through=through, type='optical H state',
        role='initial state and weak prior')


def bootstrap(root, data):
    """Load vetted pairs, their actual pixels and optical reports from a private export."""
    from PIL import Image
    from .preview_stamps import encode_webp, ZOOM
    raw = (data/'snapshot.json').read_bytes()
    if ledger.digest(raw) != SNAPSHOT:
        raise ValueError('Expected the reviewed 20261229-pairs1 snapshot')
    snapshot = json.loads(raw)
    gallery = json.loads((data/'previews.json').read_bytes())
    if gallery['release'] != snapshot['release']:
        raise ValueError('Inconsistent bootstrap gallery')
    ledger.initialize(root)
    with closing(ledger.database(root)) as db, db:
        targets = {}
        for obj in snapshot['objects']:
            active = obj['cospar']=='2019-040A'
            name = obj['cospar']
            target = {k:obj[k] for k in ('name','cospar','norad','state','dynamics','provenance')}
            target.update(active=active, fit_from_utc='2026-11-01', validity_days=4 if active else 14)
            # The Nov-Dec 2026 gap for Spektr-RG alone exceeded 39 days.
            # This affects the private image search only.
            target.update(search_arcsec=45, recovery_arcsec=300, recovery_days=60 if active else 365)
            targets[name] = target
            provenance = target['provenance']
            collections = provenance.pop('collections')
            provenance.pop('dynamics',None)
            if active:
                seed = (data/'Project-Pluto-Spektr-RG.json').read_bytes()
                if ledger.digest(seed)!=H_STATE:
                    raise ValueError('Unreviewed optical H state')
                optical_seed(target, json.loads(seed), provenance['prior']['observations_through'])
            expected = []
            for product in collections:
                payload = (data/product['file']).read_bytes()
                if ledger.digest(payload)!=product['sha256']:
                    raise ValueError('MPC checksum mismatch')
                ledger.save_bytes(root/'imports', payload, 'mpc')
                lines = payload.decode('ascii').splitlines()
                if product['role']=='survey':
                    expected.extend(lines)
                    continue
                groups = defaultdict(list)
                for line in lines:
                    groups[line[5:12].strip()].append(line)
                for report in product['reports']:
                    alias = report['id']
                    ledger.put_report(db,name,alias,report['url'],product['sha256'],groups.pop(alias))
                if groups:
                    raise ValueError('Unattributed observations')
            pairs = gallery['objects'][name]
            measured = [s for p in pairs for f in p['science'] for s in f['mpc'].splitlines()]
            if sorted(expected)!=sorted(measured):
                raise ValueError('Incomplete TTU image set')
        ledger.update(db,'targets',targets)
        ledger.update(db,'sites',snapshot['sites'])
        for target, pairs in gallery['objects'].items():
            for pair in pairs:
                pixels = {}
                for frame in pair['science']+pair['references']:
                    src = frame['src']
                    original = (data/'stamps'/src).read_bytes()
                    if ledger.digest(original)!=gallery['hashes'][src]:
                        raise ValueError('Mismatched stamp')
                    side = pair['side'] * ZOOM
                    im = Image.open(io.BytesIO(original)).convert('L')
                    pixels[src] = encode_webp(im.resize((side,side),Image.Resampling.LANCZOS))
                stored = ledger.prepare(root/'stamps',target,pair,pixels)
                ledger.ingest(root,db,target,stored,root/'stamps')
    return snapshot


# These pin the one-time migration only. Later updates have their own provenance.
SNAPSHOT = "16309dd60b50cb3860b6589f3f39321ba365b9ee4d0d6dc57fe67eef88444b5f"
H_STATE = "a0c7594e501925438261ec1468dc8c0ad0ace3b237c11235a916e06c69f62902"
