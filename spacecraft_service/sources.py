"""Offline optical imports and an optional, low-rate Project Pluto lead cache.

Polling never admits a measurement or changes an active orbit. The reviewer
chooses an exact report and digest, then runs the separate import command.
"""
from datetime import date, timedelta
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bs4 import BeautifulSoup

BASE = 'https://www.projectpluto.com/'
REPORT = BASE + 'neocp2/mpecs/{}.htm'
INDEX = BASE + 'sat_id2.htm'
OPTICAL = BASE + 'tles/19040a{:02d}.tle'
TARGETS = ('2011-037A', '2019-040A')
ALIAS = re.compile('[A-Za-z0-9_-]{1,7}')
DAY = 86400
MAX_BYTES = 2_000_000


def report(raw, alias):
    """Return verbatim 80-column optical observations outside the x mask."""
    if not ALIAS.fullmatch(alias):
        raise ValueError('Invalid pseudo-MPEC identifier')
    page = BeautifulSoup(raw.decode('utf-8'), 'html.parser')
    # Some reports mix public positions with explicitly redacted NEOCP
    # observations. Discard those rows without trying to decode them.
    for tag in page.select('code.neocp'):
        tag.replace_with('\0')
    start, end = (page.find('a', attrs={'name': name}) for name in ('ast','stations'))
    if not start or not end or not start.find_parent('pre') or end.find_parent('pre') is not start.find_parent('pre'):
        raise ValueError('Missing pseudo-MPEC astrometry section')
    lines = []
    for item in start.next_elements:
        if item is end:
            break
        if isinstance(item, str):
            lines.append(item)
    else:
        raise ValueError('Incomplete pseudo-MPEC')
    rows = []
    for row in ''.join(lines).splitlines():
        if row.strip() in ('','Astrometry:') or '\0' in row:
            continue
        if (len(row)!=80 or not row.isascii() or not row.isprintable()
                or row[5:12].strip()!=alias or row[14] not in 'BC'
                or not row[77:].isalnum() or row[64] not in ' xX'):
            raise ValueError('Malformed, mismatched or unsupported optical record')
        if row[64] in 'xX':
            continue
        date.fromisoformat(row[15:25].replace(' ','-'))
        if not re.fullmatch(r'\.\d+ *',row[25:32]) or row[44] not in '+-':
            raise ValueError('Bad epoch or declination')
        h,m,s = map(float,row[32:44].split())
        d,a,b = map(float,row[45:56].split())
        if not (0<=h<24 and 0<=m<60 and 0<=s<60 and 0<=a<60 and 0<=b<60
                and 0<=d+a/60+b/3600<=90):
            raise ValueError('Bad sky coordinates')
        rows.append(row)
    if not rows:
        raise ValueError('No usable optical astrometry')
    return rows


def _cutoff(value):
    """Find_Orb omits repeated years and months in the observed date range."""
    months = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
    terms = value.split('-')
    if len(terms)>2:
        raise ValueError('Ambiguous observation range')
    year = month = None
    first = None
    for term in terms:
        part = term.strip().split()
        if len(part)==3:
            year = int(part.pop(0))
        if len(part)==2:
            month = months.index(part.pop(0)[:3].lower())+1
        if not year or not month or len(part)!=1:
            raise ValueError('Missing observation date')
        last = date(year,month,int(part[0]))
        if first and first>last:
            raise ValueError('Reversed observation range')
        first = last
    return last


def optical_state(raw):
    """Decode only Project Pluto's integrated Spektr-RG H vectors.

    Select the midnight immediately after the last night of observations.
    The product also tabulates forecasts. Its last row is not a data cutoff.
    """
    body = raw.decode('ascii')
    lines = body.splitlines()
    if (not body.startswith('# Made by eph2tle,') or '# Times are all TDT' not in lines
            or '# Orbital elements:  2019-040A = NORAD 44432 = Spektr-RG' not in lines):
        raise ValueError('Expected Project Pluto Spektr-RG optical product')
    summaries = re.findall(r'^# +(?:\d+ of )?\d+ observations (.+?); mean residual ',body,re.M)
    if not summaries:
        raise ValueError('Missing last observed date')
    through = max(map(_cutoff,summaries))
    epoch = through+timedelta(days=1)
    mjd = (epoch-date(1858,11,17)).days
    i, = [i for i,line in enumerate(lines) if line.startswith(f'# MJD {mjd}.000000 (')]
    name,p,v = lines[i+1:i+4]
    if (name!='2019-040A = NORAD 44432 = Spektr-RG' or len(p)!=69 or len(v)!=69
            or not p.startswith('1 44432U 19040A ') or p[62]!='H'
            or not v.startswith('2 44432 ') or v[8:33].strip()):
        raise ValueError('Expected independent Cartesian H state')
    # The compact header stores the same epoch in UTC, just before TT
    # midnight. Reject a shifted, spliced or mislabeled vector.
    previous = through.strftime('%y%j')
    if not re.fullmatch(previous + r'\.99\d{6}', p[18:32]) or float(p[23:32]) < 0.998:
        raise ValueError('Inconsistent optical state epoch')
    for row in (p,v):
        checksum = sum(int(c) if c.isdigit() else int(c=='-') for c in row[:68])
        if str(checksum%10)!=row[-1] or not re.fullmatch(r'[+-][A-Z0-9]{8}( [+-][A-Z0-9]{8}){2}',row[33:62]):
            raise ValueError('Corrupt optical vector')
    xyz = [int(p[j:j+9],36)*1e-3 for j in (33,43,53)]
    vel = [int(v[j:j+9],36)*1e-7 for j in (33,43,53)]
    if not 500000 < math.hypot(*xyz) < 3000000 or math.hypot(*vel)>3:
        raise ValueError('Unexpected Spektr-RG state')
    start, = re.findall(r'^# Ephemeris start: +\d+ +[A-Za-z.]+ +(\d{4}) ',body,re.M)
    return dict(source=OPTICAL.format(int(start)%100),source_sha256=hashlib.sha256(raw).hexdigest(),
                format='Project Pluto H',cospar='2019-040A',mjd_tt=float(mjd),
                observations_through=through.isoformat(), position_km=xyz,velocity_km_s=vel)


def leads(raw, year):
    """Read recent leads only and build canonical URLs locally."""
    page = BeautifulSoup(raw.decode('utf-8'), 'html.parser')
    removed = page.find('a', attrs={'name':'removed'})
    block = removed and removed.find_next('pre')
    if not block:
        raise ValueError('Missing identification list')
    results = {}
    for line in block.get_text().splitlines():
        match = re.match(r'^\s*([A-Za-z0-9_-]{1,7})\s+[^()]+\((\d{4}) [^)]*\)\s*=\s*(\d{4}-\d{3}[A-Z])\b',line)
        if match:
            alias, yyyy, code = match.groups()
            if code in TARGETS and year-1<=int(yyyy)<=year:
                if results.setdefault(alias,code)!=code:
                    raise ValueError('Ambiguous report identifier')
    return results


def _save(dest, body):
    tmp = dest.with_suffix('.tmp')
    tmp.write_bytes(body)
    os.replace(tmp,dest)


class _OriginalSource(HTTPRedirectHandler):
    """Leave moved resources for review before changing their attribution."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


urlopen = build_opener(_OriginalSource).open


def _metadata(directory, url):
    return directory/(hashlib.sha256(url.encode()).hexdigest()+'.json')


def _get(directory,url,now,period=DAY):
    meta = _metadata(directory, url)
    entry = json.loads(meta.read_bytes()) if meta.exists() else {'url':url}
    old = directory/entry['sha256'] if 'sha256' in entry else None
    cached = old.read_bytes() if old and old.is_file() else None
    if cached and hashlib.sha256(cached).hexdigest()!=entry['sha256']:
        raise ValueError('Damaged source cache')
    if now < entry.get('retry_at',0):
        return cached
    headers = {'User-Agent':'NMW-TexasTech optical spacecraft review'}
    if cached:
        if entry.get('etag'):
            headers['If-None-Match']=entry['etag']
        if entry.get('modified'):
            headers['If-Modified-Since']=entry['modified']
    try:
        try:
            with urlopen(Request(url,headers=headers),timeout=10) as response:
                body = response.read(MAX_BYTES+1)
                if response.geturl()!=url or not 0<len(body)<=MAX_BYTES:
                    raise ValueError('Unexpected download size or location')
                sha = hashlib.sha256(body).hexdigest()
                _save(directory/sha,body)
                entry.update(sha256=sha,acquired_utc=now,etag=response.headers.get('ETag'),
                             modified=response.headers.get('Last-Modified'))
        except HTTPError as error:
            error.close()
            if error.code!=304 or cached is None:
                raise
            body = cached
    except (OSError,ValueError,HTTPException):
        errors = min(entry.get('errors',0)+1,6)
        entry.update(errors=errors,retry_at=now+min(7*DAY,3600*4**errors))
        _save(meta,json.dumps(entry).encode())
        raise
    entry.update(checked_utc=now,errors=0,retry_at=now+period)
    _save(meta,json.dumps(entry).encode())
    return body


def poll(directory,year):
    """Refresh private leads for manual review. Never touch the orbit ledger."""
    cache=Path(directory)/'leads'
    cache.mkdir(mode=0o700,parents=True,exist_ok=True)
    now=int(time.time())
    for y in (year,year-1):
        url=OPTICAL.format(y%100)
        try:
            raw=_get(cache,url,now,DAY if y==year else 7*DAY)
            if raw:
                state=optical_state(raw)
                if state['source']!=url:
                    raise ValueError('Wrong product year')
                print('optical-state',state['cospar'],cache/state['source_sha256'],
                      state['source_sha256'],state['observations_through'])
                break  # Only look back when this year's product is unavailable.
        except (OSError,ValueError,HTTPException) as error:
            print('Warning:',url,error)
    listing=_get(cache,INDEX,now)
    if not listing:
        return
    # Check new reports first, then rotate through the least recently
    # checked reports. A long list must not starve older corrections.
    def priority(lead):
        meta = _metadata(cache, REPORT.format(lead[0]))
        return json.loads(meta.read_bytes()).get('retry_at',0) if meta.exists() else 0

    remaining = dict.fromkeys(TARGETS,4)
    for alias,code in sorted(leads(listing,year).items(),key=priority):
        if not remaining[code]:
            continue
        remaining[code] -= 1
        url=REPORT.format(alias)
        try:
            raw=_get(cache,url,now,7*DAY)
            if raw:
                sha=hashlib.sha256(raw).hexdigest()
                print('report',code,alias,cache/sha,sha,len(report(raw,alias)),'positions')
        except (OSError,ValueError,HTTPException) as error:
            print('Warning:',url,error)
