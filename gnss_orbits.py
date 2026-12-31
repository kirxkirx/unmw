"""Topocentric GNSS trails for the clock check. SP3 positions are km in ITRS."""
from datetime import datetime, timedelta, timezone
import gzip
from pathlib import Path
import tempfile
import urllib.request

import erfa
import numpy as np
from astropy.coordinates.builtin_frames.utils import get_polar_motion
from astropy.time import Time, TimeDelta
from scipy.interpolate import make_interp_spline


def download(url, path):
    """Cache only complete downloads. Do not replace a good copy on a network error."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read(16 * 1024 * 1024)
    if path.suffix == '.gz':
        if not gzip.decompress(data).startswith(b'#'):
            raise ValueError('Invalid ESA product')
    elif b' 51544.00 ' not in data:
        raise ValueError('Invalid IERS product')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    Path(out.name).replace(path)
    return path


def nightly_orbit(cache, first, last):
    """Pick one 48 h ESA ultra-rapid file covering the entire observing interval."""
    # A product starting at 00/06/12/18 GPS contains a day of observations
    # followed by a day of predictions. Allow time for publication.
    t = min(first - timedelta(hours=1), datetime.now(timezone.utc) - timedelta(hours=30))
    t = t.replace(hour=6*(t.hour//6), minute=0, second=0, microsecond=0)
    errors = []
    for _ in range(3):
        if t + timedelta(hours=48, minutes=-10) <= last:
            break
        week = (t.date() - datetime(1980, 1, 6).date()).days // 7
        name = f'ESA0OPSULT_{t:%Y%j%H}00_02D_05M_ORB.SP3.gz'
        path = cache / name
        if path.is_file():
            return path
        try:
            return download(f'https://navigation-office.esa.int/products/gnss-products/{week}/{name}', path)
        except (OSError, ValueError, EOFError) as exc:
            errors.append(f'{name} ({exc})')
        t -= timedelta(hours=6)
    raise RuntimeError('No covering ESA product. Supply --sp3. ' + ', '.join(errors))


class Orbits:
    def __init__(self, path):
        # Keep only satellites with complete positions on a regular grid.
        # Missing epochs must not displace one satellite by a sample.
        epochs, frames = [], []
        gps = False
        with (gzip.open if path.suffix == '.gz' else open)(path, 'rt') as src:
            for line in src:
                if line.startswith('%c') and 'GPS' in line.split():
                    gps = True
                elif line.startswith('* '):
                    fields = line[1:].split()
                    epoch = datetime(*map(int, fields[:5])) + timedelta(seconds=float(fields[5]))
                    epochs.append(epoch)
                    frames.append({})
                elif line.startswith('P') and frames:
                    xyz = tuple(float(line[i:i+14]) for i in (4, 18, 32))
                    if 15000 < np.linalg.norm(xyz) < 50000:
                        frames[-1][line[1:4]] = xyz
        if not gps or len(epochs) < 10:
            raise ValueError('Expected at least ten GPS-time SP3 position epochs')
        self.sats = sorted(set.intersection(*(set(f) for f in frames)))
        offsets = np.array([(t-epochs[0]).total_seconds() for t in epochs])
        if not self.sats or not (0 < offsets[1] <= 900 and np.all(np.diff(offsets) == offsets[1])):
            raise ValueError('Incomplete SP3 data or unsupported sampling')
        self.start = (epochs[0]-datetime(1980, 1, 6)).total_seconds()
        self.end = self.start + offsets[-1]
        self.orbit = make_interp_spline(offsets, [[f[s] for s in self.sats] for f in frames], k=9)

    def sky(self, times, sites):
        """Astrometric sky directions on a plate registered to distant stars."""
        seconds = times.gps - self.start
        if np.any(seconds < .2) or np.any(times.gps > self.end):
            raise ValueError('SP3 does not cover exposure and light travel time')
        rotation = erfa.c2t06a(times.tt.jd1, times.tt.jd2, times.ut1.jd1,
                               times.ut1.jd2, *get_polar_motion(times))
        # Retard the satellite and rotate emission axes back to reception
        # axes. The observer is at reception. Time.gps includes leap seconds.
        xyz = self.orbit(seconds)
        tau = np.linalg.norm(xyz-sites[:, None, :], axis=2) / 299792.458
        xyz -= self.orbit(seconds, nu=1) * tau[:, :, None]
        xyz += .5*self.orbit(seconds, nu=2) * tau[:, :, None]**2
        xyz[:, :, :2] += (-7.2921151467e-5*tau[:, :, None]
                          * np.stack([-xyz[:, :, 1], xyz[:, :, 0]], axis=2))
        ray = np.einsum('nji,nkj->nki', rotation, xyz-sites[:, None, :])
        # Diurnal aberration is common to the stars and satellite. Undo
        # annual stellar aberration to match the catalog frame of the WCS.
        astro, _ = erfa.apci13(times.tt.jd1, times.tt.jd2)
        cirs = np.einsum('nij,nkj->nki', astro['bpn'], ray)
        ra, dec = erfa.aticq(*erfa.c2s(cirs), astro[:, None])
        return np.stack([np.degrees(ra) % 360, np.degrees(dec)], axis=2)

    def tracks(self, frames):
        times = Time([f['utc'] for f in frames], scale='utc')
        duration = np.array([f['seconds'] for f in frames])
        sites = np.stack([f['site'] for f in frames])
        return np.stack([self.sky(times + TimeDelta(duration*p, format='sec'), sites)
                         for p in (0., .5, 1.)], axis=2)
