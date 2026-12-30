"""Paired, short-trail TTU astrometry, called only after the frame-quality test.

All internal image positions are zero based. The VaST recorder supplies the
local star fit, noise estimate, detector rectangles, moving PSF and MPC format.
No single exposure leaves this module as a detection.
"""
from datetime import datetime, timedelta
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
    return residual @ np.linalg.solve(cov, residual) <= 9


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


def _cutout(frame, center, gaia, calibration):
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
        mid = datetime.fromisoformat(h['DATE-OBS'].rstrip('Z')) + timedelta(seconds=seconds/2)
        info = dict(path=frame['path'], camera=cam[-2:], utc=mid.isoformat(timespec='milliseconds')+'Z')
        size = np.array(hdu.shape[::-1])
        pixel = w.all_world2pix([center], 0)[0]
        if not np.all(np.isfinite(pixel)) or np.any(pixel < 0) or np.any(pixel >= size):
            return None
        lo = np.maximum(0, pixel.astype(int)-180)
        hi = np.minimum(size, pixel.astype(int)+181)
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
    if len(stars) == 30000 and np.linalg.norm(_offset(stars[-1], center)) < 700:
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


def _measure(frame, pred, gaia, calibration, target):
    sky = _point(pred)
    radius = pred['search_arcsec']
    if not 0 < radius <= 600:
        raise ValueError('Search radius outside the bounded TTU window')
    cut = _cutout(frame, sky, gaia, calibration)
    if cut is None:
        return []
    info, w, scale, seconds, mid, size, lo, bad, data, stars, xy = cut
    if abs(Time(mid, scale='utc').jd-pred['jd'])*86400 > .01:
        raise ValueError('Predicted time does not match discovery midpoint')
    motion = np.array([pred['east_as_min'], pred['north_as_min']])*seconds/60
    if not np.isfinite(motion).all() or np.linalg.norm(motion) > 3*scale:
        return []
    phase = np.array([-.5, 0., .5])*u.arcsec
    arc = SkyCoord(*sky, unit='deg').spherical_offsets_by(phase*motion[0], phase*motion[1])
    a, center, b = w.all_world2pix(np.column_stack((arc.ra.deg, arc.dec.deg)), 0)
    trail = b-a
    if np.linalg.norm(trail) > 3:
        return []
    margin = {'Q1': 100, 'Q2': 600}[info['camera']]
    results = []
    seeds = _peaks(data, bad, xy, stars, center-lo, radius/scale)
    if not len(seeds):
        return []
    # The seed is in measured pixels and tracker.measure expects a WCS
    # prediction, to which it applies a shift derived from field stars.
    for seed in seeds - _registration(data, xy, stars, bad):
        # Setting the initial pixel coordinates to zero lets us recover the
        # fitted local WCS shift from the recorder for the preview.
        row = dict(pred_x=0., pred_y=0., pred_ra_deg=sky[0], pred_dec_deg=sky[1],
                   mid_utc=mid.isoformat(timespec='microseconds'))
        floor = WIDE_SEARCH_SNR if pred.get('recovery') else ledger.MIN_SNR
        status = tracker.measure(row, data, seed, trail, stars, xy,
                                 lambda p: w.all_pix2world([p+lo], 0)[0], bad,
                                 minimum_snr=floor)
        if status != 'candidate':
            continue
        measured = _point(row)
        limit = min(radius, FAINT_RADIUS_ARCSEC) if row['snr'] < WIDE_SEARCH_SNR else radius
        if np.linalg.norm(_offset(measured, sky)) > limit:
            continue
        shift = [row['pred_x'], row['pred_y']]
        position = np.array(row['detector_xy'])+lo+1
        if np.any(position <= margin) or np.any(position >= size-margin):
            continue
        lines = tracker.mpc_pair(row).splitlines()
        mpc = '\r\n'.join(target['cospar']+line[9:] for line in lines)
        output = dict(info, shift=shift, detector_xy=position.tolist(),
                      snr=row['snr'], mag=row['mag_G_like'],
                      ra_deg=row['ra_deg'], dec_deg=row['dec_deg'], mpc=mpc)
        results.append((output, stars, scale))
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
    # Use every detected source, including flagged ones. Columns 4 and 5
    # are one-based detector pixels in the VaST 10-column .wcscat format.
    rows = np.loadtxt(frame['catalog'], ndmin=2)
    if not len(rows) or rows.shape[1] != 10 or not np.isfinite(rows[:, 3:5]).all():
        raise ValueError('Invalid or empty reference .wcscat')
    if np.any(cKDTree(rows[:, 3:5]-1).query(pixels)[0] <= 1.5):
        return None
    # At each measured sky location sample the signed flux of a stationary
    # source. Use the same local calibration and blank-sky noise as on the
    # discovery images, without fitting a new centroid or searching a peak.
    scores = []
    for point in sky:
        stamp = _cutout(frame, point, gaia, calibration)
        if stamp is None:
            return None
        _, w, _, _, _, _, lo, bad, data, stars, xy = stamp
        row = dict(pred_x=0., pred_y=0.)
        status = tracker.measure(row, data, w.all_world2pix([point], 0)[0]-lo,
                                 np.zeros(2), stars, xy, None, bad, reference=True)
        if status != 'reference':
            return None
        scores.append(row['snr'])
    return dict(info, shift=shift.tolist(), fixed_snr=scores)


def _clear_references(checks):
    # Rows are old images, columns are independent sky positions A and B.
    # Never let noise at B cancel a stationary source at A or vice versa.
    if any(r is None for r in checks):
        return False
    z = np.array([r['fixed_snr'] for r in checks])
    return (z.shape == (2, 2) and np.isfinite(z).all()
            and np.all(z.sum(axis=0) < MAX_REFERENCE_SCORE * np.sqrt(2)))


def detect(frames, target, predictions, gaia, calibration, vast):
    science, refs = frames['science'], frames['references']
    if len(science) != 2 or len(refs) != 2 or len(predictions) != 2:
        raise ValueError('Expected two discovery images and both references')
    if len({Path(f['path']).resolve(strict=True) for f in science+refs}) != 4:
        raise ValueError('Repeated exposure')
    if predictions[1]['jd'] <= predictions[0]['jd']:
        raise ValueError('Non-increasing discovery epochs')
    candidates = []
    for frame, pred in zip(science, predictions):
        rows = _measure(frame, pred, gaia, calibration, target)
        if not rows:
            return None
        candidates.append(rows)
    accepted = None
    for a, stars_a, scale_a in candidates[0]:
        for b, stars_b, scale_b in candidates[1]:
            if a['camera'] != b['camera'] or not _consistent((a, b), predictions):
                continue
            sky = np.array([_point(a), _point(b)])
            mag = (a['mag']+b['mag'])/2
            bright = _bright(Path(vast))
            if not (_clear(sky[0], stars_a, scale_a, mag, bright)
                    and _clear(sky[1], stars_b, scale_b, mag, bright)):
                continue
            checks = [_reference(f, sky, gaia, calibration) for f in refs]
            if not _clear_references(checks):
                continue
            if accepted is not None:
                return None  # multiple consistent pairs cannot identify a unique target
            accepted = dict(field=frames['field'], camera=a['camera'],
                            science=[a, b], references=checks)
    return accepted
