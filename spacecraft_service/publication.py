"""Assemble immutable releases from one consistent read of the private ledger."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import tempfile
import uuid

from . import ledger
from .ephemeris import metadata, open_release, position, sources


def product(target, key, records, start, files, reports=None):
    survey = key == 'TTU'
    name = target['name'] + '-' + key + '.mpc'
    if not re.fullmatch(r'[A-Za-z0-9_-]+\.mpc', name) or name in files:
        raise ValueError('Bad or duplicate product name')
    records.sort(key=lambda row: row[15:32])
    cut = start.replace('-', ' ')
    fitted = [line for line in records if line[15:25] >= cut]
    lines = [(('TTU' if survey else line[77:80]), line[:80]) for line in fitted]
    target['records'].extend(lines)
    if fitted:
        target['inputs'][key] = len(lines)
    sep = '\r\n' if survey else '\n'
    raw = ''.join(line+sep for line in records).encode('ascii')
    files[name] = raw
    entry = dict(key=key, file=name, positions=len(records), fitted=len(lines),
                 fit_from_utc=start, sha256=ledger.digest(raw), line_ending=sep)
    if survey:
        entry.update(label='NMW-TexasTech',source='NMW-TexasTech',role='survey')
    else:
        entry.update(label='Other observers', source='Project Pluto pseudo-MPECs',
                     role='external',reports=reports)
    target['provenance']['collections'].append(entry)


def inputs(db):
    """The same exact records generate the fitter input, attribution and MPC files."""
    targets = ledger.read(db,'targets')
    sites = ledger.read(db,'sites')
    ledger.check_ttu(sites)
    files, gallery = {}, {}
    for code, target in targets.items():
        target.update(records=[],inputs={},mode='combined')
        prov = target['provenance']
        prov['collections'] = []
        start = target['fit_from_utc']
        if 'prior' in prov:
            # Do not re-use observations summarized by an optical state prior.
            last = datetime.fromisoformat(prov['prior']['observations_through'])
            start = max(start,(last+timedelta(days=1)).date().isoformat())
        target['fit_from_utc'] = start
        survey, pairs = [], []
        for (body,) in db.execute('SELECT payload FROM pairs WHERE target=? ORDER BY first',(code,)):
            pair = json.loads(body)
            rows = [f['mpc'] for f in pair['science']]
            if any(r.splitlines()[1][32:] != ledger.TTU_LOCATION for r in rows):
                raise ValueError('Unexpected TTU observing site')
            for event in target.get('impulses_utc', []):
                utc = datetime.fromisoformat(event.replace('Z','+00:00'))
                if ledger.mpc_time(rows[0]) < utc <= ledger.mpc_time(rows[1]):
                    raise ValueError('An assumed impulse splits a TTU discovery pair')
            membership = {r[15:25].replace(' ','-') >= start for r in rows}
            if len(membership)!=1:
                raise ValueError('Fit boundary splits a discovery pair')
            pair['inFit'] = membership.pop()
            for frame in pair['science']:
                if pair['inFit'] and 'trail' in frame:
                    covariance = frame['trail']['extra_cov_as2']
                    if any(value for axis in covariance for value in axis):
                        target.setdefault('trail_errors', {})[frame['mpc'][:80]] = covariance
            pairs.append(pair)
            survey.extend(rows)
        gallery[code] = pairs
        if survey:
            product(target,'TTU',survey,start,files)
        reports, external, seen = [], [], set()
        for alias,url,sha,body,acquired in db.execute(
                'SELECT alias,url,hash,body,acquired FROM reports WHERE target=? ORDER BY alias',(code,)):
            rows = json.loads(body)
            for line in rows:
                key = (line[15:56],line[77:80])
                if key in seen:
                    raise ValueError('Duplicate observation under different aliases')
                seen.add(key)
            reports.append(dict(id=alias,url=url,source_sha256=sha,imported_utc=acquired,
                                positions=len(rows),stations=sorted({r[77:80] for r in rows}),
                                first=rows[0][15:25].replace(' ','-'),last=rows[-1][15:25].replace(' ','-'),
                                fitted=sum(r[15:25].replace(' ','-')>=start for r in rows)))
            external.extend(rows)
        if external:
            product(target,'public',external,start,files,reports)
        target['records'].sort(key=lambda r:r[1][15:32])
        if not target['records']:
            raise ValueError('No observations selected for '+code)
        latest = max(ledger.mpc_time(line) for _,line in target['records'])
        target['latest'] = latest.isoformat(timespec='milliseconds').replace('+00:00','Z')
        target['survey_nights'] = sorted({r[15:25].replace(' ','-') for station,r in target['records']
                                          if station=='TTU'})
    return list(targets.values()), sites, files, gallery, ledger.revision(db)


def add_gallery(root, directory, out, gallery, version):
    """Index by immutable release, COSPAR and sequence. No array in the page."""
    (directory/'images').mkdir()
    summary = {}
    for code,pairs in gallery.items():
        latest = None
        for index, pair in enumerate(pairs):
            for frame in pair['science']+pair['references']:
                frame.pop('timing', None)  # keep detector and nominal exposure data private
                frame.pop('trail', None)
                name = frame['src']
                if not re.fullmatch('[a-f0-9]{64}[.](?:webp|png)',name):
                    raise ValueError('Invalid stored stamp')
                src = root/'stamps'/name
                dst = directory/'images'/name
                if not dst.exists():
                    if src.is_symlink() or ledger.digest(src.read_bytes()) != name[:64]:
                        raise ValueError('Damaged stored stamp')
                    os.link(src,dst)
                    out.execute('INSERT INTO images VALUES (?)',(name,))
                frame['src'] = '?preview='+name+'&release='+version
            out.execute('INSERT INTO gallery VALUES (?,?,?)',(code,index,ledger.text(pair)))
            latest = pair
        summary[code] = dict(count=len(pairs),latest=latest)
    return summary


def trajectory(out, bundle):
    row = struct.Struct('<'+'d'*(9+6*len(bundle['objects'])))
    out.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    out.execute("CREATE TABLE samples(i INTEGER PRIMARY KEY, vector BLOB)")
    samples = bundle.pop('samples')
    for i, vector in enumerate(samples):
        if not all(map(math.isfinite,vector)):
            raise ValueError('Nonfinite trajectory')
        out.execute('INSERT INTO samples VALUES (?,?)',(i,row.pack(*vector)))
    out.execute("INSERT INTO meta VALUES ('orbit',?)",(ledger.text(bundle),))


def write(root, bundle, files, gallery, revision, web=False):
    if web:
        from .web import render
    version = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:12]
    bundle.update(release=version, revision=revision, web=web)
    sources(bundle)
    with tempfile.TemporaryDirectory(dir=root/'releases') as staging:
        directory = Path(staging)/version
        directory.mkdir()
        with closing(sqlite3.connect(directory/'release.sqlite')) as out, out:
            out.executescript('''
              CREATE TABLE gallery(target TEXT,i INTEGER,pair TEXT,PRIMARY KEY(target,i));
              CREATE TABLE images(name TEXT PRIMARY KEY);
              CREATE TABLE files(name TEXT PRIMARY KEY,content BLOB,digest TEXT);
            ''')
            trajectory(out, bundle)
            if web:
                for target in bundle['objects']:
                    for part in target['provenance']['collections']:
                        raw = files[part['file']]
                        if ledger.digest(raw)!=part['sha256']:
                            raise ValueError('Mismatched MPC product')
                        out.execute('INSERT INTO files VALUES (?,?,?)',(part['file'],raw,part['sha256']))
                display = add_gallery(root,directory,out,gallery,version)
                page = render(bundle,display)
                if 'data:image/' in page or '/home/' in page or '/mnt/' in page:
                    raise ValueError('Unexpected embedded data or path in web page')
                out.execute("INSERT INTO meta VALUES ('page',?)",(page,))
        with closing(open_release(directory)[1]) as check:
            db = metadata(check)
            for i,obj in enumerate(db['objects']):
                for jd in (db['start'], db['table_end']-1/86400):
                    point=position(db,jd,db['sites']['TTU'],i)
                    if not 6300 < point['distance_km'] < 1.e8:
                        raise ValueError('Unphysical position')
        directory.rename(root/'releases'/version)
    return version


def promote(root, version, rollback=False):
    """An explicit operator decision. Builds never replace the active release."""
    if not re.fullmatch('[0-9]{8}T[0-9]{6}-[a-f0-9]{12}',version):
        raise ValueError('Bad release identifier')
    path = root/'releases'/version
    with closing(open_release(path)[1]) as check, closing(ledger.database(root)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        bundle = metadata(check)
        if bundle['release']!=version or check.execute('PRAGMA quick_check').fetchone()!=('ok',):
            raise ValueError('Release integrity check failed')
        if not rollback and bundle['revision']!=ledger.revision(db):
            raise ValueError('Ledger changed during review. Build a fresh release.')
        for (name,) in check.execute('SELECT name FROM images'):
            if ledger.digest((path/'images'/name).read_bytes())!=name[:64]:
                raise ValueError('Inconsistent preview')
        pending = root/('.publish-'+uuid.uuid4().hex)
        pending.symlink_to(path.relative_to(root),target_is_directory=True)
        os.replace(pending,root/'current')
