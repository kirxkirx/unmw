"""Offline UNMW spacecraft administration. Run from the UNMW checkout with -m."""
import argparse
from contextlib import closing
from datetime import date, datetime, timezone
import fcntl
import json
import os
import tempfile
from pathlib import Path
import sqlite3
import sys

from . import bootstrap, ledger, publication
from .ephemeris import open_release, metadata


def impulse_utc(value):
    """Store UTC to a whole second. A calendar date means midnight UTC."""
    raw = value.removesuffix('Z')
    try:
        fmt = '%Y-%m-%dT%H:%M:%S' if 'T' in raw else '%Y-%m-%d'
        return datetime.strptime(raw, fmt).isoformat()+'Z'
    except ValueError as err:
        raise argparse.ArgumentTypeError('Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS UTC') from err


def review(root, version):
    """Show private fit checks without exposing them in the CGI."""
    if Path(version).name != version or version in ('', '.', '..'):
        raise ValueError('Expected a release identifier')
    with closing(open_release(root/'releases'/version)[1]) as db:
        bundle = metadata(db)
        if bundle['release'] != version:
            raise ValueError('Inconsistent release identifier')
        fields = ('name', 'latest', 'inputs', 'dynamics', 'ttu_fit_as', 'public_fit_as',
                  'public_only_on_ttu_as', 'diagnostics', 'uncertainty')
        print(json.dumps([{k:o.get(k) for k in fields} for o in bundle['objects']], indent=2))


def coverage(bundle):
    def day(jd):
        return datetime.fromtimestamp((jd-2440587.5)*86400, timezone.utc).date()

    return f"{day(bundle['start'])} through {day(bundle['table_end']-1/86400)} UTC"


def summary(bundle):
    print('Release', bundle['release'], '(web and API)' if bundle['web'] else '(API only)')
    print('Table covers', coverage(bundle))
    for obj in bundle['objects']:
        name = obj['name'] + (' (SUSPENDED)' if obj.get('suspended') else '')
        print(name, 'last observation', obj['latest'])
        for source, key in [('TTU', 'ttu_fit_as'), ('public', 'public_fit_as')]:
            if obj.get(key):
                median, worst = obj[key]
                print(f"  {source:6} {obj['inputs'][source]:4} positions"
                      f"    Residuals in arcsec   median {median:.2f}   max {worst:.2f}")
        for flag in obj.get('diagnostics', {}).get('review', []):
            print('  *', flag)


def status(root):
    if not (root/'current').exists():
        print('No active release.')
        return
    with closing(open_release(root/'current')[1]) as db:
        current = metadata(db)
    summary(current)
    with closing(ledger.database(root)) as db:
        print('Pending ledger changes', ledger.revision(db) - current['revision'])
    if (root/'recovery/release.sqlite').is_file():
        with closing(open_release(root/'recovery')[1]) as db:
            private = metadata(db)
        print('Private recovery', private['release'], coverage(private))
        if private['release'] == current['release']:
            return
    print('Refresh private recovery with ./spacecraft_admin.sh recover')


def fit(root, args):
    from . import orbit
    with closing(ledger.database(root)) as db:
        db.execute('BEGIN')
        objects, sites, files, gallery, revision = publication.inputs(db)
    anchor = datetime.fromisoformat(args.date).replace(tzinfo=timezone.utc).timestamp()/86400+2440587.5
    # Cover the entire UTC date 120 days ahead. The upper bound is exclusive.
    start, end = anchor-3, anchor+120+1
    if args.if_needed and (root/'last-build').is_file():
        version = (root/'last-build').read_text().strip()
        with closing(open_release(root/'releases'/version)[1]) as check:
            last = metadata(check)
            if (last['revision']==revision and last['start']==start and
                    last.get('table_end')==end and args.web==last['web']):
                print('Already built',version)
                return
    expected = objects[0]['provenance']['reference_data']['kernel_sha256']
    if ledger.digest(args.kernel.read_bytes()) != expected:
        raise ValueError('Wrong DE440s kernel')
    for obj in objects:
        latest = datetime.fromisoformat(obj['latest'].replace('Z','+00:00'))
        cutoff = latest.timestamp()/86400+2440587.5 + obj['validity_days']
        # The observation-based cutoff still governs private recovery and
        # flags long forecasts. Rebuilding the table never resets that clock.
        obj.update(start=start, end=end, expires=cutoff)
    bundle = orbit.build(objects,sites,start,end,args.kernel.resolve(),args.library.resolve())
    bundle['table_end'] = end
    for obj in bundle['objects']:
        obj['provenance']['dynamics'] = obj['dynamics']
    version = publication.write(root,bundle,files,gallery,revision,args.web)
    (root/'last-build.tmp').write_text(version+'\n')
    (root/'last-build.tmp').replace(root/'last-build')
    summary(bundle)
    if (root/'current').is_symlink():
        print('Current release', (root/'current').resolve().name)
    print('Active release unchanged. To publish this fit after review, run')
    print('./spacecraft_admin.sh promote', version)


def recover(root,args):
    """Roll forward only the approved trajectory for private image searches."""
    from . import orbit
    anchor = datetime.fromisoformat(args.date).replace(tzinfo=timezone.utc).timestamp()/86400+2440587.5
    start,end = anchor-2,anchor+5
    with closing(open_release(root/'current')[1]) as db:
        old = metadata(db)
    if ledger.digest(args.kernel.read_bytes())!=old['objects'][0]['provenance']['reference_data']['kernel_sha256']:
        raise ValueError('Wrong DE440s kernel')
    search = root/'recovery'
    search.mkdir(exist_ok=True)
    if (search/'release.sqlite').exists():
        with closing(open_release(search)[1]) as check:
            previous = metadata(check)
            if previous['release']==old['release'] and previous['start']==start:
                print('Private search table already current for', args.date, old['release'])
                return
    for obj in old['objects']:
        obj.update(active='prior' in obj['provenance'],records=[],propagate_only=True,
                   start=start,end=end)
    table = orbit.build(old['objects'],old['sites'],start,end,args.kernel.resolve(),args.library.resolve())
    table.update(table_end=end,release=old['release'])
    with tempfile.TemporaryDirectory(dir=search) as work:
        path = Path(work)/'release.sqlite'
        with closing(sqlite3.connect(path)) as out, out:
            publication.trajectory(out,table)
        os.replace(path,search/'release.sqlite')
    print('Private search table updated from',old['release'])


def publish(root, args):
    previous = (root/'current').resolve().name if (root/'current').is_symlink() else None
    publication.promote(root, args.version, args.command=='rollback')
    print('Active release', args.version)
    if previous:
        print('Previous release', previous)
    try:
        with (root/'promotions.log').open('a') as log:
            stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
            print(stamp, args.command, previous or '-', '->', args.version, file=log)
    except OSError as error:
        print('Could not record the release change:', error, file=sys.stderr)
    if args.recover:
        try:
            recover(root, args)
        except Exception as error:
            raise RuntimeError(f'Release {args.version} is active. Fix the error and retry '
                               f'./spacecraft_admin.sh recover. {error}') from error


def check_arc_change(db, code):
    """Check the actual remaining observations before committing a new cutoff."""
    objects, sites, _, _, _ = publication.inputs(db)
    target = next(obj for obj in objects if obj['cospar'] == code)
    if len(target['records']) < 2:
        raise ValueError('The new cutoff leaves fewer than two positions for '+code)
    if target.get('impulses_utc'):
        from . import orbit
        epoch = orbit.Time(target['dynamics']['epoch_tt'], format='isot', scale='tt')
        obs = orbit.Observations(target['records'], sites, epoch)
        try:
            orbit.impulse_times(target, obs, epoch)
        except ValueError as exc:
            raise ValueError(f'Clear or revise the assumed impulses for {code} first. {exc}') from exc


def import_report(root,args):
    from . import sources
    raw = args.path.read_bytes()
    sha = ledger.digest(raw)
    if sha != args.sha256:
        raise ValueError('Review the exact report bytes and supply their SHA256')
    with closing(ledger.database(root)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        targets = ledger.read(db,'targets')
        target = targets[args.target]
        if args.command=='report':
            rows = sources.report(raw,args.alias)
            # Approval applies to the documented report, not to arbitrary URLs.
            url = 'https://www.projectpluto.com/neocp2/mpecs/'+args.alias+'.htm'
            if not rows:
                raise ValueError('No optical astrometry')
            ledger.put_report(db,args.target,args.alias,url,sha,rows)
            ledger.save_bytes(root/'imports',raw,'htm')
            target['provenance']['identifications']['note'] = (
                'Reports were reviewed for consistency with this optical orbit. '
                'Station codes and links to the original reports appear below.')
        else:
            if args.target != '2019-040A':
                raise ValueError('Only Spektr-RG uses a Project Pluto optical H prior')
            h = sources.optical_state(raw)
            through = h['observations_through']
            if through<=target['provenance']['prior']['observations_through']:
                raise ValueError('Observation cutoff has not advanced')
            bootstrap.optical_seed(target,h,through)
            # A later optical solution already accounts for its earlier arc.
            if 'impulses_utc' in target:
                target['impulses_utc'] = [t for t in target['impulses_utc'] if t[:10] > through]
        ledger.update(db,'targets',targets)
        if args.command=='optical-state':
            check_arc_change(db,args.target)
            ledger.save_bytes(root/'imports',raw,'optical')


def main(argv=None):
    if 'GATEWAY_INTERFACE' in os.environ or 'REQUEST_METHOD' in os.environ:
        sys.exit('Not a CGI')
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',type=Path,required=True,help='Private persistent directory')
    commands = parser.add_subparsers(dest='command',required=True)
    commands.add_parser('status', help='Show the active fit and pending ledger changes')
    start = commands.add_parser('init',help='Import reviewed study from its data directory')
    start.add_argument('data',type=Path)
    build = commands.add_parser('fit',help='Build a new release without publishing it')
    build.add_argument('--web',action='store_true',help='Include page, images and MPC files')
    build.add_argument('--if-needed',action='store_true',help='Coalesce builds of unchanged inputs')
    commands.add_parser('review').add_argument('version')
    for command in ('promote','rollback'):
        switch = commands.add_parser(command)
        switch.add_argument('version')
        switch.add_argument('--recover', action='store_true', help='Refresh the private search table')
    recovery = commands.add_parser('recover',help='Propagate the approved orbit for private searches only')
    today = datetime.now(timezone.utc).date().isoformat()
    for action in (build, recovery):
        action.add_argument('--date', default=today, help='UTC YYYY-MM-DD (default today)')
        action.add_argument('--kernel', type=Path, help='Default STATE/bootstrap/de440s.bsp')
        action.add_argument('--library', type=Path, help='Default STATE/gravity.so')
    commands.add_parser('poll',help='Cache optical leads for review')
    for command in ('report','optical-state'):
        imp = commands.add_parser(command,help='Import an independently reviewed Project Pluto product')
        imp.add_argument('target',help='COSPAR ID')
        if command=='report':
            imp.add_argument('alias',help='Original report identifier')
        imp.add_argument('path',type=Path)
        imp.add_argument('sha256')
    control = commands.add_parser('policy',help='Set arc, assumed impulses or suspension for the next fit')
    control.add_argument('target')
    control.add_argument('--from-utc',type=date.fromisoformat)
    control.add_argument('--suspended',choices=('yes','no'))
    control.add_argument('--recovery-days', type=int,
                         help='Private search days after the nominal forecast, from 0 to 365')
    burns = control.add_mutually_exclusive_group()
    burns.add_argument('--impulse-utc', type=impulse_utc, action='append', metavar='UTC',
                       help='Replace the list of assumed impulse times. Repeat once per gap.')
    burns.add_argument('--clear-impulses', action='store_true', help='Return to a continuous fit')
    args = parser.parse_args(argv)
    root = args.state.resolve()
    if args.command in ('fit', 'recover', 'promote', 'rollback'):
        args.date = getattr(args, 'date', today)
        args.kernel = getattr(args, 'kernel', None) or root/'bootstrap/de440s.bsp'
        args.library = getattr(args, 'library', None) or root/'gravity.so'
    if args.command=='init':
        bootstrap.bootstrap(root,args.data)
        return
    if args.command=='review':
        return review(root,args.version)
    if args.command=='status':
        return status(root)
    with (root/'admin.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if args.command=='fit':
            fit(root,args)
        elif args.command=='recover':
            recover(root,args)
        elif args.command in ('promote','rollback'):
            publish(root,args)
        elif args.command=='poll':
            from . import sources
            sources.poll(root/'imports',datetime.now(timezone.utc).year)
        elif args.command=='policy':
            with closing(ledger.database(root)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                targets = ledger.read(db,'targets')
                target = targets[args.target]
                if args.impulse_utc:
                    if not target['active']:
                        parser.error('only active spacecraft support fitted impulses')
                    if args.impulse_utc != sorted(set(args.impulse_utc)):
                        parser.error('give distinct impulse times in increasing UTC order')
                    target['impulses_utc'] = args.impulse_utc
                if args.clear_impulses:
                    target.pop('impulses_utc', None)
                if args.from_utc:
                    target['fit_from_utc'] = args.from_utc.isoformat()
                    if 'impulses_utc' in target:
                        target['impulses_utc'] = [t for t in target['impulses_utc']
                                                  if t[:10] >= target['fit_from_utc']]
                if args.suspended:
                    target['suspended'] = args.suspended=='yes'
                if args.recovery_days is not None:
                    if not 0 <= args.recovery_days <= 365:
                        parser.error('private recovery days must be between 0 and 365')
                    target['recovery_days'] = args.recovery_days
                ledger.update(db,'targets',targets)
                if args.from_utc or args.impulse_utc:
                    check_arc_change(db,args.target)
        else:
            import_report(root,args)


if __name__=='__main__':
    try:
        main()
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
        sys.exit(f'Spacecraft administration failed: {error}')
