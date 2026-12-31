"""Private measurements. One transaction replaces a complete physical pair.

Cutouts are written before ingestion and survive image cleanup. Published
releases use hard links so a new fit does not duplicate every image.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile


# MPC roving records use east longitude and height above the WGS84 ellipsoid.
TTU_LOCATION = '1 258.041610 +33.748280   994                247'
MIN_SNR = 3.5


def usable_signal(first, second):
    """Use the same discovery thresholds before the preview and at ingest."""
    return (math.isfinite(first) and math.isfinite(second)
            and min(first, second) >= MIN_SNR
            and first + second >= 5 * math.sqrt(2))


def check_ttu(sites):
    """Require the station used by the solver to match every TTU v line."""
    _, lon, lat, height, _ = TTU_LOCATION.split()
    lon, lat = map(math.radians, (float(lon), float(lat)))
    e2 = 1 - (1 - 1/298.257223563)**2
    n = 6378137 / math.sqrt(1 - e2*math.sin(lat)**2)
    p = (n+float(height))*math.cos(lat)
    xyz = (p*math.cos(lon), p*math.sin(lon), (n*(1-e2)+float(height))*math.sin(lat))
    if not math.dist(xyz, [1000*x for x in sites['TTU']]) < 1:
        raise ValueError('TTU geocentric station differs from the MPC roving location')


def text(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':'), sort_keys=True)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def database(root):
    return sqlite3.connect((Path(root) / 'ledger.sqlite').as_uri() + '?mode=rw',
                           uri=True, timeout=30)


def initialize(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ('stamps', 'releases', 'imports'):
        (root/name).mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(root/'ledger.sqlite')) as db:
        db.executescript('''
          CREATE TABLE registry (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE pairs (target TEXT, camera TEXT, first TEXT, second TEXT,
             payload TEXT NOT NULL, updated TEXT NOT NULL,
             PRIMARY KEY(target, camera, first), UNIQUE(target, camera, second));
          CREATE TABLE reports (target TEXT, alias TEXT, url TEXT, hash TEXT,
             body TEXT, acquired TEXT, PRIMARY KEY(target,alias));
          CREATE TABLE changes (seq INTEGER PRIMARY KEY, action TEXT, ref TEXT,
             modified TEXT DEFAULT CURRENT_TIMESTAMP);
        ''')


def update(db, key, value):
    db.execute('INSERT OR REPLACE INTO registry VALUES (?,?)', (key, text(value)))
    db.execute("INSERT INTO changes(action,ref) VALUES ('registry',?)", (key,))


def read(db, key):
    item = db.execute('SELECT value FROM registry WHERE key=?', (key,)).fetchone()
    if not item:
        raise ValueError('Missing registry entry: '+key)
    return json.loads(item[0])


def revision(db):
    return db.execute('SELECT coalesce(max(seq),0) FROM changes').fetchone()[0]


def put_report(db, target, alias, url, sha, rows):
    """Called only for an approved source. Corrections supersede the old report."""
    if not re.fullmatch('[A-Za-z0-9_-]{1,7}', alias) or not url.startswith('https://'):
        raise ValueError('Invalid optical report source')
    if not rows or not re.fullmatch('[0-9a-f]{64}', sha):
        raise ValueError('Empty report or missing source checksum')
    for line in rows:
        if (len(line) != 80 or not line.isascii() or line[5:12].strip() != alias
                or line[14] not in 'BC' or not line[77:80].isalnum()):
            raise ValueError('Expected 80-column fixed-site MPC optical observations')
        mpc_time(line)
    value = (target, alias, url, sha, text(sorted(set(rows), key=lambda r:r[15:32])))
    if db.execute('SELECT * FROM reports WHERE target=? AND alias=? AND url=? AND hash=? AND body=?',
                  value).fetchone():
        return
    db.execute('INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)', value)
    db.execute("INSERT INTO changes(action,ref) VALUES ('report',?)", (text([target,alias,sha]),))


def mpc_time(line):
    month = datetime.strptime(line[15:22], '%Y %m').replace(tzinfo=timezone.utc)
    timestamp = month + timedelta(days=float(line[23:32])-1)
    if timestamp.month != month.month:
        raise ValueError('Bad MPC calendar date')
    return timestamp


def save_bytes(directory, data, extension):
    """Place a complete immutable file at its content address, never a FITS symlink."""
    name = digest(data) + '.' + extension
    dest = directory / name
    if not dest.exists():
        with tempfile.NamedTemporaryFile(dir=directory) as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            try:
                os.link(output.name, dest)
            except FileExistsError:
                pass
    if dest.is_symlink() or dest.read_bytes() != data:
        raise ValueError('Damaged stored product')
    return name


def checked_frame(frame, target, measured):
    out = {k: frame[k] for k in ('camera','utc','src','marks')}
    if out['camera'] not in ('Q1','Q2') or not out['utc'].endswith('Z'):
        raise ValueError('Missing camera or exposure midpoint')
    utc = datetime.fromisoformat(out['utc'][:-1]+'+00:00')
    out['utc'] = utc.isoformat(timespec='milliseconds').replace('+00:00','Z')
    if len(out['marks']) != 2 or any(len(p)!=2 or not all(0 <= a <= 1 for a in p) for p in out['marks']):
        raise ValueError('Marker off stamp')
    if measured:
        if 'trail' in frame:
            trail = frame['trail']
            ends = trail['endpoints_xy']
            if (len(ends) != 2 or not 3 < math.dist(*ends) <= 80
                    or any(len(p)!=2 or not all(math.isfinite(v) for v in p) for p in ends)
                    or not trail['duration_s'] > 0):
                raise ValueError('Invalid measured trail')
            if 'timing' in frame and abs((ends[0][1]+ends[1][1])/2-frame['timing']['detector_y']) > 1e-6:
                raise ValueError('Trail midpoint does not match the timing row')
            out['trail'] = trail
        if 'timing' in frame:
            t = frame['timing']
            # Validate both the original millisecond key and physical UTC.
            # N.I.N.A. includes a seventh fractional digit on these cameras.
            start = datetime.fromisoformat(t['start_utc'].rstrip('Z')[:26]).replace(tzinfo=timezone.utc)
            if not (0 < t['exposure_s'] < 3600 and 1 <= t['detector_y'] <= 6388
                    and 0 < t['offset_s'] < 2):
                raise ValueError('Invalid TTU timing data')
            mid = start + timedelta(seconds=t['exposure_s']/2)
            if (mid.isoformat(timespec='milliseconds').replace('+00:00','Z') != t['nominal_utc']
                    or mid + timedelta(seconds=t['offset_s']) != utc):
                raise ValueError('Inconsistent TTU timing data')
            out['timing'] = t
            out['utc'] = utc.isoformat(timespec='microseconds').replace('+00:00','Z')
        first, second = frame['mpc'].splitlines()
        if (len(first)!=80 or len(second)!=80 or first[:9]!=target or first[14]!='V'
                or first[77:]!='247' or second[:14]!=first[:14] or second[14]!='v'
                or second[15:32]!=first[15:32]
                or second[32:]!=TTU_LOCATION
                or abs((mpc_time(first)-utc).total_seconds()) > .045):
            raise ValueError('Invalid TTU V/v measurement or time mismatch')
        if not (math.isfinite(frame['mag']) and math.isfinite(frame['snr']) and frame['snr'] >= MIN_SNR):
            raise ValueError('Unusable photometry')
        out.update(mpc=first+'\r\n'+second, mag=frame['mag'], snr=frame['snr'])
    return out


def nominal_utc(frame):
    # Historical and uncorrected exposures already use the nominal midpoint.
    return frame['timing']['nominal_utc'] if 'timing' in frame else frame['utc']


def prepare(directory, target, pair, images):
    """Strip private fields, verify both exposures and materialize four images."""
    if not re.fullmatch(r'\d{4}-\d{3}[A-Z]', target):
        raise ValueError('Expected COSPAR ID')
    result = {k:pair[k] for k in ('field','camera','side','scale')}
    if not re.fullmatch(r'[A-Za-z0-9_.+-]{1,80}',result['field']):
        raise ValueError('Bad field label')
    seen = set()
    for kind in ('science', 'references'):
        if len(pair[kind])!=2:
            raise ValueError('Expected a pair with both references')
        result[kind] = []
        for frame in pair[kind]:
            item = checked_frame(frame,target,kind=='science')
            key = (nominal_utc(item),item['camera'])
            if key in seen:
                raise ValueError('Duplicate exposure')
            seen.add(key)
            data = images[item['src']]
            if data[:4]!=b'RIFF' or data[8:12]!=b'WEBP':
                raise ValueError('Invalid WebP preview')
            item['src'] = save_bytes(directory, data, 'webp')
            result[kind].append(item)
    a,b = result['science']
    if not usable_signal(a['snr'], b['snr']):
        raise ValueError('Insufficient combined discovery signal')
    first,second = nominal_utc(a),nominal_utc(b)
    if (first>=second or datetime.fromisoformat(a['utc'][:-1])>=datetime.fromisoformat(b['utc'][:-1])
            or a['camera']!=b['camera'] or a['camera']!=pair['camera']):
        raise ValueError('Mismatched discovery exposures')
    result['id'] = target + '-' + digest(text([a['camera'],first,second]).encode())[:16]
    return result


def ingest(root, db, target, pair, folder):
    """Commit only complete pairs. Reprocessing the same WCS is idempotent."""
    if target not in read(db,'targets'):
        raise ValueError('Unregistered spacecraft')
    images = {}
    for frame in pair['science']+pair['references']:
        name = frame['src']
        if not re.fullmatch(r'[0-9a-f]{64}\.webp',name):
            raise ValueError('Unexpected stamp name')
        images[name]=(folder/name).read_bytes()
    if prepare(root/'stamps',target,pair,images) != pair:
        raise ValueError('Pair metadata or image checksum changed')
    a,b = map(nominal_utc, pair['science'])
    key = (target,pair['camera'],a,b)
    previous = db.execute('''SELECT first,second,payload FROM pairs WHERE target=? AND camera=?
                             AND (first IN (?,?) OR second IN (?,?))''',key+(a,b)).fetchall()
    body = text(pair)
    if previous:
        if len(previous)!=1 or previous[0][:2]!=(a,b):
            raise ValueError('An exposure is already used by another pair')
        if previous[0][2]==body:
            return False
        for old,new in zip(json.loads(previous[0][2])['science'],pair['science']):
            if 'timing' in old:
                if 'timing' not in new:
                    print('Keeping existing timing correction for', pair['id'])
                    return False
                if any(old['timing'][k]!=new['timing'][k] for k in ('start_utc','exposure_s')):
                    raise ValueError('Different exposures share a nominal UTC key')
    db.execute('INSERT OR REPLACE INTO pairs VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)',key+(body,))
    db.execute("INSERT INTO changes(action,ref) VALUES ('pair',?)", (pair['id'],))
    return True
