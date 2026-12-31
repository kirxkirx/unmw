"""Fit orbits of distant spacecraft to optical astrometry and tabulate them.

    from spacecraft_service import orbit
    release = orbit.build(objects, sites, start, end,
                          '/path/de440s.bsp', '/path/gravity.so')

Needs numpy, scipy, astropy, pyerfa, jplephem, the JPL DE440s kernel and
gravity.so. The build command for the library is in gravity.c. Nothing here uses
the network, reads element sets or holds a starting state. The caller selects
the observations and provides every seed. See build() for the data layout.
"""
from contextlib import closing
from copy import copy
import ctypes
from datetime import date
from functools import partial
import re
from types import SimpleNamespace

import erfa
import numpy as np
from astropy.utils import iers

# Leap seconds and UT1 come from the installed tables, never from the network.
iers.conf.auto_download = False

from astropy.time import Time, TimeDelta  # noqa: E402
from jplephem.spk import SPK  # noqa: E402
from scipy.optimize import least_squares  # noqa: E402

DAY = 86400.0
LIGHT = 299792.458  # km/s
ARCSEC = np.degrees(1)*3600
EARTH_SPIN = 7.292115e-5  # rad/s
GRID = 1800.0  # s between rows of the ephemeris table passed to gravity.so
PAD = 3  # extra samples at each end, for interpolation and centered rates
SURVEY = 'TTU'  # station label of our own measurements
PARAMETERS = ['x_km', 'y_km', 'z_km', 'vx_km_s', 'vy_km_s', 'vz_km_s', 'area_mass_m2_kg']

# Research assumptions, not calibrated errors.
SIGMA, OTHER_SIGMA = {SURVEY: 1.5}, 0.7  # arcsec per axis
CLOCK, OTHER_CLOCK = {SURVEY: 1.0}, 0.1  # s, applied along the apparent motion
NIGHT_WEIGHT = 4  # positions one station can count for in one night
LOSS = 1.5  # sigma where the soft L1 loss turns linear
SEED_DAYS = 30  # older seeds get a wider prior and a new fit epoch
PRESSURE_ARC = 14  # days, and at least four nights, to fit the pressure
TRIAL_PRESSURE = 0.2  # relative change after the last observation
TRIAL_VELOCITY = 3e-5  # km/s, impulse of an active spacecraft at that time
IMPULSE_SIGMA = 1e-4  # km/s per axis, regularization for a selected gap

# Solver units and one sigma of the seed, in the order of PARAMETERS. A drifting
# object has a prior only loose enough to keep short arcs solvable. An active one
# leans on its seed and keeps the pressure of the seed. The other two entries are
# the offset in arcsec that marks a visit and the longest forecast in days.
PASSIVE = SimpleNamespace(
    unit=(2., 2., 2., 1e-5, 1e-5, 1e-5, 1e-3),
    prior=(1e3, 1e3, 1e3, 1e-2, 1e-2, 1e-2, 2e-3), coherent=5.0, horizon=30)
ACTIVE = SimpleNamespace(
    unit=(100., 100., 100., 3e-5, 3e-5, 3e-5),
    prior=(100., 100., 100., 3e-5, 3e-5, 3e-5), coherent=1.5, horizon=10)


class FitError(RuntimeError):
    """An orbit that must not be used: no convergence or unphysical motion."""


def norm(vectors):
    return np.linalg.norm(vectors, axis=-1)


def sexagesimal(text):
    parts = text.replace('-', ' ').replace('+', ' ').split()
    if len(parts) not in (2, 3):
        raise ValueError(f'invalid angle {text!r}')
    value = sum(float(part)/60**k for k, part in enumerate(parts))
    return -value if '-' in text else value


def decode(station, line):
    """Return midnight UTC as a JD, the day fraction, RA and Dec in radians."""
    line = line.rstrip('\r\n')
    if len(line) != 80 or line[14] not in 'VBC':
        raise ValueError(f'unsupported record {line!r}')
    # An MPC station must match its record. Roving records carry code 247.
    if re.fullmatch('[0-9A-Za-z][0-9]{2}', station) and line[77:] not in (station, '247'):
        raise ValueError(f'station {station} does not match record {line!r}')
    day = float(line[23:32])
    midnight = date(int(line[15:19]), int(line[20:22]), int(day)).toordinal() + 1721424.5
    ra, dec = 15*sexagesimal(line[32:44]), sexagesimal(line[44:56])
    if not (0 <= ra < 360 and abs(dec) <= 90):
        raise ValueError(f'invalid position in record {line!r}')
    return midnight, day % 1, np.radians(ra), np.radians(dec)


def ut1_minus_utc(times):
    """Read UT1-UTC from the tables installed with astropy.

    Outside a table its end value holds. Update the installed tables regularly.
    """
    for table in (iers.IERS_A, iers.IERS_B):
        try:
            return table.open().ut1_utc(times, return_status=True)[0]
        except OSError:  # older astropy has no IERS-A file of its own
            continue
    raise RuntimeError('no installed table of UT1')


def earth_matrix(times):
    """Rotation from J2000 to the Earth-fixed frame without polar motion."""
    times.delta_ut1_utc = ut1_minus_utc(times)
    tt, ut1 = times.tt, times.ut1
    return erfa.c2t06a(tt.jd1, tt.jd2, ut1.jd1, ut1.jd2, 0., 0.)


def tangent(ra, dec):
    """Unit vectors toward positions, and east and north of them."""
    zero = np.zeros_like(ra)
    return (np.column_stack([np.cos(dec)*np.cos(ra), np.cos(dec)*np.sin(ra), np.sin(dec)]),
            np.column_stack([-np.sin(ra), np.cos(ra), zero]),
            np.column_stack([-np.sin(dec)*np.cos(ra), -np.sin(dec)*np.sin(ra), np.cos(dec)]))


def offsets(line, centre, east, north):
    """Offsets of sight lines in arcsec east and north, exact in length at any distance."""
    unit = line/norm(line)[:, None]
    flat = np.column_stack([(unit*east).sum(1), (unit*north).sum(1)])
    sine = norm(flat)
    angle = np.arctan2(sine, (unit*centre).sum(1))
    return flat*np.divide(angle, sine, out=np.ones_like(sine), where=sine > 0)[:, None]*ARCSEC


def derivatives(function, x, step=0.01):
    """Central differences in units of x. The parameter is the last axis."""
    result = np.stack([(function(x + d) - function(x - d))/(2*step)
                       for d in step*np.eye(len(x))], axis=-1)
    if not np.isfinite(result).all():
        raise FitError('the orbit diverged while computing derivatives')
    return result


class Dynamics:
    """Forces and integrator on a time axis of TT seconds from one epoch."""

    def __init__(self, ephemeris, library, epoch, times, impulses=()):
        self.ephemeris, self.epoch = ephemeris, epoch
        self.impulses = tuple(impulses)  # assumed times, TT seconds from epoch
        # Cover every requested time and a day around it, whatever the epoch.
        first = int(np.floor((min(0., np.min(times)) - DAY)/GRID)) - 2
        last = int(np.ceil((max(0., np.max(times)) + DAY)/GRID)) + 3
        tt = Time(epoch.jd1, epoch.jd2 + np.arange(first, last + 1)*GRID/DAY,
                  format='jd', scale='tt')
        jd = tt.tdb.jd
        barycenter = ephemeris[0, 3].compute(jd)
        earth = ephemeris[3, 399].compute(jd)
        sun, venus, jupiter, saturn = [
            ephemeris[0, body].compute(jd) - barycenter - earth for body in (10, 2, 5, 6)]
        moon = ephemeris[3, 301].compute(jd) - earth
        pole = erfa.pnm06a(tt.jd1, tt.jd2)[:,2,:].T
        self.table = np.ascontiguousarray(
            np.vstack([sun, moon, venus, jupiter, saturn, pole]).T, dtype=np.float64)
        self.origin = -first
        epoch.delta_ut1_utc = ut1_minus_utc(epoch)
        self.era = float(erfa.era00(epoch.ut1.jd1, epoch.ut1.jd2))

        array = np.ctypeslib.ndpointer(dtype=np.float64, flags='C_CONTIGUOUS')
        real, integer = ctypes.c_double, ctypes.c_int
        self._integrate = ctypes.CDLL(str(library)).propagate
        self._integrate.argtypes = [array, real, array, integer, real, real, real,
                                    array, integer, array]
        self._integrate.restype = integer

    def propagate(self, state, times, start=0.):
        """Geocentric J2000 km and km/s at times, from a state valid at start."""
        state = np.ascontiguousarray(state, dtype=np.float64)
        times = np.asarray(times, dtype=np.float64)
        if state.shape == (7,):
            return self._coast(state, times, start)
        # The expanded state is used only in the fit. Never pass a jump
        # parameter to GSL or apply it again to the released post-event state.
        if state.shape != (7 + 3*len(self.impulses),):
            raise ValueError('expected a state and three components per impulse')
        body = state[:7].copy()
        result = np.empty((len(times), 6))
        previous = -np.inf
        for t, delta in zip(self.impulses, state[7:].reshape(-1, 3)):
            if t <= start:
                raise ValueError('impulses must follow the seed in increasing order')
            use = (times >= previous) & (times < t)
            segment = self._coast(body, np.r_[times[use], t], start)
            result[use] = segment[:-1]
            body[:6] = segment[-1]
            body[3:6] += delta
            previous = start = t
        use = times >= previous
        result[use] = self._coast(body, times[use], start)
        return result

    def _coast(self, state, times, start):
        result = np.full((len(times), 6), np.nan)
        for side in (times < start, times >= start):
            index = np.flatnonzero(side)
            if not len(index):
                continue
            index = index[np.argsort(np.abs(times[index] - start), kind='stable')]
            block = np.empty((len(index), 6))
            status = self._integrate(state, start, self.table, len(self.table), GRID,
                                     self.origin, self.era, times[index], len(index), block)
            if status:
                raise FitError(f'integration stopped with GSL status {status}')
            result[index] = block
        if not np.isfinite(result).all():
            raise FitError('integration gave a state that is not finite')
        return result

    def earth_velocity(self, times):
        """Barycentric velocity of the geocenter in km/s."""
        jd = Time(self.epoch.jd1, self.epoch.jd2 + np.asarray(times)/DAY,
                  format='jd', scale='tt').tdb.jd
        return sum(self.ephemeris[pair].compute_and_differentiate(jd)[1]
                   for pair in ((0, 3), (3, 399))).T/DAY

    def look(self, state, start, times, observer=0.):
        """Astrometric sight lines with light time, and the geocentric states."""
        body = self.propagate(state, times, start)
        velocity = body[:, 3:] + self.earth_velocity(times)
        line = body[:, :3] - observer
        delay = norm(line)/LIGHT
        delay = norm(line - velocity*delay[:, None])/LIGHT
        return line - velocity*delay[:, None], body


class Observations:
    """Decoded records with the geometry and weights that a fit reuses."""

    def __init__(self, records, sites, epoch, trail_errors=None):
        missing = {station for station, _ in records} - set(sites)
        if missing:
            raise ValueError(f'no coordinates for stations {sorted(missing)}')
        if len({tuple(record) for record in records}) != len(records):
            raise ValueError('duplicate observation records')
        midnight, fraction, ra, dec = np.array([decode(*record) for record in records]).T
        self.utc = Time(midnight, fraction, format='jd', scale='utc')
        self.t = (self.utc.tt - epoch).sec
        self.centre, self.east, self.north = tangent(ra, dec)

        self.station = np.array([station for station, _ in records])
        self.survey = self.station == SURVEY
        ground = np.array([sites[station] for station, _ in records])
        self.observer = np.einsum('nji,nj->ni', earth_matrix(self.utc), ground)
        self.sigma = np.array([SIGMA.get(s, OTHER_SIGMA) for s, _ in records])
        self.position_cov = self.sigma[:, None, None]**2*np.eye(2)
        if trail_errors:
            for i, (station, line) in enumerate(records):
                if station == SURVEY and line in trail_errors:
                    extra = np.asarray(trail_errors[line])
                    if (extra.shape != (2,2) or not np.all(np.isfinite(extra))
                            or not np.allclose(extra, extra.T) or np.linalg.eigvalsh(extra).min() < -1.e-8):
                        raise ValueError('Invalid trail covariance')
                    self.position_cov[i] += extra
        self.clock = np.array([CLOCK.get(s, OTHER_CLOCK) for s, _ in records])

        # Group by local night, so that 0h UTC does not split a visit.
        longitude = np.arctan2(ground[:, 1], ground[:, 0])/(2*np.pi)
        self.night = np.floor(self.utc.jd + longitude).astype(int)
        labels = [f'{s} {n}' for s, n in zip(self.station, self.night)]
        self.visit = np.unique(labels, return_inverse=True)[1]

    def weights(self, keep):
        # Held-out positions must not reduce the weight of a sparse visit.
        visits = self.visit[keep]
        return np.minimum(1, NIGHT_WEIGHT/np.bincount(visits)[visits])

    def miss(self, dynamics, state, start):
        """Predicted minus observed positions in arcsec east and north."""
        line, _ = dynamics.look(state, start, self.t, self.observer)
        return offsets(line, self.centre, self.east, self.north)

    def whitening(self, dynamics, state, start):
        """Matrices that turn offsets into sigma, with clock errors along the motion."""
        line, body = dynamics.look(state, start, self.t, self.observer)
        velocity = body[:, 3:] - np.cross([0, 0, EARTH_SPIN], self.observer)
        motion = np.column_stack([(velocity*self.east).sum(1), (velocity*self.north).sum(1)])
        motion *= (ARCSEC*self.clock/norm(line))[:, None]
        covariance = self.position_cov + motion[:, :, None]*motion[:, None, :]
        return np.linalg.inv(np.linalg.cholesky(covariance))

    def sigmas(self, dynamics, state, start):
        """Length of each offset in units of its assumed error."""
        white = self.whitening(dynamics, state, start)
        return norm(np.einsum('nij,nj->ni', white, self.miss(dynamics, state, start)))


def residuals_with_loss(whitened, weights, scale=LOSS):
    """Robustify the two-coordinate offset before multiplying by sqrt(weight)."""
    squared = np.sum(whitened**2,axis=1)
    correction = np.sqrt(2/(1+np.sqrt(1+squared/scale**2)))
    return (whitened * (correction*weights)[:,None]).ravel()


def solve(dynamics, obs, keep, start, at, policy, growth, free):
    """Fit the kept observations with a Gaussian prior around the state start at time at.

    The soft L1 loss acts on the whitened length of each position. The weight of
    the station and night follows, and the prior stays quadratic. A first pass
    with a wide loss brings in a distant seed. free is the number of parameters.
    """
    unit = np.array(policy.unit[:free])
    sigma = np.array(policy.prior[:free])
    sigma[:6] *= growth
    jumps = len(start) - 7
    if jumps:
        if policy is not ACTIVE or free != 6 or jumps != 3*len(dynamics.impulses):
            raise ValueError('only active spacecraft with fixed pressure can use impulses')
        unit = np.r_[unit, np.full(jumps, IMPULSE_SIGMA)]
        sigma = np.r_[sigma, np.full(jumps, IMPULSE_SIGMA)]
    count = 2*int(keep.sum())
    weight = obs.weights(keep)

    def state(x):
        delta = x*unit
        return start + np.r_[delta[:free], np.zeros(7 - free), delta[free:]]

    def cost(x, white, width):
        try:
            e = np.einsum('nij,nj->ni', white, obs.miss(dynamics, state(x), at))[keep]
        except FitError:
            return np.full(count + len(unit), np.inf)  # makes scipy shorten the step
        return np.r_[residuals_with_loss(e, np.sqrt(weight), width), x*unit/sigma]

    x = np.zeros(len(unit))
    for width in (None, LOSS):
        white = obs.whitening(dynamics, state(x), at)
        if width is None:
            width = max(LOSS, 3*np.median(obs.sigmas(dynamics, state(x), at)[keep]))
        function = partial(cost, white=white, width=width)
        answer = least_squares(function, x, jac=partial(derivatives, function),
                               x_scale='jac', max_nfev=80)
        x = answer.x
    if not answer.success:
        raise FitError('the fit did not converge')
    chi2 = (answer.fun[:count]**2).sum()/max(1., 2*weight.sum() - len(unit))
    _, values, axes = np.linalg.svd(answer.jac, full_matrices=False)
    if values[-1] <= values[0] * np.finfo(float).eps * max(answer.jac.shape):
        raise FitError('ill-conditioned fit')
    root = unit[:, None]*axes.T/values
    covariance = root @ root.T*max(1., chi2)
    return SimpleNamespace(state=state(x), covariance=covariance, chi2=float(chi2),
                           pull=float(np.abs(x*unit/sigma).max()))


def post_impulse(dynamics, fit):
    """Marginalize the full joint fit onto the state just after the last jump."""
    at = dynamics.impulses[-1]
    epoch = dynamics.epoch + TimeDelta(at, format='sec')
    state = fit.state
    scale = np.r_[ACTIVE.unit, np.full(len(state)-7, IMPULSE_SIGMA)]

    def final(x):
        delta = x*scale
        trial = state + np.r_[delta[:6], 0., delta[6:]]
        return dynamics.propagate(trial, [at])[0]

    zero = np.zeros(len(scale))
    jac = derivatives(final, zero)/scale
    return (np.r_[final(zero), state[6]], jac @ fit.covariance @ jac.T, epoch)


def timing_trials(dynamics, obs, initial):
    """Vary only the last assumed epoch within its observation gap.

    Keep the alternative states at the last observation for later recovery
    forecasts. These fits test sensitivity, never select a maneuver date.
    """
    last_jump = dynamics.impulses[-1]
    left = obs.t[obs.t < last_jump].max()
    right = obs.t[obs.t >= last_jump].min()
    trials = []
    for fraction in (.05, .25, .75, .95):
        at = left + fraction*(right-left)
        model = copy(dynamics)  # share the read-only DE440s table and integrator
        model.impulses = (*dynamics.impulses[:-1], at)
        trial = dict(assumed_utc=(model.epoch+TimeDelta(at, format='sec')).utc.isot+'Z')
        try:
            fit = solve(model, obs, np.ones(len(obs.t), dtype=bool), initial, 0., ACTIVE, 1., 6)
            pv = model.propagate(fit.state, [obs.t.max()])[0]
            trial.update(state_at_latest=np.r_[pv, fit.state[6]].tolist(),
                         delta_v_m_s=float(1000*norm(fit.state[-3:])))
        except FitError as error:
            trial['error'] = str(error)
        trials.append(trial)
    return trials


def forecast(dynamics, state, at, covariance, since, jd, policy, trials=()):
    """Describe how far the geocentric position may stray, day by day.

    The ellipse is the linearized one sigma of the fit. The trials are the shifts
    from a pressure change and, if the spacecraft is active, the worst of three
    small impulses, both at the time since. None of this is calibrated.
    """
    times = (Time(jd, format='jd', scale='utc').tt - dynamics.epoch).sec
    line, _ = dynamics.look(state, at, times)
    frame = tangent(np.arctan2(line[:, 1], line[:, 0]),
                    np.arctan2(line[:, 2], norm(line[:, :2])))

    def sky(trial, start):
        return offsets(dynamics.look(trial, start, times)[0], *frame)

    base = np.r_[dynamics.propagate(state, [since], at)[0], state[6]]

    def shift(parameter, change):
        return norm(sky(base + change*np.eye(7)[parameter], since))*(times > since)

    pressure = shift(6, TRIAL_PRESSURE*state[6])
    impulse = np.zeros(len(times))
    if policy is ACTIVE:
        impulse = np.max([shift(k, TRIAL_VELOCITY) for k in (3, 4, 5)], axis=0)
    rows = [dict(jd=float(t), ellipse_as=None, pressure_trial_as=round(float(p), 3),
                 velocity_trial_as=round(float(v), 3), search_radius_as=None)
            for t, p, v in zip(jd, pressure, impulse)]
    if covariance is None:
        return rows

    unit = np.array(policy.unit[:len(covariance)])
    fixed = np.zeros(7 - len(unit))
    design = derivatives(lambda x: sky(state + np.r_[x*unit, fixed], at), np.zeros(len(unit)))/unit
    values, vectors = np.linalg.eigh(np.einsum('kia,ab,kjb->kij', design, covariance, design))
    minor, major = np.sqrt(np.maximum(values, 0)).T
    angle = np.degrees(np.arctan2(vectors[:, 0, 1], vectors[:, 1, 1])) % 180
    radius = np.sqrt((3*major)**2 + pressure**2 + impulse**2)
    if trials:
        # The formal covariance is conditional on the chosen jump time.
        # Add the envelope of the alternate geocentric predictions outside
        # it, only for forecasts after the last measurement.
        changes = [norm(sky(row['state_at_latest'], since))
                   for row in trials if 'state_at_latest' in row]
        if changes:
            envelope = np.max(changes, axis=0)
            for k in np.flatnonzero(times >= since):
                radius[k] += envelope[k]
                rows[k]['timing_trial_as'] = round(float(envelope[k]), 3)
    for k, row in enumerate(rows):
        row['ellipse_as'] = [round(float(v), 3) for v in (major[k], minor[k], angle[k])]
        row['search_radius_as'] = round(float(radius[k]), 3)
    return rows


def visits(obs, before, after, policy):
    """Median observed minus computed offsets of each station and night."""
    rows = []
    for k in np.unique(obs.visit):
        members = np.flatnonzero(obs.visit == k)
        seed, fit = [-np.median(miss[members], axis=0) for miss in (before, after)]
        # Allow 0.5 arcsec for the catalog and plate solution of a visit.
        error = np.sqrt(obs.sigma[members[0]]**2/len(members) + .5**2)
        rows.append(dict(
            station=str(obs.station[members[0]]), first=str(min(obs.utc[members].isot)) + 'Z',
            positions=len(members), seed_offset_as=seed.round(3).tolist(),
            fit_offset_as=fit.round(3).tolist(),
            coherent=bool(len(members) > 1 and norm(fit) > max(policy.coherent, 3*error))))
    return sorted(rows, key=lambda row: row['first'])


def diagnose(obs, size, fit, groups, daily, policy, end):
    """Collect the facts for a review and the reasons against automatic promotion."""
    active = policy is ACTIVE
    days = np.sort(obs.t)/DAY
    nights = len(np.unique(obs.night))
    gap = float(np.diff(days).max()) if len(days) > 1 else 0.
    ahead = float(end - obs.utc.jd.max())
    outliers = int((size > 5).sum())
    coherent = [f"{v['station']} {v['first'][:10]}" for v in groups if v['coherent']]
    missed = [f"{v['station']} {v['first'][:10]}" for v in groups
              if active and v['positions'] > 1 and norm(v['seed_offset_as']) > 10]
    widest = max(row['search_radius_as'] for row in daily)
    checks = [
        (len(size) < 4, 'fewer than four positions'),
        (nights < 3, 'fewer than three observed nights'),
        (active and gap > 14, f'{gap:.0f} day gap inside the arc of an active spacecraft'),
        (ahead > policy.horizon, f'forecast reaches {ahead:.0f} days past the last observation'),
        (fit.chi2 > 4, f'residuals exceed the assumed errors, reduced chi2 {fit.chi2:.1f}'),
        (outliers > .1*len(size), f'{outliers} of {len(size)} positions are outliers'),
        (fit.pull > 3, f'the fit moved {fit.pull:.1f} sigma from the seed prior'),
        (coherent, 'coherent offsets remain at ' + ', '.join(coherent)),
        (missed, 'the seed missed ' + ', '.join(missed) + ' by more than 10 arcsec'),
        (widest > 1800, 'the uncertain region exceeds 1800 arcsec'),
    ]
    review = [text for failed, text in checks if failed]
    return dict(promotable=not review, review=review,
                maneuver_suspected=bool(active and (coherent or missed)),
                coherent_offsets=coherent, seed_misses=missed,
                arc_days=round(float(days[-1] - days[0]), 3), longest_gap_days=round(gap, 3),
                forecast_days=round(ahead, 3), nights=nights,
                stations=len(set(obs.station.tolist())), outliers=outliers,
                reduced_chi2=round(fit.chi2, 3), prior_pull_sigma=round(fit.pull, 3),
                visits=groups)


def spread(miss, mask):
    """Median and maximum offset in arcsec, or None without observations."""
    if not mask.any():
        return None
    return np.percentile(norm(miss[mask]), [50, 100]).round(3).tolist()


def impulse_times(obj, obs, epoch):
    """Accept only explicit epochs bracketed by observations of an active target."""
    dates = obj.get('impulses_utc', [])
    if not dates:
        return ()
    if not obj['active']:
        raise ValueError('an impulse requires an active target')
    times = (Time(dates, format='isot', scale='utc').tt - epoch).sec
    if not np.all(np.diff(np.r_[0., times]) > 0):
        raise ValueError('impulses must follow the seed in increasing order')
    segment = np.searchsorted(times, obs.t, side='right')
    if np.min(np.bincount(segment, minlength=len(times)+1)) < 2:
        raise ValueError('each fitted segment needs at least two positions')
    return tuple(times)


def track(obj, sites, utc, ephemeris, library, step):
    """Return the output entry of one object and its states at the table times."""
    policy = ACTIVE if obj['active'] else PASSIVE
    seed = np.array(obj['state'], dtype=float)
    if seed.shape != (7,) or not np.isfinite(seed).all() or not 0 < seed[6] < .1:
        raise ValueError('state must be six finite coordinates and a plausible area to mass ratio')
    records = [(station, line) for station, line in obj.get('records') or []]
    if bool(records) == bool(obj.get('propagate_only')):
        raise ValueError('give records to fit, or set propagate_only and give none')
    seed_epoch = obj['dynamics']['epoch_tt']
    epoch = Time(seed_epoch, format='isot', scale='tt')
    table = (utc.tt - epoch).sec
    result = {k: v for k, v in obj.items() if k not in ('records', 'active', 'impulses_utc', 'trail_errors')}
    result['dynamics'] = dict(
        obj['dynamics'], frame='Geocentric J2000', integrator='GSL rk8pd', kernel='JPL DE440s',
        solar_pressure_area_mass_m2_kg=float(seed[6]), pressure_parameter='fixed',
        maneuver_model=obj['dynamics'].get('maneuver_model', 'none'), step_seconds=step)
    daily_jd = np.unique(np.r_[np.arange(obj['start'], obj['end']), obj['end']])

    jumps = ()
    if records:
        if len(records) < 2:
            raise FitError('too few observations')
        obs = Observations(records, sites, epoch, obj.get('trail_errors'))
        times = obs.utc.isot
        if str(obj.get('fit_from_utc') or '') > min(times)[:10]:
            raise ValueError('a record precedes fit_from_utc')
        jumps = impulse_times(obj, obs, epoch)
        dynamics = Dynamics(ephemeris, library, epoch, np.r_[table, obs.t], jumps)
        last = float(obs.t.max())
        # Recenter a passive orbit near new data. Keep an optical H prior
        # at its stated epoch. Moving its diagonal errors to a new date
        # without propagating their correlations would change the prior.
        shift = policy is PASSIVE and abs(last) > SEED_DAYS*DAY
        at = DAY*np.floor(last/DAY) if shift else 0.
        growth = abs(last)/(SEED_DAYS*DAY) if shift else 1.
        start = np.r_[dynamics.propagate(seed, [at])[0], seed[6]]
        nights = len(np.unique(obs.night))
        long_arc = last - obs.t.min() >= PRESSURE_ARC*DAY and nights >= 4
        free = 7 if policy is PASSIVE and long_arc else 6
        fitted = partial(solve, dynamics, obs, at=at, policy=policy, growth=growth, free=free)
        initial = np.r_[start, np.zeros(3*len(jumps))]
        full = np.ones(len(times), dtype=bool)
        fit = fitted(full, start=initial)
        state, covariance = fit.state, fit.covariance
        size = obs.sigmas(dynamics, state, at)
        if np.median(size) > 10:
            raise FitError(f'the best orbit leaves a median offset of {np.median(size):.0f} sigma')
        if not 0 < state[6] < .1:
            raise FitError(f'unphysical area to mass ratio {state[6]:.4f}')

        # A control without our own data shows how well they were predicted.
        control = None
        if obs.survey.any() and (~obs.survey).sum() >= 6:
            try:
                # No TTU data in this control. A jump beyond the last
                # external observation has only its zero-centred prior.
                other = fitted(~obs.survey, start=initial).state
                control = spread(obs.miss(dynamics, other, at), obs.survey)
            except FitError:
                pass
        miss = obs.miss(dynamics, state, at)
        groups = visits(obs, obs.miss(dynamics, start, at), miss, policy)
        if jumps:
            # Evaluate any part of the table preceding the last jump using
            # the fitted segments. Reuse only the final state for recovery.
            body = dynamics.propagate(state, table, at)
            state, covariance, pivot = post_impulse(dynamics, fit)
            at = jumps[-1]
            daily_jd = daily_jd[daily_jd >= pivot.utc.jd]
            if not len(daily_jd):
                raise ValueError('the prediction interval ends before the last impulse')
            result['dynamics'].update(
                maneuver_model='effective impulses', impulse_sigma_m_s=1000*IMPULSE_SIGMA,
                impulses=[dict(assumed_utc=date, delta_v_m_s=(1000*dv).tolist())
                          for date, dv in zip(obj['impulses_utc'], fit.state[7:].reshape(-1,3))])
        trials = timing_trials(dynamics, obs, initial) if jumps else []
        daily = forecast(dynamics, state, at, covariance, last, daily_jd, policy, trials)
        ours = int(obs.survey.sum())
        result.update(
            mode='combined' if 0 < ours < len(times) else SURVEY if ours else 'public',
            latest=max(times) + 'Z', inputs={k:v for k,v in
                [(SURVEY, ours), ('public', len(times) - ours)] if v},
            survey_nights=sorted({str(t[:10]) for t in times[obs.survey]}),
            ttu_fit_as=spread(miss, obs.survey), public_fit_as=spread(miss, ~obs.survey),
            public_only_on_ttu_as=control,
            diagnostics=diagnose(obs, size, fit, groups, daily, policy, obj['end']))
        result['dynamics'].update(
            orbit_fit='NMW-TexasTech',
            epoch_tt=pivot.isot if jumps else (epoch + TimeDelta(at, format='sec')).isot[:19],
            solar_pressure_area_mass_m2_kg=float(state[6]),
            pressure_parameter='fitted' if free == 7 else 'fixed')
        if jumps:
            diag = result['diagnostics']
            diag['promotable'] = False
            diag['review'].append('assumed impulse epochs require independent validation')
            if any('error' in trial for trial in trials):
                diag['review'].append('incomplete timing sensitivity trials')
            diag['post_impulse_nights'] = len(np.unique(obs.night[obs.t >= at]))
            if diag['post_impulse_nights'] < 2:
                diag['review'].append('only one observing night after the last impulse')
            try:
                smooth = fitted(full, start=start)
                smooth_miss = obs.miss(dynamics, smooth.state, 0.)
                diag['continuous_fit_as'] = dict(TTU=spread(smooth_miss, obs.survey),
                                                 public=spread(smooth_miss, ~obs.survey))
            except FitError:
                diag['review'].append('continuous control fit failed')
    else:
        if obj['dynamics'].get('impulses') and obj['start'] < epoch.utc.jd:
            raise ValueError('Private recovery cannot precede the last impulse. '
                             'Rebuild the fitted arc for earlier dates.')
        at, last, state, covariance = 0., 0., seed, None
        if obj.get('latest'):
            last = (Time(obj['latest'], scale='utc').tt - epoch).sec
        dynamics = Dynamics(ephemeris, library, epoch, np.r_[table, last])
        # Reuse the covariance of an earlier fit if it describes this very state.
        known = obj.get('uncertainty') or {}
        if known.get('covariance') and known.get('epoch_tt') == seed_epoch:
            covariance = np.array(known['covariance'], dtype=float)
            if covariance.shape not in [(n, n) for n in range(6, len(policy.unit) + 1)]:
                raise ValueError('the covariance does not match the object')
        trials = known.get('timing_trials', [])
        daily = forecast(dynamics, state, at, covariance, last, daily_jd, policy, trials)
        result.update(
            mode='propagated', inputs={SURVEY: 0, 'public': 0}, survey_nights=[],
            ttu_fit_as=None, public_fit_as=None, public_only_on_ttu_as=None,
            diagnostics=dict(
                promotable=False, review=['propagated seed for private recovery, nothing fitted'],
                maneuver_suspected=None, coherent_offsets=[], seed_misses=[], visits=[],
                forecast_days=round(float(obj['end'] - epoch.jd), 3)))
        result.setdefault('latest', None)

    result['state'] = state.tolist()
    result['uncertainty'] = dict(
        calibrated=False, epoch_tt=result['dynamics']['epoch_tt'],
        parameters=PARAMETERS[:len(covariance)] if covariance is not None else None,
        covariance=covariance.tolist() if covariance is not None else None,
        seed_epoch_tt=seed_epoch, trial_pressure_change=TRIAL_PRESSURE,
        trial_velocity_km_s=TRIAL_VELOCITY if policy is ACTIVE else 0.,
        timing_trials=trials, daily=daily)
    if not jumps:
        body = dynamics.propagate(state, table, at)
    distance = norm(body[:, :3])
    if distance.min() < 6500 or distance.max() > 4e6:
        raise FitError('the orbit leaves the range between the Earth and 4 million km')
    return result, np.hstack([body[:, :3].round(5),
                              (body[:, 3:] + dynamics.earth_velocity(table)).round(8)])


def check_sites(sites):
    """Return plain Earth-fixed coordinates in km and reject the bare roving code."""
    result = {}
    for name, place in sites.items():
        place = [round(float(v), 6) for v in place]
        radius = norm(place)
        valid = radius == 0 if name == '500' else 6300 < radius < 6500
        if name == '247' or len(place) != 3 or not valid:
            raise ValueError(f'invalid site {name}')
        result[name] = place
    return result


def build(objects, sites, start, end, kernel, library, step=180):
    """Fit every object and return the release table as a dict ready for JSON.

    start, end   UTC Julian dates of the table, sampled every step seconds
    sites        station: Earth-fixed [x, y, z] in km, including '500' as zeros
    kernel       path of the JPL DE440s kernel
    library      path of the compiled gravity.so
    objects      dicts with
      name, cospar, norad   identity, the number is only a label
      active                True for a spacecraft that can maneuver
      state                 geocentric J2000 km, km/s and effective m^2/kg
      dynamics              epoch_tt of that state as YYYY-MM-DDTHH:MM:SS
      records               [station, 80 column MPC line] pairs, all are fitted
      fit_from_utc          first date admitted to the fit
      start, end            UTC Julian dates of the validity inside the table
      propagate_only        optional, True integrates the seed without a fit

    Other fields pass through. The output replaces state and dynamics and adds the
    fit summary, uncertainty and diagnostics. Once a passive seed is over 30 days from
    the last observation the state moves to that day, so read it together with
    dynamics.epoch_tt. Review diagnostics before manual publication.

    Each row of samples holds nine elements of the rotation from the Earth-fixed
    frame to J2000 and, per object, geocentric km and barycentric km/s. There are
    pad rows before start and after end. The caller adds the release name.
    FitError means that an orbit was rejected and there is no release.
    """
    start, end = float(start), float(end)
    if not (np.isfinite([start, end]).all() and 0 < end-start <= 128 and 1 <= step <= 180):
        raise ValueError('invalid span or step of the table')
    if len({obj['cospar'] for obj in objects}) != len(objects):
        raise ValueError('duplicate COSPAR ID')
    sites = check_sites(sites)
    count = int(np.ceil((end - start)*DAY/step - 1e-6))
    # Keep the old allocation limit (32 days at 1 s) for fine sampling.
    if count > 32*DAY:
        raise ValueError('too many samples for one table')
    utc = Time(start + np.arange(-PAD, count + PAD + 1)*step/DAY, format='jd', scale='utc')
    rows = [earth_matrix(utc).transpose(0, 2, 1).reshape(-1, 9).round(11)]
    results = []
    with closing(SPK.open(str(kernel))) as ephemeris:
        for obj in objects:
            try:
                if not start <= obj['start'] <= obj['end'] <= end:
                    raise ValueError('the validity must lie inside the table')
                result, columns = track(obj, sites, utc, ephemeris, library, step)
            except FitError as error:
                raise FitError(f"{obj['name']}: {error}") from error
            except ValueError as error:
                raise ValueError(f"{obj['name']}: {error}") from error
            results.append(result)
            rows.append(columns)
    return dict(version=1, start=start, step=step, pad=PAD, objects=results, sites=sites,
                samples=np.hstack(rows).tolist())
