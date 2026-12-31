"""VaST pair capture and post-verdict UNMW ingestion, never a CGI."""
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

if __name__ == '__main__':
    if 'GATEWAY_INTERFACE' in os.environ or 'REQUEST_METHOD' in os.environ:
        sys.exit('Not a CGI')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spacecraft_service import ledger
from spacecraft_service.ephemeris import metadata, open_release, position


def locate(name):
    # The catalog is local to this VaST pass, even for a symlinked FITS.
    path = Path.cwd()/('wcs_'+Path(name).name.removeprefix('wcs_').removesuffix('.fz'))
    return {'path':str(path.resolve(strict=True)), 'catalog':str(path)+'.wcscat'}


def quality(frames):
    from astropy.io import fits
    from nmw_frame_quality_lib import read_bright_stars, frame_quality_metrics, frame_verdict

    def camera(frame):
        with fits.open(frame['path'], do_not_scale_image_data=True) as hdus:
            return next(h.header['TELESCOP'] for h in hdus if h.header.get('NAXIS') == 2)

    # The tilted Q2 detector can miss many stars seen by Q1 on a clear
    # night. Select by camera before inspecting any cloud metrics. Both
    # references still participate in the independent source veto.
    first, second = frames['references']
    detector = camera(frames['science'][0])
    if camera(frames['science'][1]) != detector:
        return False
    reference = second if camera(first) != detector and camera(second) == detector else first
    ref = read_bright_stars(reference['catalog'])
    for frame in frames['science']:
        metrics = frame_quality_metrics(read_bright_stars(frame['catalog']),ref)
        if metrics is None or frame_verdict(metrics)[0]:
            return False
    return True


class OutsideTable(LookupError):
    """Only a coverage miss permits a retry using the private search table."""


def _prediction(db, obj, jd):
    """Use the same orbit and private recovery bounds at each physical epoch."""
    if not db['start'] <= jd < db['table_end']:
        raise OutsideTable('No orbit table for these epochs. Refresh the private release.')
    nominal_end = obj.get('expires', obj['end'])
    if jd > nominal_end + obj['recovery_days']:
        return None
    recovery = bool(jd >= nominal_end or obj.get('suspended'))
    radius = obj['recovery_arcsec'] if recovery else obj['search_arcsec']
    p = position(db, jd, db['sites']['TTU'], db['objects'].index(obj))
    return dict(p, jd=jd, search_arcsec=radius, recovery=recovery)


def forecast(db, field, science):
    """Cheap field check first. Private recovery has its own time limits."""
    from astropy.io import fits
    from astropy.time import Time
    from astropy.wcs import WCS, NoConvergence
    from astropy.wcs.utils import proj_plane_pixel_scales
    import record_spektr_r as tracker

    images = []
    for frame in science:
        with fits.open(frame['path'],do_not_scale_image_data=True) as hdus:
            header = next(h.header for h in hdus if h.header.get('NAXIS')==2)
            seconds = float(header['EXPTIME'])
            nominal = Time(tracker.nominal_midpoint(header), scale='utc').jd
            wcs = WCS(header).celestial
            scale = min(proj_plane_pixel_scales(wcs))*3600
            if not (0 < seconds < 3600 and 4 < scale < 8):
                raise ValueError('Invalid TTU exposure or scale')
            images.append((nominal,wcs,seconds,scale,tracker.eligible(header)))
    if images[0][0] >= images[1][0]:
        raise ValueError('Discovery times out of order')
    print(field, 'QHY600 forecast timing', *('applied' if image[-1] else 'skipped' for image in images))
    for obj in db['objects']:
        predictions=[]
        for nominal,wcs,seconds,scale,correct in images:
            nx,ny = wcs.pixel_shape
            offset = tracker.correction_seconds((ny+1)/2) if correct else 0.
            p = _prediction(db, obj, nominal+offset/86400)
            if p is None:
                print(field,obj['name'],'outside private recovery interval')
                break
            sky = [[p['ra_deg'],p['dec_deg']]]
            # The inverse SIP iteration often diverges far outside the field.
            # Project onto the undistorted tangent plane first. A distant
            # spacecraft must never suppress another target in this field.
            x,y = wcs.wcs_world2pix(sky,0)[0]
            if not (-nx < x < 2*nx and -ny < y < 2*ny):
                break
            try:
                x,y = wcs.all_world2pix(sky,0)[0]
                if correct and 1 <= y+1 <= ny:
                    offset = tracker.correction_seconds(y+1)
                    p = _prediction(db, obj, nominal+offset/86400)
                    if p is None:
                        break
                    x,y = wcs.all_world2pix([[p['ra_deg'],p['dec_deg']]],0)[0]
            except NoConvergence:
                print(field,obj['name'],'cannot invert SIP at predicted position')
                break
            if p['speed_as_min']*seconds/60 > tracker.MAX_TRAIL_PX*scale:
                break
            pad = p['search_arcsec']/scale
            if not (-pad<=x<nx+pad and -pad<=y<ny+pad):
                break
            predictions.append(dict(p,nominal_jd=nominal))
        if len(predictions)==2:
            yield obj,predictions


def _inputs(run):
    # Stay on the VaST scratch filesystem so a normal pair does not require
    # copying four full-frame images to the private ledger or across disks.
    return Path.cwd()/('.spacecraft-'+run.name)


def capture(run, field, names):
    """Preserve the normal faint pass. No forecast or detection before OK."""
    frames = dict(field=field,references=list(map(locate,names[:2])),
                  science=list(map(locate,names[2:])))
    sources = frames['references'] + frames['science']
    stats = [os.stat(f['path']) for f in sources]
    if len({(s.st_dev, s.st_ino) for s in stats}) != 4:
        raise ValueError('Repeated exposure')
    inputs = _inputs(run)
    inputs.mkdir(mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=inputs))
    for i, frame in enumerate(sources):
        image = folder/f'{i}.fits'
        catalog = folder/f'{i}.wcscat'
        # VaST unlinks wcs_* between passes. Protect against an unexpected
        # in-place rewrite too, and copy catalogs which can be overwritten.
        try:
            os.link(frame['path'], image)
        except OSError:
            shutil.copyfile(frame['path'], image)
        shutil.copyfile(frame['catalog'], catalog)
        frame.update(path=str(image), catalog=str(catalog), mtime=image.stat().st_mtime_ns)
    (folder/'frames.json').write_text(ledger.text(frames), encoding='ascii')


def measure_field(run, current, frames):
    os.environ['OPENBLAS_NUM_THREADS']='1'
    sys.path.insert(0,str(Path.cwd()/'util'/'experimental'))
    for frame in frames['references']+frames['science']:
        if os.stat(frame['path']).st_mtime_ns != frame['mtime']:
            raise ValueError('Faint-pass image was modified before the verdict')
    # Keep the selected table open to reforecast at each measured detector row.
    with closing(open_release(current)[1]) as conn:
        db = metadata(conn)
        try:
            _measure_matches(run, frames, db)
        except OutsideTable:
            # The search table can extrapolate a reviewed solution through
            # conjunction, but an older fit may never override a new release.
            with closing(open_release(run.parent/'recovery')[1]) as extra:
                newer = metadata(extra)
                if newer['release']!=db['release']:
                    raise ValueError('Refresh the private search table after promotion')
                _measure_matches(run, frames, newer)


def _measure_matches(run, frames, db):
    field = frames['field']
    matches = list(forecast(db,field,frames['science']))
    if not matches:
        return
    if not quality(frames):
        print(field,'spacecraft measurements skipped by frame quality check')
        return
    from spacecraft_service import preview_stamps
    vast = Path.cwd()
    import record_spektr_r as tracker
    from spacecraft_service import measure
    gaia = Path(os.environ.get('UNMW_SPACECRAFT_GAIA') or vast/'lib/catalogs/gaia_dr2')
    calibration = Path(os.environ.get('UNMW_SPACECRAFT_CALIBRATION') or tracker.calibration_root())
    if not gaia.is_dir() or not calibration.is_dir():
        raise ValueError('Missing local Gaia or calibration directory')
    for target,predictions in matches:
        code = target['cospar']
        result = measure.detect(frames,target,predictions,gaia,calibration,vast,
                                predict=partial(_prediction, db, target))
        if result is None:
            continue
        entry,images = preview_stamps.make_preview(dict(result,id=code))
        stored = ledger.prepare(run,code,entry,images)
        temp = run/(stored['id']+'.tmp')
        temp.write_text(ledger.text(dict(target=code,pair=stored)),encoding='ascii')
        temp.replace(temp.with_suffix('.json'))
        print(field,code,'measured both exposures using',db['release'], 'QHY600 timing',
              *(f"+{f['timing']['offset_s']:.6f}s" if 'timing' in f else 'skipped'
                for f in stored['science']))


def finish(root, run, verdict):
    inputs = _inputs(run)
    if inputs.exists():
        try:
            if verdict=='ok':
                for path in sorted(inputs.glob('*/frames.json')):
                    measure_field(run, os.environ['UNMW_SPACECRAFT_RELEASE'],
                                  json.loads(path.read_bytes()))
        finally:
            shutil.rmtree(inputs)
    if verdict=='ok':
        with closing(ledger.database(root)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for path in sorted(run.glob('*.json')):
                data = json.loads(path.read_bytes())
                if ledger.ingest(root,db,data['target'],data['pair'],run):
                    print('Saved spacecraft pair',data['pair']['id'])
    # On a DB error preserve the complete spool so the operator can retry.
    # Rejected runs and fields without complete pairs leave no ledger entries.
    shutil.rmtree(run)


def main(args):
    root = Path(os.environ['UNMW_SPACECRAFT_STATE']).resolve(strict=True)
    run = Path(os.environ['UNMW_SPACECRAFT_RUN'])
    if (os.environ.get('UNMW_SPACECRAFT_MEASURE')!='yes' or run.is_symlink()
            or run.resolve(strict=True).parent!=root or not re.fullmatch(r'run\.[A-Za-z0-9]{8}',run.name)):
        raise ValueError('Invalid run directory or disabled')
    if len(args)==6 and args[0]=='--capture':
        capture(run,args[1],args[2:])
    elif len(args)==2 and args[0]=='--finish' and args[1] in ('ok','failed','error'):
        finish(root,run,args[1])
    else:
        raise ValueError('Expected --capture and field plus four frames, or --finish and run verdict')


if __name__=='__main__':
    try:
        main(sys.argv[1:])
    except Exception as exc:
        print(datetime.now(timezone.utc).isoformat(),'Spacecraft measurement failed:',exc,file=sys.stderr)
        sys.exit(1)
