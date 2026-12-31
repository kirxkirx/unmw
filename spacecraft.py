#!/usr/bin/env python3
"""Read-only NMW spacecraft CGI. Only approved release products are addressable."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs

from nmw_coord_lib import read_config_vars
from spacecraft_service.ephemeris import metadata, open_release, query, sources

ROOT = Path(__file__).resolve().parent


def respond(body, mime='application/json', status='200 OK', version=None, attachment=None):
    if isinstance(body, dict):
        body = json.dumps(body, separators=(',', ':'), allow_nan=False) + '\n'
    data = body.encode('ascii') if isinstance(body, str) else body
    headers = ['Status: ' + status, 'Content-Type: ' + mime, 'X-Content-Type-Options: nosniff',
               'Content-Length: ' + str(len(data)), 'Cache-Control: no-store']
    if version:
        headers += ['X-Orbit-Release: ' + version, 'Link: <?sources=1&release=' + version + '>; rel="describedby"']
    if attachment:
        headers.append('Content-Disposition: attachment; filename="' + attachment + '"')
    sys.stdout.buffer.write(('\r\n'.join(headers) + '\r\n\r\n').encode('ascii') + data)


def missing():
    respond({'error': 'No such product'}, status='404 Not Found')


def serve(root, db, web, raw):
    meta = metadata(db)
    version = meta['release']
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', version):
        raise RuntimeError('Invalid release')
    if len(raw) > 2048:
        return respond({'error': 'Query too long'}, status='400 Bad Request')
    try:
        # Python 3.9 and 3.10 reject an empty query under strict parsing.
        params = parse_qs(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=12) if raw else {}
        requested = params.pop('release', None)
        if requested is not None and requested != [version]:
            return respond({'error': 'Release changed. Reload the page.'}, status='409 Conflict')
        if set(params) == {'sources'} and params['sources'] == ['1']:
            return respond(dict(release=version, sources=sources(meta)), version=version)
        if 'site' in params:
            if params['site'] == ['247']:
                return respond({'error': '247 is a roving code. Use TTU or a fixed station.'},
                               status='400 Bad Request')
            body = query(meta, params)
            return respond(body, 'application/json' if isinstance(body, dict) else 'text/plain',
                           version=version)
        if not web:
            return missing()
        if not raw:
            page = db.execute("SELECT value FROM meta WHERE key='page'").fetchone()
            return respond(page[0], 'text/html; charset=utf-8', version=version) if page else missing()
        if any(len(v) != 1 for v in params.values()):
            return missing()
        if set(params) == {'file'}:
            name = params['file'][0]
            row = db.execute('SELECT content, digest FROM files WHERE name=?', (name,)).fetchone()
            if not row or not re.fullmatch(r'[A-Za-z0-9_-]+\.mpc', name):
                return missing()
            if hashlib.sha256(row[0]).hexdigest() != row[1]:
                raise RuntimeError('Damaged observation file')
            return respond(row[0], 'text/plain', version=version, attachment=name)
        if requested and set(params) == {'pair', 'index'} and re.fullmatch('[0-9]{1,9}', params['index'][0]):
            idx = int(params['index'][0])
            row = db.execute('SELECT pair FROM gallery WHERE target=? AND i=?',
                             (params['pair'][0], idx)).fetchone()
            return (respond(dict(release=version, index=idx, pair=json.loads(row[0])),
                            version=version) if row else missing())
        if requested and set(params) == {'preview'}:
            name = params['preview'][0]
            if not re.fullmatch(r'[0-9a-f]{64}\.(?:png|webp)', name):
                return missing()
            if not db.execute('SELECT 1 FROM images WHERE name=?', (name,)).fetchone():
                return missing()
            data = (root / 'images' / name).read_bytes()
            digest, ext = name.split('.')
            if hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError('Damaged image')
            return respond(data, 'image/' + ext, version=version)
        return missing()
    except ValueError:
        return respond({'error': 'Invalid site, epoch, coverage or format'}, status='400 Bad Request')


def main():
    if os.environ.get('REQUEST_METHOD') != 'GET':
        return respond({'error': 'Use GET'}, status='405 Method Not Allowed')
    conf = read_config_vars('UNMW_SPACECRAFT_API', 'UNMW_SPACECRAFT_WEB',
                            'UNMW_SPACECRAFT_RELEASE', config_dir=str(ROOT))
    current = Path(conf['UNMW_SPACECRAFT_RELEASE'])
    if conf['UNMW_SPACECRAFT_API'] != 'yes' or not current.is_absolute():
        raise RuntimeError('Disabled')
    root, db = open_release(current)
    try:
        serve(root, db, conf['UNMW_SPACECRAFT_WEB'] == 'yes', os.environ.get('QUERY_STRING', ''))
    finally:
        db.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('Spacecraft CGI unavailable:', type(exc).__name__, file=sys.stderr)
        respond({'error': 'Ephemerides unavailable'}, status='503 Service Unavailable')
