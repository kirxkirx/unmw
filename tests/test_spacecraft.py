"""UNMW integration tests with private temporary releases and no network."""
from contextlib import closing
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlencode

import pytest

from spacecraft_service import ledger, manage, publication, worker
from spacecraft_service.ephemeris import metadata, open_release, position, query

HERE = Path(__file__).resolve().parents[1]
TARGET = '2011-037A'
START = 2461402.5
WEBP = base64.b64decode('UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAdQlapUpf+BiOh/AAA=')


def pair(i=0):
    def frame(k):
        t = 2*i+k
        day = 28 if k < 2 else 11
        utc = f'2026-12-{day}T00:{t//60:02d}:{t%60:02d}.000Z'
        f = dict(utc=utc,src=str(k),camera='Q1',marks=[[.49,.5],[.51,.5]])
        if k<2:
            epoch = '2026 12 '+f'{28+t/86400:.6f}'
            first = '2011-037A     V'+epoch+'01 02 03.004+05 06 07.08         14.0 GV     247'
            second = '2011-037A     v'+epoch+'1 258.041610 +33.748280   994                247'
            f.update(mpc=first+'\r\n'+second,snr=10,mag=14.)
        return f
    return dict(science=[frame(0),frame(1)],references=[frame(2),frame(3)],
                camera='Q1',field='Test-01',side=49,scale=5.9)


def stage(folder, item):
    images = {str(k):WEBP for k in range(4)}
    p = ledger.prepare(folder,TARGET,item,images)
    (folder/(p['id']+'.json')).write_text(ledger.text(dict(target=TARGET,pair=p)))


@pytest.fixture
def state(tmp_path):
    root = tmp_path/'private'
    ledger.initialize(root)
    target = dict(cospar=TARGET,name='Spektr-R',norad=37755,active=False,fit_from_utc='2026-11-01',
                  recovery_days=60,search_arcsec=45,recovery_arcsec=300,validity_days=5,
                  dynamics=dict(epoch_tt='2026-12-21T00:00:00', pressure_parameter='fitted',
                                solar_pressure_area_mass_m2_kg=.017, kernel='JPL DE440s'),
                  provenance=dict(seed=dict(source='Test data',role='test',url='https://example.org/')))
    with closing(ledger.database(root)) as db, db:
        ledger.update(db,'targets',{TARGET:target})
        ledger.update(db,'sites',{'500':[0,0,0], 'TTU':[-1100.165637,-5194.418872,3523.817152]})
    return root


def build(state, web=True):
    with closing(ledger.database(state)) as db:
        obj,sites,files,gallery,rev=publication.inputs(db)
    t = obj[0]
    del t['records']
    t.update(start=START,end=START+1,state=[400000,0,0,0,0,0,.017])
    samples = [[1,0,0,0,1,0,0,0,1,400000,0,0,0,0,0]]*487
    db = dict(objects=obj,sites=sites,version=1,pad=3,start=START,table_end=START+1,step=180,samples=samples)
    return publication.write(state,db,files,gallery,rev,web)


def test_pair_transactions(state):
    for verdict in ['failed','error','ok','ok']:
        run = state/'run.11111111'
        run.mkdir()
        stage(run,pair())
        worker.finish(state,run,verdict)
        assert not run.exists()
        with closing(ledger.database(state)) as db:
            assert db.execute('SELECT count(*) FROM pairs').fetchone()[0]==int(verdict=='ok')
            assert ledger.revision(db)==2+int(verdict=='ok')
    v = build(state,False)
    publication.promote(state,v)
    with closing(open_release(state/'current')[1]) as checkpoint:
        assert checkpoint.execute('SELECT count(*) FROM images').fetchone()[0]==0
        db=metadata(checkpoint)
        assert position(db,START,db['sites']['500'],0)['ra']=='00:00:00.000'
        assert 0.7 < position(db,START,db['sites']['TTU'],0)['ra_deg'] < 0.8
    corrected=pair()
    corrected['science'][0]['snr']=20
    run.mkdir()
    stage(run,corrected)
    worker.finish(state,run,'ok')
    with closing(ledger.database(state)) as db:
        assert db.execute('SELECT count(*) FROM pairs').fetchone()[0]==1
        assert ledger.revision(db)==4
    with pytest.raises(ValueError,match='changed'):
        publication.promote(state,v)
    assert (state/'current').resolve().name==v


def test_corrected_pair_keeps_nominal_identity_and_publishes_physical_utc(state):
    # Reprocess a historical pair at 20 and 21 s with a one-second offset.
    legacy = pair(10)
    corrected = pair(10)
    corrected['science'] = [pair(10)['science'][1], pair(11)['science'][0]]
    for i, frame in enumerate(corrected['science']):
        frame['timing'] = dict(nominal_utc=legacy['science'][i]['utc'], exposure_s=20.,
                               start_utc=f'2026-12-28T00:00:1{i}.0000000',
                               detector_y=3429.794117647, offset_s=1.)
        frame['trail'] = dict(endpoints_xy=[[x, frame['timing']['detector_y']] for x in (200,216)],
                              duration_s=20., extra_cov_as2=[[2.,0.],[0.,0.]])
    images = {str(k):WEBP for k in range(4)}
    old = ledger.prepare(state, TARGET, legacy, images)
    new = ledger.prepare(state, TARGET, corrected, images)
    assert new['id'] == old['id']
    with closing(ledger.database(state)) as db, db:
        assert ledger.ingest(state, db, TARGET, old, state)
        assert ledger.ingest(state, db, TARGET, new, state)
        assert not ledger.ingest(state, db, TARGET, new, state)
        assert not ledger.ingest(state, db, TARGET, old, state)
        assert db.execute('SELECT first,second FROM pairs').fetchall() == [
            tuple(f['utc'] for f in old['science'])]
        other = pair(11)
        other['science'][0] = legacy['science'][1]
        with pytest.raises(ValueError, match='already used'):
            ledger.ingest(state, db, TARGET, ledger.prepare(state, TARGET, other, images), state)
        objects, _, _, _, _ = publication.inputs(db)
        assert objects[0]['records'][0][1] == new['science'][0]['mpc'][:80]
        assert objects[0]['trail_errors'][new['science'][0]['mpc'][:80]] == [[2.,0.],[0.,0.]]
    version = build(state)
    with closing(open_release(state/'releases'/version)[1]) as db:
        body = db.execute('SELECT pair FROM gallery').fetchone()[0]
        assert 'timing' not in body and 'nominal_utc' not in body and 'trail' not in body
        assert json.loads(body)['science'][0]['utc'] == new['science'][0]['utc']
    corrected['science'][0]['timing']['nominal_utc'] = corrected['science'][0]['utc']
    with pytest.raises(ValueError, match='timing'):
        ledger.prepare(state, TARGET, corrected, images)


@pytest.mark.parametrize('verdict', ['failed', 'error', 'ok'])
def test_only_ok_searches_original_faint_pass(state, tmp_path, monkeypatch, verdict):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('UNMW_SPACECRAFT_RELEASE', str(state/'current'))
    run = state/'run.12345678'
    run.mkdir()
    names = ['ref1.fits','ref2.fits','new1.fits','new2.fits']
    for name in names:
        Path('wcs_'+name).write_text(name)
        Path('wcs_'+name+'.wcscat').write_text('normal '+name)

    seen = []
    def search(run_dir, release, frames):
        assert run_dir == run and release == str(state/'current')
        for frame,name in zip(frames['references']+frames['science'], names):
            assert Path(frame['path']).read_text() == name
            assert Path(frame['catalog']).read_text() == 'normal '+name
        seen.append(frames['field'])
    monkeypatch.setattr(worker, 'measure_field', search)
    worker.capture(run, 'Test-01', names)
    assert not seen and not list(run.iterdir())
    for name in names:
        Path('wcs_'+name).unlink()
        Path('wcs_'+name+'.wcscat').write_text('a later pass')
    worker.finish(state,run,verdict)
    assert seen == (['Test-01'] if verdict=='ok' else [])
    assert not run.exists() and not worker._inputs(run).exists()


def test_ledger_checks_both_individual_and_joint_signals(state):
    p = pair()
    first, second = p['science']
    first['snr'], second['snr'] = 3.49999, 8.
    with pytest.raises(ValueError, match='photometry'):
        stage(state,p)
    first['snr'] = second['snr'] = 3.5
    with pytest.raises(ValueError, match='combined'):
        stage(state,p)
    second['snr'] = 3.6
    stage(state,p)


def test_incomplete_pairs_and_damaged_images(state):
    p=pair()
    p['science'].pop()
    with pytest.raises(ValueError):
        stage(state,p)
    p=pair()
    p['science'][0]['utc']=p['science'][1]['utc']
    with pytest.raises(ValueError):
        stage(state,p)
    run = state/'run.11111111'
    run.mkdir()
    stage(run,pair())
    (run/(ledger.digest(WEBP)+'.webp')).write_bytes(b'damage')
    with pytest.raises(ValueError):
        worker.finish(state,run,'ok')
    assert run.exists()


def test_site_and_impulse_policy(state):
    run = state/'run.11111111'
    run.mkdir()
    stage(run,pair())
    worker.finish(state,run,'ok')
    policy = ['--state', str(state), 'policy', TARGET]
    with pytest.raises(SystemExit):
        manage.main(policy+['--impulse-utc','2026-12-08'])
    with closing(ledger.database(state)) as db, db:
        objects = ledger.read(db,'targets')
        objects[TARGET]['active'] = True
        ledger.update(db,'targets',objects)
    with pytest.raises(ValueError, match='splits'):
        manage.main(policy+['--impulse-utc','2026-12-28T00:00:01'])
    with pytest.raises(ValueError, match='No observations'):
        manage.main(policy+['--from-utc','2026-12-29'])
    with closing(ledger.database(state)) as db:
        assert 'impulses_utc' not in ledger.read(db,'targets')[TARGET]
        assert ledger.read(db,'targets')[TARGET]['fit_from_utc'] == '2026-11-01'
    manage.main(policy+['--clear-impulses'])
    with closing(ledger.database(state)) as db, db:
        assert 'impulses_utc' not in publication.inputs(db)[0][0]
        sites = ledger.read(db,'sites')
        sites['TTU'] = [-1335.631302,-5208.514177,3420.805352]  # V36
        ledger.update(db,'sites',sites)
        with pytest.raises(ValueError, match='roving location'):
            publication.inputs(db)


def public(state,count):
    run=state/'run.11111111'
    run.mkdir()
    for i in range(count):
        stage(run,pair(i))
    worker.finish(state,run,'ok')
    version=build(state)
    publication.promote(state,version)
    return version


def test_admin_from_fresh_shell(state, tmp_path):
    checkout = tmp_path/'test checkout'
    checkout.mkdir()
    script = checkout/'spacecraft_admin.sh'
    shutil.copy2(HERE/'spacecraft_admin.sh', script)
    (checkout/'spacecraft_service').symlink_to(HERE/'spacecraft_service')
    config = checkout/'local_config.sh'
    config.write_text(f'UNMW_SPACECRAFT_STATE="{state}"\nUNMW_SPACECRAFT_PYTHON="{sys.executable}"\n')

    def run(*args, **env):
        return subprocess.run(['bash', script, *args], cwd=tmp_path, text=True,
                              env=dict(PATH=os.environ['PATH'], PYTHONDONTWRITEBYTECODE='1', **env),
                              capture_output=True, timeout=15)

    assert run('status', REQUEST_METHOD='GET').returncode != 0
    assert 'No active release' in run('status').stdout
    old = public(state, 1)
    output = run('status').stdout
    assert old in output and 'Pending ledger changes 0' in output
    assert 'Spektr-R' in output and './spacecraft_admin.sh recover' in output
    assert json.loads(run('review',old).stdout)[0]['name']=='Spektr-R'
    candidate = build(state)
    (state/'last-build').write_text(candidate+'\n')
    assert run('promote').returncode != 0
    assert (state/'current').resolve().name == old
    with closing(ledger.database(state)) as db, db:
        ledger.update(db,'targets',ledger.read(db,'targets'))
    assert 'Pending ledger changes 1' in run('status').stdout
    stale = run('promote',candidate)
    assert stale.returncode != 0 and 'Ledger changed during review' in stale.stderr
    assert (state/'current').resolve().name == old
    # This test tree has no integration kernel. Failure to refresh the
    # private table must not conceal a successful switch of the public one.
    fresh = build(state)
    result = run('promote',fresh)
    assert result.returncode != 0 and f'Release {fresh} is active' in result.stderr
    assert 'retry ./spacecraft_admin.sh recover' in result.stderr
    assert (state/'current').resolve().name == fresh
    assert f'Previous release {old}' in result.stdout
    assert (state/'promotions.log').read_text().splitlines()[0].endswith(f'promote {old} -> {fresh}')


def test_forecast_outlives_private_search(state):
    public(state,1)
    with closing(open_release(state/'current')[1]) as conn:
        db = metadata(conn)
        obj = db['objects'][0]
        cutoff = START + .25
        obj.update(expires=cutoff, recovery_days=.25)
        dates = [START, cutoff, START+.75]
        result = query(db, dict(site=['TTU'], jd=list(map(str,dates))))
        rows = [e['targets'][0] for e in result['epochs']]
        assert [r['recovery'] for r in rows] == [False, True, True]
        assert all(r['status']=='warning_only' and r['nominal_end']==cutoff for r in rows)
        assert worker._prediction(db,obj,START)['search_arcsec']==45
        assert worker._prediction(db,obj,cutoff)['search_arcsec']==300
        assert worker._prediction(db,obj,START+.75) is None
        assert 'Spektr-R' in query(db, dict(site=['TTU'], jd=[str(START+.75)], format=['text']))
        obj['suspended'] = True
        row = query(db, dict(site=['TTU'], jd=[str(cutoff)]))['epochs'][0]['targets'][0]
        assert row['status']=='suspended' and 'ra' not in row


def test_constant_page_size(state):
    # Measure actual UTF-8 bytes including scripts and data, not just HTML tags.
    sizes=[]
    for count in [1,500]:
        v=public(state,count)
        with closing(open_release(state/'current')[1]) as db:
            page=db.execute("SELECT value FROM meta WHERE key='page'").fetchone()[0]
            assert 'data:image/' not in page
            assert 'provisional' not in page.lower()
            assert 'Selected distant spacecraft' in page
            assert str(state) not in page
            sizes.append(len(page.encode()))
            assert db.execute('SELECT count(*) FROM gallery').fetchone()[0]==count
            assert db.execute('SELECT count(*) FROM images').fetchone()[0]==1
            assert db.execute('SELECT count(*) FROM files').fetchone()[0]==1
            assert v in page
    assert sizes[1]<sizes[0]+2048
    assert sizes[1]<150000


def test_cgi_access_and_release_pinning(state,tmp_path):
    version=public(state,2)
    cgi=tmp_path/'cgi'
    cgi.mkdir()
    for f in ['spacecraft.py','nmw_coord_lib.py']:
        shutil.copy(HERE/f,cgi)
    def config(api,web):
        (cgi/'local_config.sh').write_text(
            f'UNMW_SPACECRAFT_API={api}\nUNMW_SPACECRAFT_WEB={web}\n'
            f'UNMW_SPACECRAFT_RELEASE="{state}/current"\n')
    def request(params='',status=200):
        env=dict(os.environ,REQUEST_METHOD='GET',GATEWAY_INTERFACE='CGI/1.1',
                 QUERY_STRING=params,PYTHONPATH=str(HERE))
        proc=subprocess.run([sys.executable,'-B',str(cgi/'spacecraft.py')],env=env,
                            cwd=cgi,capture_output=True,check=True,timeout=12)
        headers,body=proc.stdout.split(b'\r\n\r\n',1)
        assert headers.startswith(f'Status: {status} '.encode()),(headers,proc.stderr)
        return body
    request('',503)
    config('no','yes')
    request('sources=1',503)
    img='preview='+hashlib.sha256(WEBP).hexdigest()+'.webp&release='+version
    data='file=Spektr-R-TTU.mpc&release='+version
    entry=urlencode(dict(pair=TARGET,index=0,release=version))
    config('yes','no')
    for q in ['',img,data,entry]:
        request(q,404)
    request('sources',400)  # Nonempty queries still require name=value.
    assert TARGET in json.loads(request('sources=1'))['sources']
    query=f'site=TTU&jd={START}&jd={START+1}'
    result=json.loads(request(query))
    assert [e['targets'][0]['status'] for e in result['epochs']]==['warning_only','outside_validity']
    for q in ['site=247&jd=2461402.5','site=TTU&jd=nan','site=TTU&jd=2461402&jd=2461403&format=text']:
        request(q,400)
    config('yes','yes')
    assert b'Selected distant spacecraft' in request()
    assert request(img)==WEBP
    assert len(request(data).splitlines())==8
    assert json.loads(request(entry))['pair']['science'][0]['src']=='?'+img
    request('preview='+ledger.digest(WEBP)+'.webp',404)
    request('file=bogus.mpc',404)
    old=(state/'current').resolve()
    public(state,3)
    for q in [img,data,entry]:
        request(q,409)
    assert (old/'images'/(ledger.digest(WEBP)+'.webp')).read_bytes()==WEBP
    publication.promote(state,version,rollback=True)
    assert request(img)==WEBP
