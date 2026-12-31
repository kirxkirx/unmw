"""Paired TTU astrometry, called only after the frame-quality test.

All internal image positions are zero based. The VaST recorder supplies the
local star fit, noise estimate, detector rectangles, moving PSF and MPC format.
No single exposure leaves this module as a detection.
"""
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.time import Time
from astropy.wcs import WCS
from astropy.wcs.utils import proj_plane_pixel_scales
from scipy.ndimage import gaussian_filter, maximum_filter
from scipy.optimize import least_squares
from scipy.spatial import cKDTree

import record_spektr_r as tracker
from . import ledger


MIN_DETECTOR_SHIFT_PX = 2.0
FAINT_RADIUS_ARCSEC = 6.
WIDE_SEARCH_SNR = 5.
MAX_REFERENCE_SCORE = 2.5
MARGIN_PX = {'Q1': 100, 'Q2': 600}


def _point(row):
    return np.array([row['ra_deg'], row['dec_deg']])


def _offset(sky, predicted):
    """East and north in arcsec relative to the prediction, including RA wrap."""
    ra, dec = predicted
    return np.stack((((sky[..., 0]-ra+180) % 360-180)*np.cos(np.radians(dec)),
                     sky[..., 1]-dec), axis=-1)*3600


def _consistent(pair, predictions):
    a, b = pair
    if not ledger.usable_signal(a['snr'], b['snr']):
        return False
    # A hot pixel can have exactly the expected apparent motion when the
    # telescope dithers. Compare fitted positions on the original chip.
    if not np.linalg.norm(np.subtract(a['detector_xy'], b['detector_xy'])) >= MIN_DETECTOR_SHIFT_PX:
        return False
    faint = min(a['snr'], b['snr']) < WIDE_SEARCH_SNR
    # Compare the displacement, not its significance. The same absolute
    # offset in both frames cancels even in the wider recovery search.
    residual = np.zeros(2)
    cov = np.eye(2) * (2*1.5**2)
    for sign, measured, pred in zip((-1, 1), pair, predictions):
        diff = _offset(_point(measured), _point(pred))
        radius = pred['search_arcsec']
        if faint:
            if pred.get('recovery'):
                return False
            radius = min(radius, FAINT_RADIUS_ARCSEC)
        if not np.linalg.norm(diff) <= radius:
            return False
        residual += sign*diff
        rate = np.array([pred['east_as_min'], pred['north_as_min']])/60
        cov += np.outer(rate, rate)  # one second per exposure along the track
        if 'trail' in measured:
            cov += measured['trail']['extra_cov_as2']
    if not residual @ np.linalg.solve(cov, residual) <= 9:
        return False
    for measured in pair:
        if 'trail' not in measured:
            continue
        trail = measured['trail']
        # Use the independently measured displacement to adjust the expected
        # sweep in each frame. The ephemeris supplies changes in rate and
        # direction between exposures, which can have unequal durations.
        gap = (predictions[1]['jd']-predictions[0]['jd'])*86400
        fraction = trail['duration_s']/gap
        expected = trail['predicted_as'] + fraction*residual
        start, stop = np.asarray(trail['endpoints_deg'])
        observed = _offset(stop, start)
        error = observed - expected
        sweep_cov = trail['sweep_cov_as2'] + fraction**2*cov
        if observed @ expected <= 0 or not error @ np.linalg.solve(sweep_cov, error) <= 9:
            return False
    return True


@lru_cache(maxsize=1)
def _bright(vast):
    result = []
    for name, radius in [('brightbright_star_catalog_radeconly', 240),
                         ('bright_star_catalog_radeconly', 130),
                         ('list_of_bright_stars_from_tycho2', 20)]:
        path = vast/'lib/catalogs'/(name+'.txt')
        if radius == 20:
            sky = np.loadtxt(path, usecols=(0, 1), ndmin=2)
        else:
            a, b = np.loadtxt(path, usecols=(0, 1), dtype=str, ndmin=2).T
            stars = SkyCoord(a, b, unit=('hourangle', 'deg'))
            sky = np.column_stack([stars.ra.deg, stars.dec.deg])
        if not len(sky) or not np.isfinite(sky).all():
            raise ValueError('Missing bright-star mask: '+name)
        result.append((sky, radius))
    return result


def _clear(sky, stars, scale, mag, bright):
    # As in the transient search, reject either a single counterpart or
    # multiple moderately close sources that could blend at the TTU scale.
    distance = np.linalg.norm(_offset(stars, sky), axis=1)
    if np.any((stars[:, 2] <= 19.) & (distance <= scale)):
        return False
    # Keep the magnitude-dependent blend check. Applying G <= 19 out
    # to 2.5 pixels would remove five of the 24 historical TTU pairs.
    selected = (stars[:, 2] >= 0) & (stars[:, 2] <= round(mag+.98, 2))
    if np.any(distance[selected] < scale) or np.count_nonzero(distance[selected] < 2.5*scale) >= 2:
        return False
    return not any(np.any(np.linalg.norm(_offset(cat, sky), axis=1) < radius)
                   for cat, radius in bright)


def _clear_measurement(row, stars, scale, mag, bright):
    if 'trail' not in row:
        return _clear(_point(row), stars, scale, mag, bright)
    a, b = np.asarray(row['trail']['endpoints_deg'])
    if not all(_clear(p, stars, scale, mag, []) for p in (a, _point(row), b)):
        return False
    # Extend the bright-star exclusion disks across the entire segment.
    vector = _offset(b, a)
    for sky, radius in bright:
        offsets = _offset(sky, a)
        t = np.clip((offsets @ vector)/(vector @ vector), 0, 1)
        if np.any(np.linalg.norm(offsets-t[:, None]*vector, axis=1) < radius):
            return False
    return True


def _cutout(frame, center, gaia, calibration, search_arcsec=0):
    with fits.open(frame['path'], do_not_scale_image_data=True) as hdus:
        hdu = next(h for h in hdus if h.header.get('NAXIS') == 2)
        h = hdu.header
        cam = tracker.CAMERAS.get(h['TELESCOP'])
        if (not cam or any(h.get(k, 1) != 1 for k in ('XBINNING', 'YBINNING'))
                or any(h.get(k, 0) for k in ('XORGSUBF', 'YORGSUBF'))
                or not abs(float(h['SITELAT'])-33.74824) <= .005
                or not abs(float(h['SITELONG'])+101.95839) <= .005):
            raise ValueError('Expected full-frame TTU Q1 or Q2 at 1x1 binning')
        seconds = float(h['EXPTIME'])
        w = WCS(h).celestial
        scale = np.mean(proj_plane_pixel_scales(w))*3600
        if not (0 < seconds < 3600 and 4 < scale < 8):
            raise ValueError('Invalid TTU exposure or scale')
        mid = tracker.nominal_midpoint(h)
        info = dict(path=frame['path'], camera=cam[-2:], utc=mid.isoformat(timespec='milliseconds')+'Z')
        if tracker.eligible(h):
            info['start_utc'] = h['DATE-OBS']
        size = np.array(hdu.shape[::-1])
        pixel = w.all_world2pix([center], 0)[0]
        if not np.all(np.isfinite(pixel)) or np.any(pixel < 0) or np.any(pixel >= size):
            return None
        # Cover both ends at every allowed center, including private recovery.
        half = max(180, int(np.ceil(search_arcsec/scale)) + tracker.MAX_TRAIL_PX//2 + 20)
        lo = np.maximum(0, pixel.astype(int)-half)
        hi = np.minimum(size, pixel.astype(int)+half+1)
        bad = tracker.bad_pixels(calibration/(cam+'b1x1')/(cam+'_bad_region.lst'), lo, hi)
        if bad.all():
            return None
        data = hdu.section[lo[1]:hi[1], lo[0]:hi[0]].astype(float)
        data = data*h.get('BSCALE', 1) + h.get('BZERO', 0)
    stars = tracker.gaia_stars(gaia, *center)
    if len(stars) < 5 or not np.isfinite(stars).all():
        raise ValueError('Missing or insufficient local Gaia data')
    # The recorder sorts by angular separation and requests at most
    # 30000 neighbours. A truncated cone cannot establish catalog absence.
    coverage = max(700, search_arcsec + (tracker.MAX_TRAIL_PX/2+24)*scale)
    if len(stars) == 30000 and np.linalg.norm(_offset(stars[-1], center)) < coverage:
        raise ValueError('Truncated local Gaia search')
    xy = w.all_world2pix(stars[:, :2], 0)-lo
    return info, w, scale, seconds, mid, size, lo, bad, data, stars, xy


def _peaks(data, bad, xy, stars, center, radius):
    # Include peaks that the survey source extraction might have missed.
    # The loose seed threshold is followed by independent calibrated S/N
    # and centroid cuts from the recorder in EACH exposure.
    smooth = gaussian_filter(data, 1.0)
    sky = smooth[~bad & np.isfinite(smooth)]
    if not len(sky):
        return []
    keep = (~bad & (smooth == maximum_filter(smooth, 3))
            & (smooth > np.median(sky)+3*tracker.scatter(sky)))
    keep[[0, -1], :] = False
    keep[:, [0, -1]] = False
    candidates = np.argwhere(keep)[:, ::-1]
    candidates = candidates[np.linalg.norm(candidates-center, axis=1) <= radius+3]
    # The recorder requires a larger clearance after registration.
    tree = cKDTree(xy[stars[:, 2] < 16.6])
    candidates = candidates[tree.query(candidates)[0] > 1]
    if len(candidates) > 100:
        raise ValueError('Too many peaks for an unambiguous recovery')
    if not len(candidates):
        return []
    # A subpixel seed keeps the recorder's fixed-position flux near the PSF
    # centre. Its independent nonlinear fit still supplies the astrometry.
    x, y = candidates.T
    def vertex(a, b, c):
        curve = a - 2*b + c
        return np.divide(.5*(a-c), curve, out=np.zeros_like(a), where=curve < 0)
    dx = vertex(smooth[y, x-1], smooth[y, x], smooth[y, x+1])
    dy = vertex(smooth[y-1, x], smooth[y, x], smooth[y+1, x])
    return candidates + np.column_stack((dx, dy))


def _projection(pred, w, seconds, scale):
    motion = np.array([pred['east_as_min'], pred['north_as_min']])*seconds/60
    if not np.isfinite(motion).all() or np.linalg.norm(motion) > tracker.MAX_TRAIL_PX*scale:
        return None
    phase = np.array([-.5, 0., .5])*u.arcsec
    arc = SkyCoord(*_point(pred), unit='deg').spherical_offsets_by(phase*motion[0], phase*motion[1])
    a, center, b = w.all_world2pix(np.column_stack((arc.ra.deg, arc.dec.deg)), 0)
    if not np.linalg.norm(b-a) <= tracker.MAX_TRAIL_PX:
        return None
    return center, b-a


def _trail_info(row, lo, shift, w, seconds, correct, pred, predict, margin, size):
    """Keep the measured ends and the part of their error above the TTU floor."""
    ends = np.asarray(row['endpoints_xy']) + lo + 1
    if np.any(ends <= margin) or np.any(ends >= size-margin):
        return None
    sky = w.all_pix2world(ends-shift, 1)
    delta = _offset(sky[1], sky[0])
    length = np.linalg.norm(ends[1]-ends[0])
    angular = np.linalg.norm(delta)
    if not (3 < length <= tracker.MAX_TRAIL_PX and 0 < angular < np.inf):
        return None
    if correct:
        # The opening and closing detector rows read out at different times.
        seconds += tracker.correction_seconds(ends[1,1]) - tracker.correction_seconds(ends[0,1])
    if not seconds > 0:
        return None
    if predict is None:
        expected = np.array([pred['east_as_min'],pred['north_as_min']])*seconds/60
    else:
        start, stop = (predict(pred['jd']+sign*seconds/172800) for sign in (-1,1))
        if start is None or stop is None:
            return None
        expected = _offset(_point(stop), _point(start))
        # A straight segment cannot describe a noticeably curved track.
        pixels = w.all_world2pix([_point(start),_point(stop),_point(pred)], 0)
        if not np.linalg.norm(pixels[:2].mean(0)-pixels[2]) <= .25:
            return None
    # Carry the joint endpoint fit through the local WCS, preserving
    # correlated errors. Apply the TTU floor separately on each principal axis.
    steps = ends.mean(0) - shift + np.array([[0,0], [1,0], [0,1]])
    samples = w.all_pix2world(steps, 1)
    jac = _offset(samples[1:], samples[0]).T
    def covariance(key, floor2):
        matrix = jac @ np.asarray(row[key]) @ jac.T
        variances, axes = np.linalg.eigh(matrix)
        return (axes * np.maximum(floor2, variances)) @ axes.T
    extra = covariance('midpoint_cov_px2', 1.5**2)-np.eye(2)*1.5**2
    extra[np.abs(extra) < 1.e-12] = 0.
    sweep_cov = covariance('sweep_cov_px2', 2*1.5**2)
    return dict(endpoints_xy=ends.tolist(), endpoints_deg=sky.tolist(), duration_s=seconds,
                endpoint_errors_px=row['endpoint_errors_px'], endpoint_snr=row['endpoint_snr'],
                gradient=row['gradient'], brightness_model=row['brightness_model'],
                predicted_as=expected.tolist(),
                extra_cov_as2=extra.tolist(), sweep_cov_as2=sweep_cov.tolist())


def _measure(frame, pred, gaia, calibration, target, predict):
    sky = _point(pred)
    radius = pred['search_arcsec']
    if not 0 < radius <= 600:
        raise ValueError('Search radius outside the bounded TTU window')
    cut = _cutout(frame, sky, gaia, calibration, radius)
    if cut is None:
        return []
    info, w, scale, seconds, mid, size, lo, bad, data, stars, xy = cut
    if abs(Time(mid, scale='utc').jd-pred.get('nominal_jd', pred['jd']))*86400 > .01:
        raise ValueError('Predicted time does not match discovery midpoint')
    start = info.pop('start_utc', None)
    if start and predict is None:
        raise ValueError('Need the orbit table for a row-dependent prediction')
    projection = _projection(pred, w, seconds, scale)
    if projection is None:
        return []
    center, trail = projection
    margin = MARGIN_PX[info['camera']]
    results = []
    resolved = np.linalg.norm(trail) > 3
    if resolved:
        # The trail fitter searches the whole window and tests uniqueness.
        # It works even if there is no individually detectable point peak.
        seeds = [center-lo]
    else:
        seeds = _peaks(data, bad, xy, stars, center-lo, radius/scale)
        if not len(seeds):
            return []
        seeds = seeds - _registration(data, xy, stars, bad)
    for seed in seeds:
        # Setting the initial pixel coordinates to zero lets us recover the
        # fitted local WCS shift from the recorder for the preview.
        row = dict(pred_x=0., pred_y=0., pred_ra_deg=sky[0], pred_dec_deg=sky[1])
        status = tracker.measure(row, data, seed, trail, stars, xy,
                                 lambda p: w.all_pix2world([p+lo], 0)[0], bad,
                                 minimum_snr=ledger.MIN_SNR, search_px=radius/scale)
        if status != 'candidate' or resolved != ('endpoints_xy' in row):
            continue
        shift = [row['pred_x'], row['pred_y']]
        position = np.array(row['detector_xy'])+lo+1
        if np.any(position <= margin) or np.any(position >= size-margin):
            continue
        # The local detector centroid includes the stellar registration. Do
        # not use the WCS sky position or add to the already shifted forecast.
        final, epoch = pred, mid
        output = dict(info, shift=shift, detector_xy=position.tolist())
        if start:
            y = float(position[1])
            offset = tracker.correction_seconds(y)
            epoch = mid + timedelta(seconds=offset)
            final = predict(Time(epoch, scale='utc').jd)
            if final is None or _projection(final, w, seconds, scale) is None:
                continue
            output['timing'] = dict(start_utc=start, exposure_s=seconds, nominal_utc=info['utc'],
                                    detector_y=y, offset_s=offset)
            output['utc'] = epoch.isoformat(timespec='microseconds')+'Z'
        if resolved:
            details = _trail_info(row, lo, shift, w, seconds, start, final, predict, margin, size)
            if details is None:
                continue
            output['trail'] = details
        limit = final['search_arcsec']
        if row['snr'] < WIDE_SEARCH_SNR:
            if final.get('recovery'):
                continue
            limit = min(limit, FAINT_RADIUS_ARCSEC)
        if np.linalg.norm(_offset(_point(row), _point(final))) > limit:
            continue
        row['mid_utc'] = epoch.isoformat(timespec='microseconds')
        lines = tracker.mpc_pair(row).splitlines()
        mpc = '\r\n'.join(target['cospar']+line[9:] for line in lines)
        output.update(snr=row['snr'], mag=row['mag_G_like'],
                      ra_deg=row['ra_deg'], dec_deg=row['dec_deg'], mpc=mpc)
        results.append((output, stars, scale, final))
    return results


def _registration(data, xy, stars, bad):
    """Fit the reference translation on isolated stars, never the target."""
    bright = stars[:, 2] < 16.5
    isolated = cKDTree(xy[bright]).query(xy, k=2)[0][:, 1] > 5
    inside = ((xy > 8) & (xy < np.array(data.shape[::-1])-9)).all(axis=1)
    good = np.flatnonzero(inside & isolated & (stars[:, 2] > 10) & (stars[:, 2] < 13.8))
    offsets = []
    grid = np.mgrid[-6:7, -6:7][::-1].reshape(2, -1).T
    for j in good[:40]:
        ij = np.rint(xy[j]).astype(int)+grid
        if bad[ij[:, 1], ij[:, 0]].any():
            continue
        r = ij-xy[j]
        z = data[ij[:, 1], ij[:, 0]]
        z -= np.nanmedian(z[(r*r).sum(axis=1) > 16])
        if not np.isfinite(z).all() or not 0 < z.max() <= 50000:
            continue
        fit = least_squares(lambda p: p[2]*np.exp(-.5*((r-p[:2])**2).sum(1)/p[3]**2)-z,
                            [0, 0, z.max(), 1], max_nfev=30)
        dx, dy, _, sigma = fit.x
        if fit.success and np.hypot(dx, dy) < 2 and .45 < sigma < 2:
            offsets.append([dx, dy])
    if len(offsets) < 5:
        raise ValueError('Too few local reference stars')
    shift = np.median(offsets, axis=0)
    if np.median(np.linalg.norm(offsets-shift, axis=1)) > .35:
        raise ValueError('Inconsistent local reference WCS')
    return shift


def _reference(frame, sky, gaia, calibration):
    # Use every detected source, including flagged ones. Columns 4 and 5
    # are one-based detector pixels in the VaST 10-column .wcscat format.
    rows = np.loadtxt(frame['catalog'], ndmin=2)
    if not len(rows) or rows.shape[1] != 10 or not np.isfinite(rows[:, 3:5]).all():
        raise ValueError('Invalid or empty reference .wcscat')
    catalog = cKDTree(rows[:, 3:5]-1)
    if len(sky) == 2:
        # Retain the common registration for the ordinary short pairs.
        center = sky[0].copy()
        center += [((sky[1, 0]-sky[0, 0]+180) % 360-180)/2, (sky[1, 1]-sky[0, 1])/2]
        cut = _cutout(frame, center, gaia, calibration)
        if cut is None:
            return None
        info, w, _, _, _, _, lo, bad, data, stars, xy = cut
        shift = _registration(data, xy, stars, bad)
        pixels = w.all_world2pix(sky, 0)+shift
        for x, y in np.rint(pixels-lo).astype(int):
            if (x < 7 or y < 7 or x >= bad.shape[1]-7 or y >= bad.shape[0]-7
                    or bad[y-6:y+7, x-6:x+7].any()):
                return None
        if np.any(catalog.query(pixels)[0] <= 1.5):
            return None
    # At each measured sky location sample the signed flux of a stationary
    # source. Use the same local calibration and blank-sky noise as on the
    # discovery images, without fitting a new centroid or searching a peak.
    scores, shifts = [], []
    for point in sky:
        stamp = _cutout(frame, point, gaia, calibration)
        if stamp is None:
            return None
        info, w, _, _, _, size, lo, bad, data, stars, xy = stamp
        row = dict(pred_x=0., pred_y=0.)
        pixel = w.all_world2pix([point], 0)[0]
        status = tracker.measure(row, data, pixel-lo,
                                 np.zeros(2), stars, xy, None, bad, reference=True)
        if status != 'reference':
            return None
        if len(sky) > 2:
            # Long trails can move beyond a common cutout. Use the local
            # registration from this fixed-position fit for the catalog veto.
            offset = [row['pred_x'], row['pred_y']]
            shifts.append(offset)
            margin = MARGIN_PX[info['camera']]
            position = pixel+offset+1
            if (catalog.query(position-1)[0] <= 1.5 or np.any(position <= margin)
                    or np.any(position >= size-margin)):
                return None
        scores.append(row['snr'])
    if shifts:
        shift = np.mean(shifts[:2], axis=0)  # preview only, both reported positions
    return dict(info, shift=shift.tolist(), fixed_snr=scores)


def _clear_references(checks, positions=2):
    # Rows are old images, columns are independent sky positions A and B.
    # Never let noise at B cancel a stationary source at A or vice versa.
    if any(r is None for r in checks):
        return False
    z = np.array([r['fixed_snr'] for r in checks])
    return (z.shape == (2, positions) and np.isfinite(z).all()
            and np.all(z.sum(axis=0) < MAX_REFERENCE_SCORE * np.sqrt(2)))


def detect(frames, target, predictions, gaia, calibration, vast, *, predict=None):
    science, refs = frames['science'], frames['references']
    if len(science) != 2 or len(refs) != 2 or len(predictions) != 2:
        raise ValueError('Expected two discovery images and both references')
    if len({Path(f['path']).resolve(strict=True) for f in science+refs}) != 4:
        raise ValueError('Repeated exposure')
    if predictions[1]['jd'] <= predictions[0]['jd']:
        raise ValueError('Non-increasing discovery epochs')
    candidates = []
    for frame, pred in zip(science, predictions):
        rows = _measure(frame, pred, gaia, calibration, target, predict)
        if not rows:
            return None
        candidates.append(rows)
    accepted = None
    for a, stars_a, scale_a, pred_a in candidates[0]:
        for b, stars_b, scale_b, pred_b in candidates[1]:
            if (a['camera'] != b['camera'] or pred_a['jd'] >= pred_b['jd']
                    or not _consistent((a, b), (pred_a, pred_b))):
                continue
            sky = [_point(a), _point(b)]
            mag = (a['mag']+b['mag'])/2
            bright = _bright(Path(vast))
            if not (_clear_measurement(a, stars_a, scale_a, mag, bright)
                    and _clear_measurement(b, stars_b, scale_b, mag, bright)):
                continue
            for row in (a,b):
                if 'trail' in row:
                    sky.extend(row['trail']['endpoints_deg'])
            sky = np.asarray(sky)
            checks = [_reference(f, sky, gaia, calibration) for f in refs]
            if not _clear_references(checks, len(sky)):
                continue
            if accepted is not None:
                return None  # multiple consistent pairs cannot identify a unique target
            accepted = dict(field=frames['field'], camera=a['camera'],
                            science=[a, b], references=checks)
    return accepted
