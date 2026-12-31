"""Topocentric directions from an immutable release. No orbit fitting or network."""
import datetime as dt
import json
import math
import re
import sqlite3
import struct
from pathlib import Path


def open_release(root):
    # Resolve the symlink once. A concurrent publish must not change any paths
    # used for this request, even between reading a row and loading its image.
    root = Path(root).resolve(strict=True)
    uri = (root / "release.sqlite").as_uri() + "?mode=ro&immutable=1"
    return root, sqlite3.connect(uri, uri=True)


def metadata(connection):
    db = json.loads(connection.execute("SELECT value FROM meta WHERE key='orbit'").fetchone()[0])
    db["samples"] = Samples(connection, len(db["objects"]))
    return db


class Samples:
    """Read just the four rows needed for a cubic interpolation."""
    def __init__(self, connection, count):
        self.connection = connection
        self.row = struct.Struct("<" + "d" * (9 + 6 * count))

    def __getitem__(self, interval):
        rows = self.connection.execute(
            "SELECT vector FROM samples WHERE i>=? AND i<? ORDER BY i",
            (interval.start, interval.stop))
        return [self.row.unpack(row[0]) for row in rows]


def sources(bundle):
    result = {}
    for obj in bundle['objects']:
        provenance = obj['provenance']
        if obj['cospar'] in result:
            raise ValueError('duplicate object')
        totals = {}
        for part in provenance['collections']:
            if not part['source'] or part['role'] not in ('survey','external','historical'):
                raise ValueError('unknown source')
            if part['role'] != 'survey':
                reports = part['reports']
                if (not reports or sum(r['positions'] for r in reports) != part['positions']
                        or not all(r['id'] and r['stations'] and r['url'].startswith('https://') for r in reports)):
                    raise ValueError('missing measurement sources')
            if part['fitted']:
                totals[part['key']] = totals.get(part['key'], 0) + part['fitted']
        if totals != obj['inputs']:
            raise ValueError('incomplete sources for fit')
        if 'seed' in provenance and not all(provenance['seed'][k] for k in ('url','source','role')):
            raise ValueError('missing initial orbit source')
        if 'prior' in provenance and not all(provenance['prior'][k] for k in ('url','source','sha256','observations_through')):
            raise ValueError('missing prior source')
        result[obj['cospar']] = provenance
    return result

D = 86400
ASEC = 180*3600/math.pi


def angle(value, ra=False):
    unit = 1000 if ra else 100
    ticks = int(abs(value)*(240 if ra else 3600)*unit + .5)
    if ra:
        ticks %= 24*3600*unit
    prefix = '' if ra else ('-' if value < 0 else '+')
    h, ticks = divmod(ticks, 3600*unit)
    m, ticks = divmod(ticks, 60*unit)
    return f'{prefix}{h:02d}:{m:02d}:{ticks//unit:02d}.{ticks%unit:0{3 if ra else 2}d}'


def line_of_sight(db, jd, xyz, index):
    """Cubic interpolation of vectors, then site subtraction and light time."""
    x = (jd-db['start'])*D/db['step'] + db['pad']
    i = math.floor(x)
    u = x-i
    w = (-u*(u-1)*(u-2)/6, (u+1)*(u-1)*(u-2)/2,
         -(u+1)*u*(u-2)/2, (u+1)*u*(u-1)/6)
    if i < 1:
        raise RuntimeError('No interpolation data')
    rows = db['samples'][i-1:i+3]
    if len(rows) != 4:
        raise RuntimeError('No interpolation data')
    v = [sum(y*a for y, a in zip(column, w)) for column in zip(*rows)]
    k = 9+6*index
    pos = [v[k+j]-sum(a*b for a,b in zip(v[3*j:3*j+3], xyz)) for j in range(3)]
    ray = pos
    for _ in range(2):
        light_time = math.hypot(*ray)/299792.458
        ray = [pos[j]-light_time*v[k+3+j] for j in range(3)]
    return ray


def position(db, jd, xyz, index):
    ray = line_of_sight(db, jd, xyz, index)
    x, y, z = ray
    a = math.atan2(y, x)
    b = math.atan2(z, math.hypot(x, y))
    east = [-math.sin(a), math.cos(a), 0]
    north = [-math.sin(b)*math.cos(a), -math.sin(b)*math.sin(a), math.cos(b)]
    prev = line_of_sight(db, jd-1/D, xyz, index)
    post = line_of_sight(db, jd+1/D, xyz, index)
    vel = [(r-l)*60*ASEC/(2*math.hypot(*ray)) for l, r in zip(prev, post)]
    dx, dy = [sum(a*b for a, b in zip(axis, vel)) for axis in (east, north)]
    ra = math.degrees(a) % 360
    dec = math.degrees(b)
    return dict(ra=angle(ra, True), dec=angle(dec),
                ra_deg=round(ra, 9), dec_deg=round(dec, 9),
                east_as_min=round(dx, 3), north_as_min=round(dy, 3),
                speed_as_min=round(math.hypot(dx, dy), 3),
                distance_km=round(math.hypot(*ray), 1))


def query(db, params):
    if set(params) - {'site', 'jd', 'format'} or len(params.get('site', [])) != 1:
        raise ValueError('Supply one site, JD UTC and optional format')
    code = params['site'][0].upper()
    if code not in db['sites']:
        raise ValueError('Unknown or mobile site. Choose TTU, 500 or a fixed MPC code')
    fmt = params.get('format', ['json'])
    if fmt not in [['json'], ['text'], ['vast']]:
        raise ValueError('Use format=json or format=text')
    stamps = params.get('jd', [])
    if not 1 <= len(stamps) <= (1 if fmt != ['json'] else 8):
        raise ValueError('Provide 1 to 8 epochs, or one epoch for plain text')
    epochs = []
    for stamp in stamps:
        if not re.fullmatch(r'[0-9]{7}(?:\.[0-9]{1,12})?', stamp):
            raise ValueError('Use a decimal Julian date in UTC')
        jd = float(stamp)
        if fmt != ['json'] and not any(o['start'] <= jd < o['end'] for o in db['objects']):
            raise ValueError('Epoch outside orbit coverage')
        if not (2_000_000 <= jd <= 3_000_000):
            raise ValueError('epoch outside supported calendar')
        utc = dt.datetime.fromtimestamp(round((jd-2440587.5)*D, 3), dt.timezone.utc)
        rows = []
        for i, obj in enumerate(db['objects']):
            row = {k:obj[k] for k in ('name','cospar','norad','latest','mode','start','end')}
            nominal_end = obj.get('expires', obj['end'])
            row.update(nominal_end=nominal_end, uncertainty_arcsec=None,
                       forecast=utc.isoformat()[:19] > obj['latest'][:19],
                       epoch_tt=obj['dynamics']['epoch_tt'])
            if obj.get('suspended'):
                row['status'] = 'suspended'
            elif obj['start'] <= jd < obj['end']:
                try:
                    row.update(status='warning_only', recovery=jd >= nominal_end,
                               **position(db, jd, db['sites'][code], i))
                    if not all(math.isfinite(row[k]) for k in ('ra_deg','dec_deg','distance_km','speed_as_min')):
                        raise ValueError('nonfinite position')
                except (ArithmeticError, ValueError) as exc:
                    raise RuntimeError('invalid orbit release') from exc
            else:
                row['status'] = 'outside_validity'
            rows.append(row)
        epochs.append(dict(jd=jd, utc=utc.isoformat(timespec='milliseconds').replace('+00:00','Z'),
                           targets=rows))
    result = dict(version=1, release=db['release'], site=code, timescale='UTC',
                  frame='astrometric J2000', epochs=epochs, sources=sources(db))
    if fmt != ['json']:
        if not any(o['status']=='warning_only' for o in epochs[0]['targets']):
            raise ValueError('No predictions for this epoch')
        return ''.join(f"{o['ra']} {o['dec']} {o['name']}\n" for o in epochs[0]['targets']
                       if o['status']=='warning_only')
    return result
