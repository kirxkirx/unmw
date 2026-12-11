"""Source monitoring: measurement geometry in the ledger, per-source
publication filters (aperture limit, excluded cameras and fields) and the
--set-filter / --clear-filter command line."""
import os
import re

import pytest

import monitoring_update as mu
import nmw_forced_phot_lib as nfp
import nmw_monitoring_lib as nml

HEADER = '# image_basename JD mag err status camera\n'
ENTRY = {'source_id': 'SRC', 'name': 'SRC', 'ra': '01:00:00.00',
         'dec': '+10:00:00.0'}


def write_ledger(uploads, source_id, *lines):
    source_dir = nml.source_dir_path(str(uploads), source_id)
    os.makedirs(source_dir, exist_ok=True)
    with open(os.path.join(source_dir, nml.LEDGER_BASENAME), 'w') as fh:
        fh.write(HEADER + ''.join(line + '\n' for line in lines))
    return source_dir


def ledger_lines(uploads, source_id):
    path = os.path.join(nml.source_dir_path(str(uploads), source_id),
                        nml.LEDGER_BASENAME)
    with open(path) as fh:
        return [line.rstrip('\n') for line in fh]


def read_text(path):
    with open(path) as fh:
        return fh.read()


def published_basenames(source_dir, rows=None, **kwargs):
    if rows is None:
        rows, _ = nml.read_ledger(source_dir)
    det, lim, excl, _thr = nml.published_rows(source_dir, rows, **kwargs)
    return ([r['basename'] for r in det], [r['basename'] for r in lim],
            {r['basename']: r['reason'] for r in excl})


# ---------- geometry ----------

@pytest.mark.parametrize('value,positive,expected', [
    ('4.9', True, '4.9'), (4.9, True, '4.9'), (5.0, True, '5'),
    ('0', True, 'na'), ('-1.5', True, 'na'), ('-1.5', False, '-1.5'),
    (1234.56789, False, '1234.568'), ('nan', False, 'na'),
    ('inf', True, 'na'), ('1e999', True, 'na'), ('4.9;rm', True, 'na'),
    ('', True, 'na'), (None, True, 'na'), ('na', False, 'na'),
])
def test_geometry_text(value, positive, expected):
    assert nml.geometry_text(value, positive=positive) == expected


def test_ledger_reads_legacy_and_geometry_rows(tmp_path):
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_old.fits 2461000.4 12.1000 0.0300 detection C1',
        'wcs_fd_new.fits 2461000.5 12.2000 0.0300 detection C1 4.9 '
        '100.250 200.500',
        'wcs_fd_part.fits 2461000.6 12.3000 0.0300 detection C1 na 10.0 '
        '20.0',
        'wcs_fd_short.fits 2461000.7 12.4000 0.0300 detection C1 4.9')
    rows, keys = nml.read_ledger(source_dir)
    geometry = {r['basename']: nml.row_geometry(r) for r in rows}
    assert geometry == {'wcs_fd_old.fits': (None, None, None),
                        'wcs_fd_new.fits': (4.9, 100.25, 200.5),
                        'wcs_fd_part.fits': (None, 10.0, 20.0),
                        'wcs_fd_short.fits': (None, None, None)}
    assert len(keys) == 4


def test_ledger_writes_geometry_only_when_known(tmp_path):
    uploads = str(tmp_path)

    def row(basename, **geometry):
        values = {'basename': basename, 'jd': '2461000.5', 'mag': '12.0000',
                  'err': '0.0300', 'status': 'detection', 'camera': 'C1'}
        values.update(geometry)
        return values
    assert nml.append_ledger_rows(uploads, 'SRC', [
        row('a.fits', aperture=4.9, x=100.25, y=200.5),
        row('b.fits'),
        row('c.fits', aperture=None, x=10.0, y=20.0),
        row('d.fits', aperture='bogus', x='nan', y=None)]) == 4
    lines = ledger_lines(uploads, 'SRC')
    assert lines[0] == nml.LEDGER_HEADER
    assert lines[1:] == [
        'a.fits 2461000.5 12.0000 0.0300 detection C1 4.9 100.250 200.500',
        'b.fits 2461000.5 12.0000 0.0300 detection C1',
        'c.fits 2461000.5 12.0000 0.0300 detection C1 na 10.000 20.000',
        'd.fits 2461000.5 12.0000 0.0300 detection C1']


def test_run_error_replacement_replaces_the_whole_geometry(tmp_path):
    uploads = str(tmp_path)
    write_ledger(tmp_path, 'SRC',
                 'a.fits 2461000.5 12.5000 0.0500 run_error C1 6.0 1.0 2.0',
                 'b.fits 2461000.5 12.5000 0.0500 run_error C1 6.0 1.0 2.0')
    assert nml.append_ledger_rows(uploads, 'SRC', [
        {'basename': 'a.fits', 'jd': '2461000.5', 'mag': '12.4000',
         'err': '0.0400', 'status': 'detection', 'camera': 'C1',
         'aperture': '4.9', 'x': '3.000', 'y': '4.000'},
        {'basename': 'b.fits', 'jd': '2461000.5', 'mag': '12.4000',
         'err': '0.0400', 'status': 'detection', 'camera': 'C1'}],
        supersede_statuses=nml.SUPERSEDABLE_STATUSES) == 2
    assert ledger_lines(uploads, 'SRC')[1:] == [
        'a.fits 2461000.5 12.4000 0.0400 detection C1 4.9 3.000 4.000',
        'b.fits 2461000.5 12.4000 0.0400 detection C1']


def test_status_rewrites_keep_the_geometry(tmp_path):
    uploads = str(tmp_path)
    write_ledger(tmp_path, 'SRC',
                 'wcs_fd_X.fits 2461000.5 12.3000 0.0300 detection C1 4.9 '
                 '1.000 2.000')
    assert nml.rewrite_measurement_status(uploads, 'SRC', 'X.fits') == 1
    assert ledger_lines(uploads, 'SRC')[1] == \
        'wcs_fd_X.fits 2461000.5 12.3000 0.0300 manual C1 4.9 1.000 2.000'
    assert nml.rewrite_measurement_status(uploads, 'SRC', 'X.fits',
                                          restore=True) == 1
    assert ledger_lines(uploads, 'SRC')[1] == \
        'wcs_fd_X.fits 2461000.5 12.3000 0.0300 detection C1 4.9 1.000 ' \
        '2.000'


def _patch_ingest(monkeypatch, uploads):
    os.makedirs(nml.source_dir_path(uploads, 'SRC'), exist_ok=True)
    monkeypatch.setattr(mu, 'load_context',
                        lambda: (uploads, {}, uploads, None))
    monkeypatch.setattr(mu, 'list_entries_or_exit',
                        lambda: ('monitoring_list.txt', [ENTRY]))
    monkeypatch.setattr(mu, 'read_factory_text', lambda cfg: '')
    monkeypatch.setattr(nml, 'rebuild_source_products',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(nml, 'rebuild_central_index',
                        lambda *args, **kwargs: None)


def test_ingest_records_the_factory_geometry(tmp_path, monkeypatch):
    uploads = str(tmp_path)
    _patch_ingest(monkeypatch, uploads)
    raw = tmp_path / 'raw.txt'
    raw.write_text(
        'SRC wcs_fd_a.fits 2461000.5 12.5000 0.0500 detection C1 4.9 '
        '3292.406 575.554\n'
        'SRC wcs_fd_b.fits 2461000.5 12.6000 0.0500 detection C1\n'
        'SRC wcs_fd_c.fits 2461000.5 12.7000 0.0500 detection C1 na '
        '1.0 2.0\n'
        'SRC wcs_fd_d.fits 2461000.5 12.8000 0.0500 detection C1 x;y z w\n'
        'SRC wcs_fd_e.fits 2461000.5 99.0000 99.0000 edge C1\n')
    assert mu.mode_ingest(str(raw)) == 0
    assert ledger_lines(uploads, 'SRC')[1:] == [
        'wcs_fd_a.fits 2461000.5 12.5000 0.0500 detection C1 4.9 3292.406 '
        '575.554',
        'wcs_fd_b.fits 2461000.5 12.6000 0.0500 detection C1',
        'wcs_fd_c.fits 2461000.5 12.7000 0.0500 detection C1 na 1.0 2.0',
        'wcs_fd_d.fits 2461000.5 12.8000 0.0500 detection C1',
        'wcs_fd_e.fits 2461000.5 99.0000 99.0000 edge C1']


def test_rejected_ingest_keeps_the_measured_geometry(tmp_path, monkeypatch):
    uploads = str(tmp_path)
    _patch_ingest(monkeypatch, uploads)
    raw = tmp_path / 'raw.txt'
    raw.write_text('SRC wcs_fd_a.fits 2461000.5 12.5000 0.0500 detection C1 '
                   '4.9 10.0 20.0\n')
    assert mu.mode_ingest(str(raw), rejected=True) == 0
    assert ledger_lines(uploads, 'SRC')[1] == \
        'wcs_fd_a.fits 2461000.5 12.5000 0.0500 run_error C1 4.9 10.0 20.0'


def test_manual_measurement_records_the_geometry(tmp_path, monkeypatch):
    root = str(tmp_path / 'workdir')
    os.makedirs(nml.source_dir_path(root, 'SRC'))
    images = [os.path.join(root, 'img_A', 'wcs_fd_' + name)
              for name in ('on.fits', 'off.fits')]
    for image in images:
        os.makedirs(os.path.dirname(image), exist_ok=True)
        open(image, 'w').close()
    monkeypatch.setattr(mu, 'read_factory_text', lambda cfg: '')
    monkeypatch.setattr(nfp, 'camera_settings_for_path',
                        lambda text, path: 'C1')
    monkeypatch.setattr(nfp, 'derive_band', lambda text, path, default: 'V')
    monkeypatch.setattr(nfp, 'derive_sextractor_config',
                        lambda text, path: None)
    monkeypatch.setattr(nfp, 'get_jd_and_atel_date',
                        lambda vast_dir, path: ('2461000.5000', None))
    monkeypatch.setattr(mu, 'install_bad_region_list',
                        lambda *args, **kwargs: True)
    work_dir = str(tmp_path / 'work')

    def fake_setup(vast_dir, parent_dir, prefix=None):
        os.makedirs(work_dir, exist_ok=True)
        return work_dir

    def fake_solve(work, local_config_path, todo, workers, skip_log):
        return None, None, None, {p: p for p in todo}, None

    def fake_photometry(work, local_config_path, fits_path, compute_path, ra,
                        dec, band, **kwargs):
        if 'off' in fits_path:
            return {'jd': None, 'mag': '99.0000', 'err': '99.0000',
                    'status': 'edge', 'basename': os.path.basename(fits_path),
                    'aperture': None, 'x': None, 'y': None}
        return {'jd': '2461000.5', 'mag': '12.3456', 'err': '0.0210',
                'status': 'detection', 'basename': os.path.basename(fits_path),
                'aperture': 5.3, 'x': 1234.5678, 'y': 2345.25}
    monkeypatch.setattr(nfp, 'setup_vast_working_copy', fake_setup)
    monkeypatch.setattr(nfp, '_phase1_parallel_solve_plate', fake_solve)
    monkeypatch.setattr(nfp, 'run_forced_photometry_c', fake_photometry)
    assert mu.measure_images_for_source(
        {}, None, ENTRY, images, root,
        verdicts=nml.RunVerdictResolver(root)) == 2
    lines = sorted(ledger_lines(root, 'SRC')[1:])
    assert lines == [
        'wcs_fd_off.fits 2461000.5000 99.0000 99.0000 edge C1',
        'wcs_fd_on.fits 2461000.5 12.3456 0.0210 detection C1 5.3 '
        '1234.568 2345.250']


# ---------- publication filters ----------

def test_filters_roundtrip_and_header_only_file(tmp_path):
    source_dir = str(tmp_path)
    assert not nml.publication_filters_active(
        nml.read_publication_filters(source_dir))
    filters = nml.empty_publication_filters()
    filters[nml.FILTER_APERTURE_LIMIT] = 5.5
    filters[nml.FILTER_EXCLUDE_CAMERA].add('TTUQ2b1x1')
    filters[nml.FILTER_EXCLUDE_FIELD].update(['Cyg-07-Q1b1x1', 'Aql-01'])
    nml.write_publication_filters(source_dir, filters)
    text = read_text(os.path.join(source_dir,
                                  nml.PUBLICATION_FILTERS_BASENAME))
    assert text.startswith('#') and 'aperture_limit 5.5\n' in text
    assert nml.read_publication_filters(source_dir) == filters
    nml.write_publication_filters(source_dir,
                                  nml.empty_publication_filters())
    assert not nml.publication_filters_active(
        nml.read_publication_filters(source_dir))
    assert os.path.exists(os.path.join(source_dir,
                                       nml.PUBLICATION_FILTERS_BASENAME))


@pytest.mark.parametrize('line', [
    'aperture_limit', 'aperture_limit 0', 'aperture_limit -2',
    'aperture_limit nan', 'aperture_limit five', 'exclude_camera a/b',
    'exclude_field', 'exclude_camera A B', 'max_aperture 5',
])
def test_malformed_filters_are_refused(tmp_path, line):
    with open(tmp_path / nml.PUBLICATION_FILTERS_BASENAME, 'w') as fh:
        fh.write('# header\n' + line + '\n')
    with pytest.raises(nml.PublicationFiltersUnreadable):
        nml.read_publication_filters(str(tmp_path))


def test_a_second_aperture_limit_is_refused(tmp_path):
    with open(tmp_path / nml.PUBLICATION_FILTERS_BASENAME, 'w') as fh:
        fh.write('aperture_limit 5\naperture_limit 6\n')
    with pytest.raises(nml.PublicationFiltersUnreadable):
        nml.read_publication_filters(str(tmp_path))


def _filters(limit=None, cameras=(), fields=()):
    filters = nml.empty_publication_filters()
    filters[nml.FILTER_APERTURE_LIMIT] = limit
    filters[nml.FILTER_EXCLUDE_CAMERA].update(cameras)
    filters[nml.FILTER_EXCLUDE_FIELD].update(fields)
    return filters


def test_aperture_limit_rejects_larger_apertures_only(tmp_path):
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_F1-01_small.fits 2461000.1 12.0000 0.0300 detection C1 4.9 '
        '1 2',
        'wcs_fd_F1-01_equal.fits 2461001.1 12.0000 0.0300 detection C1 5.5 '
        '1 2',
        'wcs_fd_F1-01_large.fits 2461002.1 12.0000 0.0300 detection C1 5.6 '
        '1 2',
        'wcs_fd_F1-01_limit.fits 2461003.1 14.5000 99.0000 upperlimit C1 '
        '6.0 1 2',
        'wcs_fd_F1-01_old.fits 2461004.1 12.0000 0.0300 detection C1')
    det, lim, excl = published_basenames(source_dir,
                                         filters=_filters(limit=5.5))
    assert det == ['wcs_fd_F1-01_small.fits', 'wcs_fd_F1-01_equal.fits',
                   'wcs_fd_F1-01_old.fits']
    assert lim == []
    assert excl == {'wcs_fd_F1-01_large.fits': nml.REASON_APERTURE_TOO_LARGE,
                    'wcs_fd_F1-01_limit.fits': nml.REASON_APERTURE_TOO_LARGE}


def test_camera_and_field_exclusion_with_precedence(tmp_path):
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_Cyg-04-Q2b1x1_a.fits 2461000.1 12.0 0.03 detection TTUQ2b1x1 '
        '9.0 1 2',
        'wcs_fd_Cyg-07-Q1b1x1_b.fits 2461001.1 12.0 0.03 detection TTUQ1b1x1 '
        '9.0 1 2',
        'wcs_fd_Cyg-04-Q1b1x1_c.fits 2461002.1 12.0 0.03 detection TTUQ1b1x1 '
        '9.0 1 2',
        'wcs_fd_Cyg-04-Q1b1x1_d.fits 2461003.1 12.0 0.03 detection TTUQ1b1x1 '
        '4.0 1 2',
        'wcs_fd_Cyg-04-Q1b1x1_e.fits 2461004.1 99.0 99.0 bad_region '
        'TTUQ2b1x1')
    det, lim, excl = published_basenames(source_dir, filters=_filters(
        limit=5.0, cameras=['TTUQ2b1x1'], fields=['Cyg-07-Q1b1x1']))
    assert det == ['wcs_fd_Cyg-04-Q1b1x1_d.fits'] and lim == []
    assert excl == {
        'wcs_fd_Cyg-04-Q2b1x1_a.fits': nml.REASON_CAMERA_EXCLUDED,
        'wcs_fd_Cyg-07-Q1b1x1_b.fits': nml.REASON_FIELD_EXCLUDED,
        'wcs_fd_Cyg-04-Q1b1x1_c.fits': nml.REASON_APERTURE_TOO_LARGE,
        # a refusal keeps its own reason
        'wcs_fd_Cyg-04-Q1b1x1_e.fits': 'bad_ccd_region'}


def test_filtered_point_no_longer_spoils_its_visit(tmp_path):
    # two frames minutes apart disagree: without the limit the whole visit
    # is discarded; with it the contaminated frame goes and the other stays
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_F_a.fits 2461000.500 12.0000 0.0200 detection C1 4.8 1 2',
        'wcs_fd_F_b.fits 2461000.501 11.2000 0.0200 detection C1 7.5 1 2')
    det, _, excl = published_basenames(source_dir, filters=_filters())
    assert det == [] and set(excl.values()) == {nml.REASON_VISIT}
    det, _, excl = published_basenames(source_dir,
                                       filters=_filters(limit=6.0))
    assert det == ['wcs_fd_F_a.fits']
    assert excl == {'wcs_fd_F_b.fits': nml.REASON_APERTURE_TOO_LARGE}


def test_detection_threshold_is_still_applied_last(tmp_path):
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_F_a.fits 2461000.5 14.8000 0.0500 detection C1 4.8 1 2',
        'wcs_fd_F_b.fits 2461002.5 12.0000 0.0200 detection C1 4.8 1 2')
    nml.write_detection_threshold(source_dir, 14.0)
    rows, _ = nml.read_ledger(source_dir)
    det, lim, _excl, threshold = nml.published_rows(
        source_dir, rows, filters=_filters(limit=6.0))
    assert threshold == 14.0
    assert [r['basename'] for r in det] == ['wcs_fd_F_b.fits']
    assert [(r['basename'], r['status']) for r in lim] == [
        ('wcs_fd_F_a.fits', nml.STATUS_BELOW_THRESHOLD)]


def test_published_rows_reads_the_filters_file(tmp_path):
    source_dir = write_ledger(
        tmp_path, 'SRC',
        'wcs_fd_F_a.fits 2461000.5 12.0000 0.0200 detection CX 4.8 1 2')
    with open(os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('exclude_camera CX\n')
    det, _, excl = published_basenames(source_dir)
    assert det == [] and excl == {'wcs_fd_F_a.fits':
                                  nml.REASON_CAMERA_EXCLUDED}
    with open(os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('exclude_camera\n')
    with pytest.raises(nml.PublicationFiltersUnreadable):
        published_basenames(source_dir)


def test_products_stale_follows_the_filters_file(tmp_path):
    source_dir = str(tmp_path)
    aavso = os.path.join(source_dir, nml.AAVSO_BASENAME)
    filters_path = os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME)
    open(aavso, 'w').close()
    open(filters_path, 'w').close()
    os.utime(aavso, (1000, 1000))
    os.utime(filters_path, (2000, 2000))
    assert nml.products_stale(source_dir)
    os.utime(aavso, (3000, 3000))
    assert not nml.products_stale(source_dir)


# ---------- products ----------

def test_rebuild_applies_the_filters(tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F-Q1_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 1 2',
        'wcs_fd_F-Q1_b.fits 2461001.4 12.2000 0.0300 detection C1 7.0 1 2',
        'wcs_fd_F-Q2_c.fits 2461002.4 12.3000 0.0300 detection C2 4.8 1 2',
        'wcs_fd_F-Q1_d.fits 2461003.4 12.4000 0.0300 detection C1')
    nml.write_publication_filters(source_dir, _filters(limit=6.0,
                                                       cameras=['C2']))
    assert nml.rebuild_source_products(uploads, ENTRY, {}, '') is True
    lightcurve = read_text(os.path.join(source_dir, nml.LIGHTCURVE_BASENAME))
    assert ' 12.1000 ' in lightcurve and ' 12.4000 ' in lightcurve
    assert ' 12.2000 ' not in lightcurve and ' 12.3000 ' not in lightcurve
    excluded = read_text(os.path.join(source_dir,
                                      nml.EXCLUDED_MEASUREMENTS_BASENAME))
    assert 'aperture_too_large wcs_fd_F-Q1_b.fits' in excluded
    assert 'camera_excluded wcs_fd_F-Q2_c.fits' in excluded
    page = read_text(os.path.join(source_dir, 'index.html'))
    assert 'Publication filters of this source' in page
    assert 'aperture limit 6.0 pix' in page
    # the point measured before the aperture was recorded is counted
    assert '1 of the published points were measured before' in page
    assert re.search(r'C1 +4\.8 +<span id="img-wcs_fd_F-Q1_a\.fits">', page)


def test_unreadable_filters_leave_the_products_alone(tmp_path, monkeypatch,
                                                     capsys):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 1 2')
    assert nml.rebuild_source_products(uploads, ENTRY, {}, '') is True
    before = read_text(os.path.join(source_dir, nml.AAVSO_BASENAME))
    with open(os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('aperture_limit lots\n')
    write_ledger(uploads, 'SRC',
                 'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 '
                 '1 2',
                 'wcs_fd_F_b.fits 2461001.4 12.2000 0.0300 detection C1 9.9 '
                 '1 2')
    assert nml.rebuild_source_products(uploads, ENTRY, {}, '') is False
    assert read_text(os.path.join(source_dir, nml.AAVSO_BASENAME)) == before
    assert 'products NOT rebuilt' in capsys.readouterr().err
    # the central page lists the source without counting it
    nml.rebuild_central_index(uploads, [ENTRY], '', frozenset())
    page = read_text(os.path.join(nml.monitoring_root(uploads),
                                  'index.html'))
    assert '<td class="num">?</td><td class="num">?</td>' in page


def test_stale_full_range_plot_is_removed_when_nothing_is_published(
        tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 1 2')
    for name in (nml.FULL_PLOT_PNG_BASENAME, nml.FULL_PLOT_EPS_BASENAME):
        open(os.path.join(source_dir, name), 'w').close()
    nml.write_publication_filters(source_dir, _filters(cameras=['C1']))
    nml.rebuild_source_products(uploads, ENTRY, {}, '')
    assert not os.path.exists(os.path.join(source_dir,
                                           nml.FULL_PLOT_PNG_BASENAME))
    assert not os.path.exists(os.path.join(source_dir,
                                           nml.FULL_PLOT_EPS_BASENAME))
    page = read_text(os.path.join(source_dir, 'index.html'))
    assert 'Publication filters of this source' in page


# ---------- --set-filter / --clear-filter ----------

def _patch_filter_context(monkeypatch, uploads, entries):
    messages = []
    monkeypatch.setattr(mu, 'load_context',
                        lambda: (uploads, {}, uploads, None))
    monkeypatch.setattr(mu, 'list_entries_or_exit',
                        lambda: ('monitoring_list.txt', entries))
    monkeypatch.setattr(mu, 'read_factory_text', lambda cfg: '')
    monkeypatch.setattr(mu, 'log', messages.append)
    return messages


def test_set_and_clear_filters_rebuild_and_report(tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_Cyg-04-Q1b1x1_a.fits 2461000.4 12.1000 0.0300 detection '
        'TTUQ1b1x1 4.8 1 2',
        'wcs_fd_Cyg-04-Q2b1x1_b.fits 2461001.4 12.2000 0.0300 detection '
        'TTUQ2b1x1 6.2 1 2')
    nml.write_excluded_frames(uploads, {})
    messages = _patch_filter_context(monkeypatch, uploads, [ENTRY])
    nml.rebuild_source_products(uploads, ENTRY, {}, '')
    filters_path = os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME)

    assert mu.main(['mu', '--set-filter', 'SRC', 'aperture-limit',
                    '5.5']) == 0
    assert 'aperture_limit 5.5' in read_text(filters_path)
    assert any('withdrawn by this rebuild: JD 2461001.40000' in m
               for m in messages)
    del messages[:]
    assert mu.main(['mu', '--set-filter', 'SRC', 'exclude-camera',
                    'TTUQ1b1x1']) == 0
    assert any('withdrawn by this rebuild: JD 2461000.40000' in m
               for m in messages)
    # a camera that never measured the source is refused (typo guard)
    del messages[:]
    assert mu.main(['mu', '--set-filter', 'SRC', 'exclude-camera',
                    'TTUQ3b1x1']) == 1
    assert any('no measurement in the ledger' in m for m in messages)
    assert 'TTUQ3b1x1' not in read_text(filters_path)
    del messages[:]
    assert mu.main(['mu', '--clear-filter', 'SRC', 'exclude-camera',
                    'TTUQ1b1x1']) == 0
    assert any('NOW PUBLISHED' in m and '2461000.40000' in m
               for m in messages)
    assert mu.main(['mu', '--clear-filter', 'SRC', 'aperture-limit']) == 0
    # the header stays, so an interrupted clear is still detected as stale
    text = read_text(filters_path)
    assert text.startswith('#') and 'aperture_limit' not in \
        text.split('\n', 3)[-1]
    lightcurve = read_text(os.path.join(source_dir, nml.LIGHTCURVE_BASENAME))
    assert ' 12.1000 ' in lightcurve and ' 12.2000 ' in lightcurve
    # clearing a rule that is not set changes nothing but still rebuilds
    del messages[:]
    assert mu.main(['mu', '--clear-filter', 'SRC', 'exclude-field',
                    'Nope-01']) == 0
    assert any('was not excluded - nothing changed' in m for m in messages)


@pytest.mark.parametrize('argv', [
    ['--set-filter', 'SRC', 'aperture-limit'],
    ['--set-filter', 'SRC', 'exclude-camera'],
    ['--set-filter', 'SRC', 'aperture-limit', '5', 'extra'],
    ['--clear-filter', 'SRC', 'aperture-limit', '5'],
    ['--clear-filter', 'SRC', 'exclude-field'],
    ['--set-filter', 'SRC'],
])
def test_filter_command_line_usage_errors(argv, capsys):
    assert mu.main(['mu'] + argv) == 1
    assert 'usage: --set-filter' in capsys.readouterr().err


@pytest.mark.parametrize('kind,value', [
    ('aperture-limit', '0'), ('aperture-limit', 'big'),
    ('aperture-limit', 'nan'), ('exclude-camera', '../x'),
    ('max-aperture', '5'),
])
def test_invalid_filter_values_change_nothing(tmp_path, monkeypatch, kind,
                                             value):
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 1 2')
    _patch_filter_context(monkeypatch, uploads, [ENTRY])
    assert mu.mode_filter('SRC', kind, value) == 1
    assert not os.path.exists(os.path.join(
        source_dir, nml.PUBLICATION_FILTERS_BASENAME))


def test_filter_change_refused_on_a_broken_filters_file(tmp_path,
                                                        monkeypatch):
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 1 2')
    nml.write_excluded_frames(uploads, {})
    path = os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME)
    with open(path, 'w') as fh:
        fh.write('aperture_limit lots\n')
    messages = _patch_filter_context(monkeypatch, uploads, [ENTRY])
    assert mu.mode_filter('SRC', 'aperture-limit', '5') == 1
    assert read_text(path) == 'aperture_limit lots\n'
    assert any('fix or remove the file first' in m for m in messages)


# ---------- review fixes ----------

def test_limit_is_stored_exactly(tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 5.5 1 2',
        'wcs_fd_F_b.fits 2461001.4 12.2000 0.0300 detection C1 5.499999 1 2')
    nml.write_excluded_frames(uploads, {})
    _patch_filter_context(monkeypatch, uploads, [ENTRY])
    assert mu.main(['mu', '--set-filter', 'SRC', 'aperture-limit',
                    '5.499999']) == 0
    assert 'aperture_limit 5.499999\n' in read_text(os.path.join(
        source_dir, nml.PUBLICATION_FILTERS_BASENAME))
    det, _lim, excl = published_basenames(source_dir)
    assert det == ['wcs_fd_F_b.fits']
    assert excl == {'wcs_fd_F_a.fits': nml.REASON_APERTURE_TOO_LARGE}


def test_empty_filters_file_is_refused(tmp_path):
    for content in ('', '   \n\n'):
        with open(tmp_path / nml.PUBLICATION_FILTERS_BASENAME, 'w') as fh:
            fh.write(content)
        with pytest.raises(nml.PublicationFiltersUnreadable):
            nml.read_publication_filters(str(tmp_path))
    with open(tmp_path / nml.PUBLICATION_FILTERS_BASENAME, 'w') as fh:
        fh.write(nml.PUBLICATION_FILTERS_HEADER)
    assert not nml.publication_filters_active(
        nml.read_publication_filters(str(tmp_path)))


def _broken_filters(source_dir):
    with open(os.path.join(source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('aperture_limit lots\n')


def test_commands_fail_when_a_source_cannot_be_rebuilt(tmp_path,
                                                        monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    good = dict(ENTRY, source_id='GOOD', name='GOOD')
    write_ledger(uploads, 'GOOD',
                 'wcs_fd_F_x.fits 2461000.4 12.1000 0.0300 detection C1 4 1 2')
    bad_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_x.fits 2461000.4 12.3000 0.0300 detection C1 4 1 2')
    _broken_filters(bad_dir)
    nml.write_excluded_frames(uploads, {})
    messages = _patch_filter_context(monkeypatch, uploads, [good, ENTRY])
    assert mu.main(['mu', '--rebuild-pages']) == 1
    assert any('NOT rebuilt' in m and 'SRC' in m for m in messages)
    assert os.path.exists(os.path.join(nml.source_dir_path(uploads, 'GOOD'),
                                       nml.AAVSO_BASENAME))
    del messages[:]
    assert mu.main(['mu', '--set-detection-threshold', 'SRC', '13']) == 1
    assert any('could NOT be rebuilt' in m for m in messages)
    del messages[:]
    assert mu.main(['mu', '--exclude-measurement', 'F_x.fits']) == 1
    assert any('could not be rebuilt' in m and 'SRC' in m for m in messages)


def test_filter_change_is_reported_even_if_an_ingest_rebuilt_first(
        tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    write_ledger(uploads, 'SRC',
                 'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4.8 '
                 '1 2',
                 'wcs_fd_F_b.fits 2461001.4 12.2000 0.0300 detection C1 6.2 '
                 '1 2')
    nml.write_excluded_frames(uploads, {})
    messages = _patch_filter_context(monkeypatch, uploads, [ENTRY])
    nml.rebuild_source_products(uploads, ENTRY, {}, '')
    real_report = mu.rebuild_and_report

    def ingest_first(*args, **kwargs):
        # an ingest that took the source lock the moment the command
        # released it rebuilds the source with the new filters first
        nml.rebuild_source_products(uploads, ENTRY, {}, '')
        return real_report(*args, **kwargs)
    monkeypatch.setattr(mu, 'rebuild_and_report', ingest_first)
    assert mu.main(['mu', '--set-filter', 'SRC', 'aperture-limit',
                    '5.5']) == 0
    assert any('withdrawn by this rebuild: JD 2461001.40000' in m
               for m in messages)


# ---------- review round 2 ----------

def test_ingest_exits_1_when_a_source_cannot_be_rebuilt(tmp_path,
                                                        monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    good = dict(ENTRY, source_id='GOOD', name='GOOD')
    write_ledger(uploads, 'GOOD')
    _broken_filters(write_ledger(uploads, 'SRC'))
    nml.write_excluded_frames(uploads, {})
    messages = _patch_filter_context(monkeypatch, uploads, [good, ENTRY])
    raw = tmp_path / 'raw.txt'
    raw.write_text('SRC wcs_fd_F_a.fits 2461000.5 12.5 0.05 detection C1\n'
                   'GOOD wcs_fd_F_a.fits 2461000.5 13.5 0.05 detection C1\n')
    assert mu.mode_ingest(str(raw)) == 1
    # every row is still recorded, and the other source is published
    assert len(ledger_lines(uploads, 'SRC')) == 2
    assert os.path.exists(os.path.join(nml.source_dir_path(uploads, 'GOOD'),
                                       nml.AAVSO_BASENAME))
    assert any('could not be rebuilt' in m and 'SRC' in m for m in messages)


def test_sync_exclusions_exits_1_when_a_source_cannot_be_rebuilt(
        tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    uploads = str(tmp_path / 'uploads')
    source_dir = write_ledger(
        uploads, 'SRC',
        'wcs_fd_F_a.fits 2461000.4 12.1000 0.0300 detection C1 4 1 2')
    nml.write_excluded_frames(uploads, {})
    nml.rebuild_source_products(uploads, ENTRY, {}, '')
    _broken_filters(source_dir)
    aavso = os.path.join(source_dir, nml.AAVSO_BASENAME)
    os.utime(aavso, (1000, 1000))  # products older than their inputs
    messages = _patch_filter_context(monkeypatch, uploads, [ENTRY])
    assert mu.main(['mu', '--sync-exclusions']) == 1
    assert any('could not be rebuilt' in m for m in messages)


def test_cleared_threshold_keeps_a_header_only_file(tmp_path, capsys):
    source_dir = str(tmp_path)
    assert nml.write_detection_threshold(source_dir, 13.0) == \
        'threshold set to 13.00'
    assert nml.write_detection_threshold(source_dir, None) == \
        'threshold cleared'
    path = os.path.join(source_dir, nml.DETECTION_THRESHOLD_BASENAME)
    assert os.path.exists(path) and read_text(path).startswith('#')
    assert nml.read_detection_threshold(source_dir) is None
    assert 'unparseable' not in capsys.readouterr().err
    assert nml.write_detection_threshold(source_dir, None) == \
        'no threshold was set'
    # a cleared threshold newer than the products makes them stale
    aavso = os.path.join(source_dir, nml.AAVSO_BASENAME)
    open(aavso, 'w').close()
    os.utime(aavso, (1000, 1000))
    assert nml.products_stale(source_dir)


def test_clearing_replaces_a_malformed_threshold(tmp_path):
    source_dir = str(tmp_path)
    path = os.path.join(source_dir, nml.DETECTION_THRESHOLD_BASENAME)
    with open(path, 'w') as fh:
        fh.write('fourteen\n')
    assert nml.write_detection_threshold(source_dir, None) == \
        'threshold cleared'
    assert read_text(path).startswith('#')
    assert nml.write_detection_threshold(source_dir, None) == \
        'no threshold was set'


def test_undecodable_threshold_file_is_malformed_not_fatal(tmp_path):
    source_dir = str(tmp_path)
    path = os.path.join(source_dir, nml.DETECTION_THRESHOLD_BASENAME)
    with open(path, 'wb') as fh:
        fh.write(b'\xff\xfe13.0\n')
    assert nml.read_detection_threshold(source_dir) is None
    assert nml.write_detection_threshold(source_dir, None) == \
        'threshold cleared'
    assert read_text(path).startswith('#')
