#!/usr/bin/env python3
"""Write a nightly camera clock report from plate-solved images of GNSS trails.

The night is named for its local evening. No FITS or calibration is changed.
Set PYTHONPATH to the matching VaST checkout's util/experimental directory.
See gnss_clock.md for installation, UTC convention and cron.
"""
import argparse
from base64 import b64encode
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from io import BytesIO
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import warnings
from zoneinfo import ZoneInfo

if os.environ.get('GATEWAY_INTERFACE') or os.environ.get('REQUEST_METHOD'):
    sys.exit('ERROR: not a CGI')

import erfa
import numpy as np
from astropy import units as u
from astropy.io import fits
from astropy.time import Time
from astropy.utils import iers
from astropy.wcs import WCS, FITSFixedWarning, NoConvergence
from astropy.wcs.utils import proj_plane_pixel_scales
from scipy.stats import theilslopes

from gnss_orbits import Orbits, download, nightly_orbit
from gnss_trails import measure_trail
try:
    from record_spektr_r import CAMERAS, CATALOG, correction_seconds, eligible
except ImportError as exc:
    sys.exit(f'Cannot load the VaST timing model ({exc}). '
             'Update VaST and set PYTHONPATH=/path/to/vast/util/experimental.')

TTU = (-101.95839, 33.74828, 994.0)


def window(evening, tz):
    start = datetime.combine(evening, time(12), tz)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def candidates(paths, evening):
    """Prune TTU archive names by *local* date, then check actual DATE-OBS."""
    dates = {str(evening), str(evening+timedelta(days=1))}
    for p in paths:
        if p.is_file():
            yield p
        elif p.is_dir():
            for f in p.iterdir():
                if f.name.startswith('fake_image_hack_'):  # VaST temporary placeholder
                    continue
                # Before archiving, the night's images live in UNMW job
                # directories alongside older reference images.
                if f.name.startswith('img_') and f.name[4:14] in dates and f.is_dir():
                    for day in dates:
                        yield from f.glob(f'wcs_fd_*-Q[12]b1x1_{day}_*.fits')
                    continue
                if f.name.lower().endswith(('.fit', '.fits', '.fts', '.fits.fz', '.fits.gz')):
                    day = re.search(r'^wcs_fd_.*?-Q[12]b1x1_(\d{4}-\d\d-\d\d)_', f.name)
                    if not day or day[1] in dates:
                        yield f
        else:
            raise FileNotFoundError(p)


def read_frame(path, start, stop, site):
    with fits.open(path) as hdus:
        h = next(h.header for h in hdus if h.header.get('NAXIS') == 2)
    if h.get('TIMESYS', 'UTC').strip() not in ('UTC', 'UT'):
        raise ValueError('DATE-OBS must use UTC')
    utc = Time(h['DATE-OBS'].rstrip('Z'), scale='utc')
    if not start <= utc.to_datetime(timezone.utc) < stop:
        return None
    duration = float(h['EXPTIME'])
    if not np.isfinite(duration) or duration <= 0:
        raise ValueError('invalid EXPTIME')
    if site is None:
        site = (float(h['SITELONG']), float(h['SITELAT']), float(h['SITEELEV']))
        if h.get('TELESCOP') in CAMERAS and np.allclose(site[:2], TTU[:2], rtol=0, atol=.005):
            site = TTU
    lon, lat, height = site
    if not np.isfinite(site).all() or abs(lat) > 90 or not -180 <= lon <= 360:
        raise ValueError('invalid observing site')
    w = WCS(h).celestial
    if not w.has_celestial or w.wcs.lng != 0 or w.wcs.lngtyp != 'RA' or w.wcs.lattyp != 'DEC':
        raise ValueError('need an RA/Dec plate solution')
    camera = ' / '.join(dict.fromkeys(str(h[k]) for k in ('TELESCOP','INSTRUME','READOUTM','SWCREATE') if k in h))
    size = np.array(w.pixel_shape)
    if np.any(size < 2):
        raise ValueError('invalid image dimensions')
    return dict(path=path, utc=h['DATE-OBS'].rstrip('Z'), seconds=duration,
                site=erfa.gd2gc(1, np.radians(lon), np.radians(lat), height)/1000,
                group=(camera or 'Unknown camera', duration, eligible(h), *size),
                wcs=w, size=size)


def in_frame(frame, predictions):
    """Avoid inverting distant, often divergent SIP positions."""
    w, size = frame['wcs'], frame['size']
    center = w.all_pix2world([size/2], 0)[0]
    radius = 0.65*np.linalg.norm(size*proj_plane_pixel_scales(w))
    sep = np.degrees(erfa.seps(*np.radians(center), *np.radians(predictions[:, 1]).T))
    for i in np.flatnonzero(sep < radius):
        try:
            xy = w.all_world2pix(predictions[i], 0)
        except NoConvergence:
            continue
        if np.all((xy >= 0) & (xy < size)):
            yield i, xy


def trail_cutout(image, edges, background, noise):
    """Render the original detector pixels with the two fitted edges marked separately."""
    try:
        from PIL import Image, features
    except ImportError:
        return None
    if not features.check('webp'):
        return None

    # Include at least 20 pixels of context where the detector allows it.
    size = np.array(image.shape[::-1])
    side = int(np.ceil(np.ptp(edges, axis=0).max())) + 42
    # The center of a side-pixel crop is lo + (side-1)/2. Round lo to nearest.
    lo = np.clip(np.floor(edges.mean(axis=0)-side/2+1).astype(int), 0, np.maximum(0, size-side))
    hi = np.minimum(size, lo+side)
    pixels = image[lo[1]:hi[1], lo[0]:hi[0]]
    # An asinh stretch puts the local sky at 44/255 and white at about
    # 26 sigma above it, retaining faint streaks and bright field stars.
    levels = np.arcsinh((pixels-background)/(3*noise))
    gray = np.nan_to_num(np.clip((levels+.6)*74, 0, 255)).astype('uint8')
    preview = Image.fromarray(gray[::-1])  # FITS Y increases up
    preview.thumbnail((256, 256))
    data = BytesIO()
    try:
        preview.save(data, 'WEBP', quality=80)
    except (OSError, ValueError):
        return None  # A failed preview must not discard the measurement.
    src = b64encode(data.getvalue()).decode('ascii')
    # Pixel coordinates refer to centers. Place the overlays relative to the
    # original crop so that zooming or downsampling preserves their positions.
    marks = []
    for kind, (x, y) in zip(('start', 'end'), (edges-lo+.5)/(hi-lo)):
        marks.append(f'<i class="{kind}" style="left:{100*x:.2f}%;top:{100*(1-y):.2f}%"></i>')
    return ('<span class="cutout" tabindex="0"><img alt="GNSS trail" '
            f'width="{preview.width}" height="{preview.height}" src="data:image/webp;base64,{src}">'
            + ''.join(marks) + '</span>')


def compass(wcs, x, y):
    """Sky north and east at the fitted midpoint in one-based FITS pixels."""
    center = np.array([x-1, y-1])
    try:
        sky = wcs.pixel_to_world(*center)
        offsets = sky.directional_offset_by([0, 90]*u.deg, 10*u.arcsec)
        steps = wcs.all_world2pix(offsets.ra.deg, offsets.dec.deg, 0)
    except (NoConvergence, ValueError):
        return ''
    # SVG and FITS have opposite Y axes. Use each local vector separately
    # so mirrored fields, rotation and SIP distortion are all respected.
    vectors = (np.column_stack(steps)-center)*[1, -1]
    lengths = np.linalg.norm(vectors, axis=1)
    if not np.isfinite(lengths).all() or np.any(lengths == 0):
        return ''
    parts = ['<svg viewBox="-30 -30 60 60" role="img" aria-label="Sky directions">']
    for label, (dx, dy) in zip('NE', vectors/lengths[:, None]):
        parts.append(f'<path d="M0 0L{14*dx:.1f} {14*dy:.1f}" stroke="#096681" stroke-width="2"/>'
                     f'<text x="{22*dx:.1f}" y="{22*dy:.1f}" text-anchor="middle" '
                     f'dominant-baseline="central">{label}</text>')
    return ''.join(parts)+'</svg>'


def measure(frames, orbits, gaia, delay, problems):
    """Use nominal times. No position or selection cut depends on the clock model."""
    groups = defaultdict(list)
    for first in range(0, len(frames), 100):
        batch = frames[first:first+100]
        sky = orbits.tracks(batch)
        for frame, tracks in zip(batch, sky):
            rows = groups[frame['group']]
            for i, xy in in_frame(frame, tracks):
                try:
                    row = measure_trail(frame['path'], gaia, xy, tracks[i], frame['seconds'], delay,
                                        cutout=trail_cutout)
                except (ValueError, RuntimeError, OSError, NoConvergence, subprocess.SubprocessError) as e:
                    problems.append(f"{frame['path'].name} {orbits.sats[i]}: {e}")
                    continue
                if row.get('cutout'):
                    row['compass'] = compass(frame['wcs'], row['x_px'], row['y_px'])
                row.update(name=frame['path'].name, sat=orbits.sats[i], utc=frame['utc'])
                rows.append(row)
    return groups


def plot(points, height, calibrated):
    """Small standalone plot with UTC delays on the vertical axis."""
    y, delay = points.T
    model = [correction_seconds(t) for t in (1, height)] if calibrated else [np.median(delay)]*2
    lo, hi = min(min(delay), min(model))-.05, max(max(delay), max(model))+.05
    def vertical(t):
        return 167 - 148*(t-lo)/(hi-lo)
    circles = ''.join(f'<circle cx="{66+475*(r-1)/(height-1):.1f}" cy="{vertical(t):.1f}" r="3"/>'
                      for r,t in points)
    return f'''<svg viewBox="0 0 570 214" role="img" aria-label="Measured delays by row">
<path stroke="#8a949d" fill="none" d="M66 19V167H541"/>
<text x="3" y="23">{hi:.2f} s</text><text x="3" y="167">{lo:.2f} s</text>
<text x="64" y="185">1</text><text x="540" y="185" text-anchor="end">{height}</text>
<text x="305" y="205" text-anchor="middle">FITS row Y</text>
<path d="M66 {vertical(model[0]):.2f} L541 {vertical(model[1]):.2f}" stroke="#ae4b14" stroke-width="2"/>
<g fill="#116c86" opacity=".8">{circles}</g></svg>'''


def section(group, rows, count):
    camera, duration, calibrated, width, height = group
    good = [r for r in rows if r['selected']]
    reasons = Counter(r['reason'] for r in rows if not r['selected'])
    out = [f'<h2>{escape(camera)} &middot; {duration:g} s &middot; {width} x {height}</h2>',
           f'<p>{count} exposures &middot; {len(good)} of {len(rows)} crossings usable</p>']
    if reasons:
        reasons_text = ', '.join(f"{n} {k.replace('_', ' ')}" for k,n in reasons.items())
        out.append('<p>Rejected &middot; '+escape(reasons_text)+'</p>')
    if not good:
        return ''.join(out)+'<p class="notice">No usable trails. No clock estimate.</p>'
    data = np.array([(r['y_px'],r['joint_s']) for r in good])
    y, dt = data.T
    med = np.median(dt)
    residual = dt - ([correction_seconds(t) for t in y] if calibrated else med)
    delta = np.median(residual)
    mad = np.median(abs(residual-delta))
    sat_count = len({r['sat'] for r in good})
    if len(good) == 1:
        out.append(f'<p><b>Delay {med:+.3f} s</b> at row {y[0]:.0f}. '
                   'Only one trail. No scatter estimate.</p>')
    else:
        out.append(f'<p><b>Median delay {med:+.3f} s</b> across sampled rows &middot; '
                   f"Images {len({r['name'] for r in good})} &middot; "
                   f'Satellites {sat_count} &middot; row range {min(y):.0f} to {max(y):.0f}</p>')
    spread = f' MAD {mad:.3f} s.' if len(good) > 1 else ''
    if calibrated:
        opening = np.median([r['start_s']-correction_seconds(r['start_y']) for r in good])
        closing = np.median([r['end_s']-correction_seconds(r['end_y']) for r in good])
        label = 'Median residual' if len(good) > 1 else 'Residual'
        center = correction_seconds((height+1)/2)
        slope = (correction_seconds(height)-correction_seconds(1))*1e6/(height-1)
        out.append(f'<p>TTU model at center {center:+.3f} s, {slope:+.0f} us/row. '
                   f'{label} <b>{delta:+.3f} s</b>.{spread} '
                   f'{label} at opening {opening:+.3f} s and closing {closing:+.3f} s.</p>')
        if len(good) >= 2:
            # Use the adopted correction as-is. Removing the night's offset
            # would disguise the clock changes that this check should expose.
            rms = np.sqrt(np.mean(residual**2))
            out.append(f'<p>This night after correction &middot; '
                       f'<b>{1000*rms:.0f} ms RMS</b> &middot; '
                       f'median absolute residual {1000*np.median(abs(residual)):.0f} ms')
            if len(good) >= 20:
                out.append(f' &middot; 95th percentile {1000*np.percentile(abs(residual), 95):.0f} ms')
            out.append('.</p>')
    else:
        out.append(f'<p>Constant delay estimate {med:+.3f} s.{spread} No row model applied.</p>')
    if calibrated and len(good) >= 5 and abs(delta) > .1:
        out.append('<p class="notice">Check the clock. Median offset exceeds 0.1 s.</p>')
    if len(good) >= 5 and sat_count >= 2 and np.ptp(y) > .4*height:
        slope = theilslopes(dt, y)[0]
        intercept = np.median(dt-slope*(y-(height+1)/2))
        out.append(f'<p>Independent row fit gives {slope*1e6:+.1f} us/row '
                   f'and {intercept:+.3f} s at center.</p>')
    else:
        out.append('<p class="notice">Limited sample or row coverage. No independent row fit.</p>')
    out.append(plot(data,height,calibrated))
    previews = [r for r in good if r.get('cutout')]
    if previews:
        out.append('<details><summary>Inspect trail cutouts</summary>'
                   '<p>The cyan circle marks opening and the orange square marks closing. '
                   'FITS X increases to the right and Y upwards. Hover or focus to hide the markers.</p>'
                   '<div class="trails">')
        for r in previews:
            out.append(f'<figure title="{escape(r["name"])}">{r["cutout"]}'
                       f'<figcaption><span><b>{escape(r["sat"])}</b> &middot; {escape(r["utc"][11:19])} UTC'
                       f'<br>Y {r["y_px"]:.1f} &middot; {r["joint_s"]:+.2f} s</span>'
                       f'{r["compass"]}</figcaption></figure>')
        out.append('</div></details>')
    if any(r.get('cutout', '') is None for r in good):
        out.append('<p class="notice">Missing trail cutouts. Check Pillow with WebP support.</p>')
    residual_heading = '<th title="Joint delay minus TTU model">Residual (ms)</th>' if calibrated else ''
    out.append('<details><summary>Trail measurements</summary><div><table><thead><tr>'
               '<th>DATE-OBS UTC</th><th>Satellite</th><th>Y</th><th>Start (s)</th>'
               f'<th>End (s)</th><th>Joint (s)</th>{residual_heading}'
               '<th>Core S/N</th><th>Image</th></tr></thead><tbody>')
    for r, offset in zip(good, residual):
        residual_cell = f'<td>{offset*1000:+.0f}</td>' if calibrated else ''
        out.append(f"<tr><td>{escape(r['utc'])}</td><td>{escape(r['sat'])}</td><td>{r['y_px']:.1f}</td>"
                   f"<td>{r['start_s']:+.3f}</td><td>{r['end_s']:+.3f}</td><td>{r['joint_s']:+.3f}</td>"
                   f"{residual_cell}<td>{r['core_snr']:.1f}</td><td>{escape(r['name'])}</td></tr>")
    return ''.join(out)+'</tbody></table></div></details>'


def report(night, zone, frames, groups, problems, sources, delay):
    title = f'GNSS clock check &middot; {night}'
    parts = [f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:65rem;margin:2rem auto;padding:0 1rem;color:#19374c}}
h1,h2{{line-height:1.25}} h2{{font-size:1.2rem;border-top:1px solid #bfd3d9;padding-top:1rem}}
svg{{display:block;font-size:13px;max-width:38rem;width:100%}}
summary{{cursor:pointer;color:#096681}}div{{overflow:auto}}table{{border-collapse:collapse;white-space:nowrap}}
th,td{{padding:.4rem;text-align:right;border-bottom:1px solid #ddd}}.notice{{color:#943e16}}
.trails{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(14rem,100%),1fr));gap:1rem}}
figure{{margin:0}}figcaption{{display:flex;align-items:center;justify-content:space-between;font-size:.9rem}}
figcaption svg{{width:3.75rem;font-weight:600;fill:#19374c}}
.cutout{{display:block;position:relative}}.cutout img{{display:block;width:100%;height:auto}}
.cutout i{{position:absolute;transform:translate(-50%,-50%);width:1rem;height:1rem;border:2px solid #ffad46}}
.cutout .start{{border-color:#31f2ff;border-radius:50%}}
.cutout:hover i,.cutout:focus i{{visibility:hidden}}
</style><h1>{title}</h1><p>Night beginning {night} ({escape(zone)}). {len(frames)} solved exposures.</p>
<p>Positive delay means light arrived later than the recorded time implies.
Start and end delays are relative to DATE-OBS and DATE-OBS + EXPTIME respectively.
The line shows the TTU model where applicable, otherwise the median delay.
No camera settings or timestamps were changed.</p>
<p>Search window {delay-1.4:+.1f} to {delay+1.8:+.1f} s. Larger errors can cause missed trails.</p>''']
    if any(group[2] for group in groups):
        parts.append('<p><b>Expected TTU timing accuracy after correction is about 0.05 s RMS</b> '
                     'for a steady source in a 20 s exposure. Two nights held out of the calibration '
                     '(Dec 11 and 16, 2026 UTC) gave 46 ms RMS across 69 usable GNSS trails in 67 exposures. '
                     'The median absolute residual was 27 ms and the 95th percentile was 92 ms. '
                     'These figures include orbit, plate and trail fitting errors. '
                     'The camera results below use this night alone.</p>')
    if problems:
        parts.append(f'<p class="notice">Incomplete check. {len(problems)} problems.</p><ul>')
        parts.extend('<li>'+escape(x)+'</li>' for x in problems[:12])
        parts.append('</ul>')
    counts = Counter(f['group'] for f in frames)
    for group, rows in sorted(groups.items()):
        parts.append(section(group,rows,counts[group]))
    if not groups:
        parts.append('<p class="notice">No timing measurements available.</p>')
    parts.append('<p>Orbit and Earth orientation data &middot; '+escape(sources)+'</p></html>')
    return '\n'.join(parts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images', type=Path, nargs='+', help='solved images or a directory of solved images')
    parser.add_argument('--night', type=date.fromisoformat, help='local evening YYYY-MM-DD (default yesterday)')
    parser.add_argument('--timezone', default='America/Chicago')
    parser.add_argument('--html', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path.home()/'.cache/vast-gnss')
    parser.add_argument('--sp3', type=Path, help='offline GPS-time orbit file (.sp3 or .sp3.gz)')
    parser.add_argument('--iers', type=Path, help='local finals2000A.all')
    parser.add_argument('--site', type=float, nargs=3, metavar=('EAST_DEG','LAT_DEG','HEIGHT_M'))
    parser.add_argument('--gaia', type=Path, default=CATALOG.parent/'gaia_dr2',
                        help='Gaia DR2 directory (default: selected VaST tree under lib/catalogs)')
    parser.add_argument('--delay', type=float, default=0., help='trial window center in seconds')
    args = parser.parse_args(argv)
    if not np.isfinite(args.delay):
        parser.error('--delay must be finite')
    zone = ZoneInfo(args.timezone)
    night = args.night or datetime.now(zone).date()-timedelta(days=1)
    start, stop = window(night,zone)
    problems, frames, groups, sources = [], [], {}, 'unavailable'
    warnings.filterwarnings('ignore', category=FITSFixedWarning)
    iers.conf.auto_download = False
    try:
        seen = set()
        for path in sorted(set(candidates(args.images, night))):
            try:
                frame = read_frame(path,start,stop,args.site)
                if frame:
                    key = (path.name, frame['utc'], frame['group'])
                    if key in seen:
                        continue
                    seen.add(key)
                    frames.append(frame)
            except (OSError, KeyError, TypeError, ValueError, StopIteration) as exc:
                problems.append(f'{path.name}: {exc}')
        if not frames:
            raise ValueError('No images found for this night')
        if not args.gaia.is_dir():
            raise ValueError('Local Gaia DR2 catalog is missing')
        frames.sort(key=lambda f: f['utc'])
        first = Time(frames[0]['utc']).to_datetime(timezone.utc)
        last = max(Time(f['utc']).to_datetime(timezone.utc)+timedelta(seconds=f['seconds']) for f in frames)
        path = args.sp3 or nightly_orbit(args.cache, first, last)
        eop = args.iers
        if not eop:
            if args.sp3:
                eop = Path(iers.IERS_A_FILE)
            else:
                eop = args.cache/'finals2000A.all'
                if not eop.exists() or datetime.now().timestamp()-eop.stat().st_mtime > 86400:
                    try:
                        download('https://datacenter.iers.org/data/9/finals2000A.all',eop)
                    except (OSError, EOFError, ValueError) as exc:
                        if not eop.exists():
                            raise
                        problems.append(f'IERS refresh failed. Checking cached data instead ({exc})')
        sources = f'SP3 {path.name}, IERS {eop.name}'
        earth = iers.IERS_A.open(str(eop))
        if Time(first).mjd < earth['MJD'][0].value or Time(last).mjd > earth['MJD'][-1].value:
            raise ValueError('IERS file does not cover the night')
        if Time(last).mjd > earth.meta.get('predictive_mjd',np.inf)+30:
            raise ValueError('Stale Earth orientation predictions. Supply recent --iers finals2000A.all')
        with iers.earth_orientation_table.set(earth):
            groups = measure(frames, Orbits(path), args.gaia, args.delay, problems)
    except (OSError, EOFError, ValueError, RuntimeError, IndexError) as exc:
        problems.append(str(exc))
    html = report(night,args.timezone,frames,groups,problems,sources,args.delay)
    args.html.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',dir=args.html.parent,delete=False,encoding='utf-8') as dst:
        dst.write(html)
        # A web server may read this report under a different account.
        os.fchmod(dst.fileno(), args.html.stat().st_mode & 0o777 if args.html.exists() else 0o644)
    os.replace(dst.name,args.html)
    for message in problems[:12]:
        print(message,file=sys.stderr)
    n = sum(r['selected'] for rows in groups.values() for r in rows)
    print(f'{night}: {len(frames)} exposures, {n} usable GNSS trails. {args.html}')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
