"""Measure exposure delays from predicted GNSS trails on solved FITS images.

Positions are zero-based (x, y) except the reported one-based FITS coordinates.
Only selected trails are timing measurements. The other fits are diagnostics.
"""
import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from scipy.optimize import least_squares
from scipy.spatial import cKDTree
from scipy.special import ndtr


def _reference_stars(image, xy, g):
    """Fit isolated Gaia stars to estimate local WCS translation and seeing."""
    inside = ((xy > 10) & (xy < np.array(image.shape[::-1])-12)).all(axis=1)
    isolated = cKDTree(xy[g < 16]).query(xy, k=2)[0][:, 1] > 6
    grid = np.mgrid[-6:7, -6:7][::-1].reshape(2, -1).T
    for point in xy[inside & isolated & (g > 9.5) & (g < 14)][:55]:
        ij = np.rint(point).astype(int) + grid
        values = image[ij[:, 1], ij[:, 0]]
        # Avoid near saturation on the 16-bit QHY frames (physical ADU).
        if not np.isfinite(values).all() or values.max() > 63768:
            continue
        values -= np.median(values)
        dr = ij-point

        def residual(p):
            return p[2]*np.exp(-.5*np.sum((dr-p[:2])**2, axis=1)/p[3]**2) - values

        fit = least_squares(residual, [0., 0., values.max(), 1.], max_nfev=25)
        dx, dy, amp, sigma = fit.x
        if fit.success and .48 < sigma < 2 and amp > 0 and np.hypot(dx, dy) < 4:
            yield dx, dy, sigma


def _edge_radius(speed):
    # Leave room for the entire trial delay range even on finer plate scales.
    return max(15., 1.8*speed + 2)


def measure_trail(path, gaia_dir, xy, sky, duration, expected_delay=0., *, cutout=None):
    """Register a cutout and fit a trail at nominal start, middle and end.

    xy and sky are 3 x 2 arrays of pixels and degrees, respectively. gaia_dir
    can also be a callable (ra, dec) returning [RA, Dec, G] catalog rows.
    Timing is always reported relative to the unshifted prediction in seconds.
    An optional cutout renderer receives the pixels and fitted shutter edges
    in the same zero-based coordinates, plus the local background and noise.
    """
    xy = np.asarray(xy, dtype=float)
    if (not np.isfinite(xy).all() or not np.isfinite([duration, expected_delay]).all()
            or duration <= 0):
        raise ValueError('expected finite coordinates, delay and positive duration')
    velocity = (xy[2]-xy[0])/duration
    speed = float(np.linalg.norm(velocity))
    row = dict(y_px=float(xy[1, 1]+1), speed_px_s=speed, selected=False)
    shifted = xy + expected_delay*velocity
    center = np.rint(shifted[1]).astype(int)
    pad = int(np.ceil(_edge_radius(speed))) + 10
    with fits.open(path, memmap=False) as hdus:
        hdu = next(h for h in hdus if h.header.get('NAXIS') == 2)
        size = np.array(hdu.shape[::-1])
        if np.any((shifted < 0) | (shifted >= size)):
            return dict(row, reason='edge')
        lo = np.maximum(0, np.minimum(center-165, np.floor(shifted.min(axis=0)).astype(int)-pad))
        hi = np.minimum(size, np.maximum(center+165, np.ceil(shifted.max(axis=0)).astype(int)+pad))
        image = hdu.section[lo[1]:hi[1], lo[0]:hi[0]].astype(float)
        wcs = WCS(hdu.header).celestial
    ra, dec = sky[1]
    if callable(gaia_dir):
        catalog = gaia_dir(ra, dec)
    else:
        from record_spektr_r import gaia_stars
        catalog = gaia_stars(gaia_dir, ra, dec)
    if len(catalog) < 5:
        return dict(row, reason='few_stars')
    stars = wcs.all_world2pix(catalog[:, :2], 0) - lo
    valid = np.isfinite(stars).all(axis=1) & np.isfinite(catalog[:, 2])
    stars, g = stars[valid], catalog[valid, 2]
    refs = np.array(list(_reference_stars(image, stars, g)))
    row['n_stars'] = len(refs)
    if len(refs) < 5:
        return dict(row, reason='few_stars')
    dx, dy, sigma = np.median(refs, axis=0)
    shift = np.array([dx, dy])
    error = np.median(np.linalg.norm(refs[:, :2]-shift, axis=1))
    row.update(shift_x_px=float(dx), shift_y_px=float(dy))
    row.update(fit_trail(image, xy-lo+shift, stars+shift, g, sigma, error,
                         duration, expected_delay))
    if row['selected']:
        # Detector rows at the two measured shutter edges. Keep registration,
        # motion during the delay and the fitted cross-track displacement.
        registration = shift + row['cross_px']*np.array([-velocity[1], velocity[0]])/speed
        delays = np.array([row['start_s'], row['end_s']])
        edges = xy[[0, 2]] + registration + delays[:, None]*velocity
        row['start_y'], row['end_y'] = edges[:, 1]+1
        row['x_px'], row['y_px'] = xy[1]+1 + registration + row['joint_s']*velocity
        if cutout is not None:
            row['cutout'] = cutout(image, edges-lo, row['background'], row['noise'])
    return row


def fit_trail(image, points, stars, magnitudes, sigma, error, duration, expected_delay=0.):
    """Fit a Gaia-registered strip with a Gaussian cross section and blurred ends.

    A positive delay moves both edges in the direction of motion. An optional
    constant delay translates the search window, without changing fit weights.
    """
    row = dict(selected=False, local_shift_error_px=float(error))
    if error > .4:
        return dict(row, reason='poor_wcs')
    a, c, b = np.asarray(points, dtype=float)
    length = np.linalg.norm(b-a)
    speed = length/duration
    radius = _edge_radius(speed)
    if length <= 2*radius:
        return dict(row, reason='short_trail')
    along = (b-a)/length
    across = along[::-1]*[-1., 1.]
    origin = a + expected_delay*speed*along
    ends = np.array([origin, origin+(b-a)])
    extent = radius*abs(along) + 4*abs(across)
    if np.any((ends < extent) | (ends >= np.array(image.shape[::-1])-extent)):
        return dict(row, reason='edge')
    y, x = np.ogrid[:image.shape[0], :image.shape[1]]
    u = (x-origin[0])*along[0] + (y-origin[1])*along[1]
    v = (x-origin[0])*across[0] + (y-origin[1])*across[1]
    iy, ix = np.nonzero((abs(v) < 10) & (u > -radius-3) & (u < length+radius+3))
    u, v = u[iy, ix], v[iy, ix]
    # A parabola through the three predicted positions accounts for curvature.
    along_nominal = u + expected_delay*speed
    v -= 4*along_nominal/length*(1-along_nominal/length)*((c-(a+b)/2) @ across)
    z = image[iy, ix].astype(float)
    use = np.isfinite(z)
    coords = np.column_stack((ix, iy))
    for limit, distance in [(16, 2.8), (14, 4), (11, 7), (9, 11)]:
        tree = cKDTree(stars[magnitudes < limit])
        use &= tree.query(coords)[0] > distance
    sky = z[use & (abs(v) > 4)]
    if len(sky) < 300:
        return dict(row, reason='crowded')
    bg = np.median(sky)
    noise = 1.4826*np.median(abs(sky-bg))
    if noise < 1:
        return dict(row, reason='bad_pixels')
    z = (z-bg)/noise
    interior = use & (u > radius) & (u < length-radius)

    def score(offset):
        # Limit outliers while retaining the cores of very bright trails.
        ok = interior & (abs(v-offset) < 3.8)
        w = np.exp(-.5*((v[ok]-offset)/sigma)**2)
        if w @ w < 16:
            return 0., 0.
        values = z[ok]
        core = values[w > .6]
        upper = max(4., 2*np.median(core)+3) if len(core) else 4.
        signal = np.clip(values, -4., upper) @ w
        return float(signal/np.sqrt(w @ w)), signal/(w @ w)

    snr, amplitude = score(0)
    row.update(core_snr=snr, minus_snr=score(-5)[0], plus_snr=score(5)[0],
               background=float(bg), noise=float(noise))
    if snr < 3:
        return dict(row, reason='weak')

    def profile(p):
        return p[0]*np.exp(-.5*((v-p[1])/p[2])**2)

    center = interior & (abs(v) < 4)
    fit = least_squares(lambda p: (profile(p)-z)[center], [amplitude, 0, sigma],
                        bounds=([0, -1.7, .45], [np.inf, 1.7, 2.5]), loss='soft_l1', f_scale=2.)
    if not fit.success:
        return dict(row, reason='poor_profile')
    _, cross, width = fit.x
    model = profile(fit.x)
    # Both edges share the measured profile. Each has a separate timing loss.
    # Use integer centiseconds to avoid roundoff at the quality cutoffs.
    ticks = np.arange(-140, 181)
    trial_px = ticks[:, None]/100*speed
    costs = []
    for distance, sign in [(-u, -1), (u-length, 1)]:
        ok = use & (abs(v) < 4) & (abs(distance) < radius)
        if not ok.any():
            return dict(row, reason='masked_endpoint')
        prediction = model[ok]*ndtr((sign*trial_px-distance[ok])/width)
        costs.append(8*(np.sqrt(1+((prediction-z[ok])/2)**2)-1).sum(axis=1))
    start, end = (ticks[cost.argmin()] for cost in costs)
    total = costs[0]+costs[1]
    joint = ticks[total.argmin()]
    margin = total[abs(ticks-joint) >= 32].min()-total.min()
    row.update(cross_px=float(cross), psf_width_px=float(width), loss_margin=float(margin),
               start_s=float(start/100+expected_delay), end_s=float(end/100+expected_delay),
               joint_s=float(joint/100+expected_delay))
    for failed, reason in [(snr < 20, 'weak'), (abs(cross) >= .5, 'off_track'),
                           (error >= .3, 'poor_wcs'), (not .55 < width < 2, 'poor_profile'),
                           (not -130 < joint < 170, 'search_limit'), (margin < 9, 'ambiguous'),
                           (abs(start-end) > 20, 'inconsistent_ends')]:
        if failed:
            return dict(row, reason=reason)
    return dict(row, selected=True, reason='')
