"""The monitoring inspection CGI (monitoring_inspect.py), the frame lookup
it shares with the source pages (nmw_monitoring_lib.FrameLocator) and the
links on the source pages."""
import os
import re
import types

import pytest

import monitoring_inspect as mi
import nmw_monitoring_lib as nml

SOURCE = 'BL_Lac_-_blazar'
LIST_LINE = '22:02:43.29 +42:16:39.9 BL Lac - blazar\n'
NEW = 'wcs_fd_Cyg-07-Q2b1x1_2026-12-09_21-42-40_20.00sec_-4.90C_LIGHT_0165.fits'
OLD = 'wcs_fd_Cyg-07-Q1b1x1_2026-12-09_21-54-22_20.00sec_-4.90C_LIGHTs_0163.fits'
GONE = 'wcs_fd_Cyg-07-Q1b1x1_2026-12-09_21-55-35_20.00sec_-4.90C_LIGHTs_0164.fits'
BIG = 'wcs_fd_Cyg-04-Q1b1x1_2026-12-09_19-00-45_20.00sec_-4.90C_LIGHTs_0024.fits'
PNG = b'\x89PNG\r\n\x1a\nnot-really-a-png'


def touch(path, data=b'SIMPLE  =                    T'):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), 'wb') as fh:
        fh.write(data)
    return str(path)


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A registry with one source, an archive, a fake VaST and a CGI
    environment; rendering, dates and sky2xy are stubbed."""
    uploads = tmp_path / 'uploads'
    archive = tmp_path / 'archive'
    vast = tmp_path / 'vast'
    calib = tmp_path / 'calib'
    for path in (uploads, archive, vast, calib):
        path.mkdir()
    (calib / 'monitoring_list.txt').write_text(LIST_LINE)
    monkeypatch.setenv('NMW_CALIBRATION', str(calib))
    source_dir = nml.source_dir_path(str(uploads), SOURCE)
    os.makedirs(source_dir)
    with open(os.path.join(source_dir, nml.LEDGER_BASENAME), 'w') as fh:
        fh.write('# image_basename JD mag err status camera\n'
                 '{} 2461384.5000 13.0000 0.0300 detection TTUQ1b1x1 7.5 10.0 '
                 '20.0\n'
                 '{} 2461384.6547 12.8267 0.0292 detection TTUQ2b1x1 5.0 '
                 '3292.406 575.554\n'
                 '{} 2461384.6631 13.0556 0.0300 detection TTUQ1b1x1\n'
                 '{} 2461384.6640 13.0603 0.0300 detection TTUQ1b1x1\n'
                 .format(BIG, NEW, OLD, GONE))
    for name in (BIG, NEW, OLD):
        touch(archive / name)
    config = {'IMAGE_DATA_ROOT': str(uploads), 'IMAGE_ARCHIVE_DIR': str(archive),
              'VAST_REFERENCE_COPY': str(vast),
              'URL_OF_DATA_PROCESSING_ROOT': 'http://127.0.0.1/unmw/uploads',
              'IMAGE_ARCHIVE_URL': ''}
    monkeypatch.setattr(mi, '__file__', str(tmp_path / 'monitoring_inspect.py'))
    monkeypatch.setattr(mi, 'read_config_vars',
                        lambda *names: {n: config.get(n, '') for n in names})
    monkeypatch.setattr(nml, '_FRAME_LOCATORS', {})
    monkeypatch.setenv('REQUEST_METHOD', 'GET')
    monkeypatch.setenv('GATEWAY_INTERFACE', 'CGI/1.1')
    monkeypatch.setenv('SCRIPT_NAME', '/cgi-bin/unmw/monitoring_inspect.py')
    renders = []

    def fake_zoomin(fits_path, x, y, out_dir, vast_dir, thumb_pixels,
                    zoomin_pixels, suffix='zoomin',
                    aperture_circle_diameter=None):
        renders.append(dict(path=fits_path, x=x, y=y,
                            aperture=aperture_circle_diameter,
                            half_width=zoomin_pixels))
        with open(os.path.join(out_dir, 'z.png'), 'wb') as fh:
            fh.write(PNG)
        return 'z.png'
    monkeypatch.setattr(mi.ncl, 'make_zoomin_thumbnail', fake_zoomin)
    monkeypatch.setattr(nml, 'jd_to_atel_date',
                        lambda vast_dir, jd, work_dir=None: 'D' + str(jd))
    sky2xy = []

    def fake_sky2xy(vast_dir, path, ra, dec):
        sky2xy.append((os.path.basename(path), ra, dec))
        return (111.5, 222.25)
    monkeypatch.setattr(nml, 'sky2xy_on_image', fake_sky2xy)
    monkeypatch.chdir(tmp_path)
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setattr(mi.tempfile, 'tempdir', str(scratch))
    return types.SimpleNamespace(root=tmp_path, uploads=uploads,
                                 archive=archive, source_dir=source_dir,
                                 config=config, renders=renders,
                                 sky2xy=sky2xy, scratch=scratch)


def run(monkeypatch, capsys, query):
    monkeypatch.setenv('QUERY_STRING', query)
    mi.main()
    # every request leaves its private scratch directories behind it
    assert os.listdir(mi.tempfile.tempdir) == []
    return capsys.readouterr().out


def query(image, source=SOURCE):
    return 'source={}&image={}'.format(source, image)


# ---------- requests ----------

@pytest.mark.parametrize('qs', [
    '', 'source=' + SOURCE, 'image=' + NEW,
    query(NEW) + '&image=' + OLD, query(NEW) + '&extra=1',
    query(NEW, source='..'), query(NEW, source='.'),
    query(NEW, source='.hidden'), query('../../etc/passwd'),
    query('x/' + NEW), query('notes.txt'), query(NEW) + '&' + 'x' * 3000,
    query('<script>.fits'),
])
def test_bad_requests_are_refused(site, monkeypatch, capsys, qs):
    out = run(monkeypatch, capsys, qs)
    assert 'Status: 400' in out
    assert '<script>' not in out
    assert site.renders == []


def test_post_is_refused(site, monkeypatch, capsys):
    monkeypatch.setenv('REQUEST_METHOD', 'POST')
    out = run(monkeypatch, capsys, query(NEW))
    assert 'Status: 405' in out


def test_unknown_source_and_image(site, monkeypatch, capsys):
    out = run(monkeypatch, capsys, query(NEW, source='Unknown_Source'))
    assert 'Status: 404' in out
    out = run(monkeypatch, capsys, query('wcs_fd_never_measured.fits'))
    assert 'Status: 404' in out
    assert site.renders == []


def test_source_directory_symlinked_out_of_the_registry_is_refused(
        site, monkeypatch, capsys):
    elsewhere = site.root / 'elsewhere'
    elsewhere.mkdir()
    (elsewhere / nml.LEDGER_BASENAME).write_text(
        NEW + ' 2461384.6547 12.8 0.03 detection C1 5.0 1 2\n')
    os.symlink(str(elsewhere), os.path.join(
        nml.monitoring_root(str(site.uploads)), 'Linked'))
    out = run(monkeypatch, capsys, query(NEW, source='Linked'))
    assert 'Status: 404' in out and site.renders == []


# ---------- pages ----------

def test_measurement_with_recorded_geometry(site, monkeypatch, capsys):
    out = run(monkeypatch, capsys, query(NEW))
    assert out.startswith('Content-Type: text/html')
    assert 'data:image/png;base64,' in out
    assert site.renders == [dict(path=str(site.archive / NEW), x=3292.406,
                                 y=575.554, aperture=5.0, half_width=40)]
    assert 'The red circle is the photometric aperture: 5.0 pixels' in out
    assert 'published as a detection' in out
    assert '<dd>5.0 pixels</dd>' in out
    back = ('http://127.0.0.1/unmw/uploads/monitoring/{}/index.html#{}'
            .format(SOURCE, nml.image_anchor(NEW)))
    assert 'href="{}"'.format(back) in out
    # the previous measurement is linked, the next one (OLD) too
    assert 'Previous measurement (D2461384.5000)' in out
    assert ('href="/cgi-bin/unmw/monitoring_inspect.py?source={}&amp;image={}"'
            .format(SOURCE, OLD)) in out
    assert site.sky2xy == []


def test_legacy_measurement_is_placed_with_the_current_coordinates(
        site, monkeypatch, capsys):
    out = run(monkeypatch, capsys, query(OLD))
    assert site.sky2xy == [(OLD, '22:02:43.29', '+42:16:39.9')]
    assert site.renders[0]['aperture'] is None
    assert (site.renders[0]['x'], site.renders[0]['y']) == (111.5, 222.25)
    assert 'made before its position on the image was recorded' in out
    assert 'from the current coordinates of the source' in out
    assert '<dd>not recorded</dd>' in out
    # GONE is not on disk: no "next" link to it
    assert 'image=' + GONE not in out


def test_missing_frame_is_reported_without_an_image(site, monkeypatch,
                                                    capsys):
    out = run(monkeypatch, capsys, query(GONE))
    assert 'Status:' not in out.split('\n\n', 1)[0]
    assert 'no longer on disk' in out
    assert 'data:image/png' not in out and site.renders == []


def test_fpacked_legacy_frame_is_not_rendered(site, monkeypatch, capsys):
    os.remove(str(site.archive / OLD))
    touch(site.archive / (OLD + '.fz'))
    out = run(monkeypatch, capsys, query(OLD))
    assert site.sky2xy == [] and site.renders == []
    assert 'cannot be determined' in out


def test_filters_are_reflected_in_the_verdict(site, monkeypatch, capsys):
    with open(os.path.join(site.source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('aperture_limit 6\n')
    out = run(monkeypatch, capsys, query(BIG))
    assert 'excluded from the lightcurve, reason aperture_too_large' in out
    assert '7.5 pixels (larger than the aperture limit of the source, ' \
        '6.0 pix)' in out
    out = run(monkeypatch, capsys, query(NEW))
    assert '(within the aperture limit of the source, 6.0 pix)' in out
    out = run(monkeypatch, capsys, query(OLD))
    assert 'the aperture limit of the source (6.0 pix) could not be checked' \
        in out


def test_unreadable_filters_or_exclusions_still_show_the_image(
        site, monkeypatch, capsys):
    with open(os.path.join(site.source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('aperture_limit lots\n')
    out = run(monkeypatch, capsys, query(NEW))
    assert 'On the lightcurve</dt><dd>unknown:' in out
    assert 'data:image/png;base64,' in out
    os.remove(os.path.join(site.source_dir, nml.PUBLICATION_FILTERS_BASENAME))
    with open(nml.excluded_frames_path(str(site.uploads)), 'w') as fh:
        fh.write('no header\n')
    out = run(monkeypatch, capsys, query(NEW))
    assert 'On the lightcurve</dt><dd>unknown:' in out


def test_busy_server_does_no_work(site, monkeypatch, capsys):
    monkeypatch.setattr(mi.ncl, 'acquire_concurrency_slot',
                        lambda **kwargs: None)

    def no_lookup(*args, **kwargs):
        raise AssertionError('looked up a frame without a slot')
    monkeypatch.setattr(nml.FrameLocator, 'locate', no_lookup)
    out = run(monkeypatch, capsys, query(NEW))
    assert 'Status: 503' in out and 'reload the page' in out
    assert site.renders == [] and site.sky2xy == []


def test_head_request_does_no_work(site, monkeypatch, capsys):
    monkeypatch.setenv('REQUEST_METHOD', 'HEAD')

    def no_lookup(*args, **kwargs):
        raise AssertionError('looked up a frame for a HEAD request')
    monkeypatch.setattr(nml.FrameLocator, 'locate', no_lookup)
    out = run(monkeypatch, capsys, query(NEW))
    assert out == 'Content-Type: text/html; charset=utf-8\n\n'
    out = run(monkeypatch, capsys, query('wcs_fd_never_measured.fits'))
    assert 'Status: 404' in out


def test_render_failure_is_reported(site, monkeypatch, capsys):
    monkeypatch.setattr(mi.ncl, 'make_zoomin_thumbnail',
                        lambda *args, **kwargs: None)
    out = run(monkeypatch, capsys, query(NEW))
    assert 'The image could not be rendered.' in out


def test_frame_found_in_its_upload_directory_through_the_verdict_list(
        site, monkeypatch, capsys):
    os.remove(str(site.archive / NEW))
    img_dir = 'img_2026-12-09_CI_Cyg-07-Q2b1x1_214336_TTUQ2b1x1_3102539_fFj2zKzp'
    results = 'results_20261209_214429_' + img_dir[len('img_'):]
    with open(os.path.join(str(site.uploads), nml.RUN_VERDICTS_BASENAME),
              'w') as fh:
        fh.write('1796874548 ok {} {}\n'.format(results, NEW[len('wcs_fd_'):]))
    # the upload directory has since been sorted into good_wcs_fd_images
    frame = touch(site.uploads / 'good_wcs_fd_images' / img_dir / NEW)
    out = run(monkeypatch, capsys, query(NEW))
    assert os.path.samefile(site.renders[0]['path'], frame)
    assert 'download the FITS' in out


def test_symlinked_frame_escaping_its_upload_tree_is_not_used(
        site, monkeypatch, capsys):
    os.remove(str(site.archive / NEW))
    img_dir = 'img_2026-12-09_CI_Cyg-07-Q2b1x1_214336_TTUQ2b1x1_3102539_fFj2zKzp'
    results = 'results_20261209_214429_' + img_dir[len('img_'):]
    with open(os.path.join(str(site.uploads), nml.RUN_VERDICTS_BASENAME),
              'w') as fh:
        fh.write('1796874548 ok {} {}\n'.format(results, NEW[len('wcs_fd_'):]))
    outside = touch(site.root / 'private' / NEW)
    os.makedirs(str(site.uploads / img_dir))
    os.symlink(outside, str(site.uploads / img_dir / NEW))
    out = run(monkeypatch, capsys, query(NEW))
    assert site.renders == [] and 'no longer on disk' in out


# ---------- frame lookup and the source page links ----------

def test_frame_locator_prefers_uncompressed_archive_copies(tmp_path):
    archive = tmp_path / 'archive'
    plain = touch(archive / 'sub' / 'wcs_fd_A.fits')
    touch(archive / 'wcs_fd_A.fits.fz')
    touch(archive / 'bad' / 'wcs_fd_B.fits')
    packed = touch(archive / 'wcs_fd_C.fits.fz')
    locator = nml.FrameLocator(str(tmp_path / 'uploads'), str(archive))
    # the frame's name in the archive is tried first, then the whole archive
    assert locator.locate('wcs_fd_A.fits.fz') == \
        str(archive / 'wcs_fd_A.fits.fz')
    assert locator.locate('wcs_fd_A.fits', plain_only=True) == plain
    assert locator.locate('wcs_fd_B.fits') is None
    assert locator.locate('wcs_fd_C.fits') == packed
    # a legacy row needs an uncompressed copy (sky2xy); a recorded one not
    assert locator.inspectable_path({'basename': 'wcs_fd_A.fits'}) == plain
    assert locator.inspectable_path({'basename': 'wcs_fd_C.fits'}) is None
    assert locator.inspectable_path({'basename': 'wcs_fd_C.fits',
                                     'x': '1.0', 'y': '2.0'}) == packed


def test_frame_locator_rereads_its_indexes_after_a_while(tmp_path):
    archive = tmp_path / 'archive'
    archive.mkdir()
    now = [1000.0]
    locator = nml.FrameLocator(str(tmp_path / 'uploads'), str(archive),
                               clock=lambda: now[0])
    assert locator.locate('wcs_fd_A.fits') is None
    path = touch(archive / 'wcs_fd_A.fits')
    assert locator.locate('wcs_fd_A.fits') is None
    now[0] += nml.FRAME_INDEX_MAX_AGE_SECONDS + 1
    assert locator.locate('wcs_fd_A.fits') == path


def test_source_page_links_only_the_frames_that_can_be_shown(
        site, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(site.root / 'mpl'))
    entry = {'source_id': SOURCE, 'name': 'BL Lac - blazar',
             'ra': '22:02:43.29', 'dec': '+42:16:39.9'}
    cfg = dict(site.config)
    cfg['VAST_REFERENCE_COPY'] = ''
    assert nml.rebuild_source_products(str(site.uploads), entry, cfg, '')
    page = open(os.path.join(site.source_dir, 'index.html')).read()
    linked = re.findall(r'<a id="img-[^"]+" href="([^"]+)">([^<]+)</a>', page)
    assert sorted(name for _url, name in linked) == sorted([BIG, NEW, OLD])
    assert '<span id="{}">{}</span>'.format(nml.image_anchor(GONE), GONE) \
        in page
    for url, name in linked:
        assert url == ('/cgi-bin/unmw/monitoring_inspect.py?source={}&amp;'
                       'image={}'.format(SOURCE, name))
    assert 'A name without a link: the image is no longer on disk' in page
    # custom URL, and links turned off
    cfg['MONITORING_INSPECT_URL'] = 'https://example.org/cgi/inspect.py'
    nml.rebuild_source_products(str(site.uploads), entry, cfg, '')
    page = open(os.path.join(site.source_dir, 'index.html')).read()
    assert 'href="https://example.org/cgi/inspect.py?source=' in page
    cfg['MONITORING_INSPECT_URL'] = 'no'
    nml.rebuild_source_products(str(site.uploads), entry, cfg, '')
    page = open(os.path.join(site.source_dir, 'index.html')).read()
    assert 'monitoring_inspect.py' not in page and '<a id="img-' not in page


def test_page_links_survive_a_failing_lookup(site, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise OSError('disk gone')
    monkeypatch.setattr(nml.FrameLocator, 'locate', broken)
    rows, _ = nml.read_ledger(site.source_dir)
    assert nml.inspection_links(str(site.uploads), site.config, SOURCE,
                                rows) == {}
    assert 'image names not linked' in capsys.readouterr().err


def test_image_anchors_are_unique_and_need_no_escaping():
    plus, underscore = 'wcs_fd_A+B=(C)_1.fits', 'wcs_fd_A_B_(C)_1.fits'
    assert nml.image_anchor(plus) != nml.image_anchor(underscore)
    assert nml.image_anchor(plus) == 'img-' + plus
    assert nml.image_anchor_fragment(plus) == 'img-' + plus
    assert nml.image_anchor_fragment('a"b<c.fits') == 'img-a%22b%3Cc.fits'


# ---------- review fixes ----------

def test_missing_exclusion_list_falls_back_like_the_products(
        site, monkeypatch, capsys):
    # before the list exists, a manual row in ANY ledger excludes the frame
    other = nml.source_dir_path(str(site.uploads), 'OTHER')
    os.makedirs(other)
    with open(os.path.join(other, nml.LEDGER_BASENAME), 'w') as fh:
        fh.write('# h\n{} 2461384.6547 11.0 0.03 manual C2\n'.format(NEW))
    assert not os.path.exists(nml.excluded_frames_path(str(site.uploads)))
    out = run(monkeypatch, capsys, query(NEW))
    assert 'excluded from the lightcurve, reason manual_exclusion' in out


def test_verdict_errors_do_not_reveal_server_paths(site, monkeypatch,
                                                   capsys):
    with open(os.path.join(site.source_dir, nml.PUBLICATION_FILTERS_BASENAME),
              'w') as fh:
        fh.write('aperture_limit lots\n')
    monkeypatch.setenv('QUERY_STRING', query(NEW))
    mi.main()
    captured = capsys.readouterr()
    assert 'the publication settings of this source cannot be read' in \
        captured.out
    assert str(site.root) not in captured.out
    # the reason goes to the server's error log
    assert nml.PUBLICATION_FILTERS_BASENAME in captured.err


def test_stale_and_frozen_sources_are_noted(site, monkeypatch, capsys):
    aavso = os.path.join(site.source_dir, nml.AAVSO_BASENAME)
    with open(aavso, 'w') as fh:
        fh.write('#TYPE=EXTENDED\n')
    os.utime(aavso, (1000, 1000))
    out = run(monkeypatch, capsys, query(NEW))
    assert 'the source page is being updated' in out
    with open(os.path.join(str(site.root), 'calib', 'monitoring_list.txt'),
              'w') as fh:
        fh.write('01:00:00.00 +10:00:00.0 Someone Else\n')
    out = run(monkeypatch, capsys, query(NEW))
    assert 'no longer in the monitoring list' in out


def test_aperture_drawn_only_at_a_recorded_centre(site, monkeypatch, capsys):
    with open(os.path.join(site.source_dir, nml.LEDGER_BASENAME), 'a') as fh:
        fh.write('{} 2461384.7000 13.1 0.03 detection TTUQ1b1x1 5.2 na na\n'
                 .format('wcs_fd_Cyg-07-Q1b1x1_2026-12-09_22-00-00_1.fits'))
    touch(site.archive / 'wcs_fd_Cyg-07-Q1b1x1_2026-12-09_22-00-00_1.fits')
    out = run(monkeypatch, capsys,
              query('wcs_fd_Cyg-07-Q1b1x1_2026-12-09_22-00-00_1.fits'))
    assert site.renders[-1]['aperture'] is None
    assert (site.renders[-1]['x'], site.renders[-1]['y']) == (111.5, 222.25)
    assert 'red circle' not in out
    assert '<dd>5.2 pixels</dd>' in out


def test_zoomin_widens_for_a_large_aperture(site, monkeypatch, capsys):
    run(monkeypatch, capsys, query(BIG))
    assert site.renders[-1]['half_width'] == 40
    assert mi.zoomin_half_width(65.2) == 66
    assert mi.zoomin_half_width(900.0) == mi.ZOOMIN_MAX_HALF_WIDTH_PIX
    assert mi.zoomin_half_width(None) == mi.ZOOMIN_HALF_WIDTH_PIX


def test_archive_symlink_escaping_the_archive_is_not_used(tmp_path):
    archive = tmp_path / 'archive'
    secret = touch(tmp_path / 'private' / 'wcs_fd_S.fits')
    archive.mkdir()
    os.symlink(secret, str(archive / 'wcs_fd_S.fits'))
    # a mount-point directory symlink inside the trusted trees is fine
    mounted = tmp_path / 'disk2' / 'good_wcs_fd_images'
    img_dir = 'img_2026-01-01_CI_Field-01_000000_C1_1_abcdefgh'
    frame = touch(mounted / img_dir / 'wcs_fd_M.fits')
    escaping = touch(tmp_path / 'private' / 'wcs_fd_E.fits')
    os.symlink(escaping, str(mounted / img_dir / 'wcs_fd_E.fits'))
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    os.symlink(str(mounted), str(uploads / 'good_wcs_fd_images'))
    with open(str(uploads / nml.RUN_VERDICTS_BASENAME), 'w') as fh:
        fh.write('1 ok results_20260101_000000_{} M.fits\n'
                 '1 ok results_20260101_000000_{} E.fits\n'.format(
                     img_dir[len('img_'):], img_dir[len('img_'):]))
    locator = nml.FrameLocator(str(uploads), str(archive))
    assert locator.locate('wcs_fd_S.fits') is None
    found = locator.locate('wcs_fd_M.fits')
    assert found is not None and os.path.samefile(found, frame)
    # a FITS symlink inside the mounted tree pointing out of it is refused
    assert locator.locate('wcs_fd_E.fits') is None


def test_dangling_plain_copy_does_not_hide_a_packed_one(tmp_path):
    archive = tmp_path / 'archive'
    archive.mkdir()
    os.symlink(str(tmp_path / 'gone.fits'), str(archive / 'wcs_fd_D.fits'))
    packed = touch(archive / 'wcs_fd_D.fits.fz')
    assert nml.FrameLocator(str(tmp_path), str(archive)).locate(
        'wcs_fd_D.fits') == packed


def test_relative_archive_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    frame = touch(tmp_path / 'archive' / 'sub' / 'wcs_fd_R.fits')
    found = nml.FrameLocator('uploads', 'archive').locate('wcs_fd_R.fits')
    assert found is not None and os.path.samefile(found, frame)


def test_newest_run_of_a_frame_is_tried_first(tmp_path):
    uploads = tmp_path / 'uploads'
    old = touch(uploads / 'img_OLD' / 'wcs_fd_N.fits')
    new = touch(uploads / 'img_NEW' / 'wcs_fd_N.fits')
    with open(str(uploads / nml.RUN_VERDICTS_BASENAME), 'w') as fh:
        # appended out of time order
        fh.write('200 ok results_20260101_000200_NEW N.fits\n'
                 '100 ok results_20260101_000100_OLD N.fits\n')
    found = nml.FrameLocator(str(uploads)).locate('wcs_fd_N.fits')
    assert os.path.samefile(found, new) and not os.path.samefile(found, old)


def test_a_frame_named_in_the_archive_needs_no_archive_walk(tmp_path,
                                                            monkeypatch):
    frame = touch(tmp_path / 'archive' / 'wcs_fd_W.fits')

    def no_walk(*args, **kwargs):
        raise AssertionError('walked the archive')
    monkeypatch.setattr(nml.os, 'walk', no_walk)
    locator = nml.FrameLocator(str(tmp_path / 'uploads'),
                               str(tmp_path / 'archive'))
    assert locator.locate('wcs_fd_W.fits') == frame



# ---------- review round 2 ----------

def test_remembered_frame_is_checked_again(tmp_path):
    archive = tmp_path / 'archive'
    plain = touch(archive / 'wcs_fd_G.fits')
    packed = touch(archive / 'wcs_fd_G.fits.fz')
    locator = nml.FrameLocator(str(tmp_path / 'uploads'), str(archive))
    assert locator.locate('wcs_fd_G.fits') == plain
    os.remove(plain)
    assert locator.locate('wcs_fd_G.fits') == packed
    os.remove(packed)
    assert locator.locate('wcs_fd_G.fits') is None


def test_refused_copy_does_not_hide_a_valid_one(tmp_path):
    uploads = tmp_path / 'uploads'
    quarantine = tmp_path / 'quarantine'
    img_dir = 'img_2026-01-01_CI_Field-01_000000_C1_1_abcdefgh'
    outside = touch(tmp_path / 'private' / 'wcs_fd_Q.fits')
    os.makedirs(str(uploads / img_dir))
    os.symlink(outside, str(uploads / img_dir / 'wcs_fd_Q.fits'))
    good = touch(quarantine / img_dir / 'wcs_fd_Q.fits')
    with open(str(uploads / nml.RUN_VERDICTS_BASENAME), 'w') as fh:
        fh.write('1 ok results_20260101_000000_{} Q.fits\n'.format(
            img_dir[len('img_'):]))
    found = nml.FrameLocator(str(uploads), '', str(quarantine)).locate(
        'wcs_fd_Q.fits')
    assert found is not None and os.path.samefile(found, good)


def test_download_link_only_for_really_served_files(site, monkeypatch,
                                                    capsys):
    site.config['IMAGE_ARCHIVE_URL'] = 'http://127.0.0.1/archive'
    out = run(monkeypatch, capsys, query(NEW))
    assert 'href="http://127.0.0.1/archive/{}"'.format(NEW) in out
    # an archive entry that is really a quarantine frame gets no public link
    quarantine = site.root / 'quarantine'
    target = touch(quarantine / 'img_2026-12-09_CI_x' / NEW)
    os.remove(str(site.archive / NEW))
    os.symlink(target, str(site.archive / NEW))
    site.config['IMAGE_QUARANTINE_DIR'] = str(quarantine)
    monkeypatch.setattr(nml, '_FRAME_LOCATORS', {})
    out = run(monkeypatch, capsys, query(NEW))
    assert 'data:image/png;base64,' in out
    assert 'download the FITS' not in out


def test_relative_archive_root_keeps_its_download_link(site, monkeypatch,
                                                       capsys):
    site.config['IMAGE_ARCHIVE_DIR'] = 'archive'
    site.config['IMAGE_ARCHIVE_URL'] = 'http://127.0.0.1/archive'
    out = run(monkeypatch, capsys, query(NEW))
    assert 'href="http://127.0.0.1/archive/{}"'.format(NEW) in out


def test_request_budget_skips_the_optional_work(site, monkeypatch, capsys):
    monkeypatch.setattr(mi, 'REQUEST_BUDGET_SECONDS', -1)
    dates = []
    monkeypatch.setattr(nml, 'jd_to_atel_date',
                        lambda vast_dir, jd, work_dir=None: dates.append(jd))
    out = run(monkeypatch, capsys, query(NEW))
    assert 'took too long' in out and site.renders == []
    assert 'Previous measurement' not in out and 'Next measurement' not in out
    assert dates == []
    assert 'published as a detection' in out


# ---------- review round 3 ----------

def test_sorted_frame_linking_into_another_upload_is_not_used(tmp_path):
    uploads = tmp_path / 'uploads'
    quarantine = tmp_path / 'quarantine'
    img_dir = 'img_2026-01-01_CI_Field-01_000000_C1_1_abcdefgh'
    other = touch(uploads / 'img_2026-01-02_CI_Field-01_000000_C1_2_zzzzzzzz' /
                  'wcs_fd_L.fits')
    os.makedirs(str(uploads / 'good_wcs_fd_images' / img_dir))
    os.symlink(other, str(uploads / 'good_wcs_fd_images' / img_dir /
                          'wcs_fd_L.fits'))
    good = touch(quarantine / img_dir / 'wcs_fd_L.fits')
    with open(str(uploads / nml.RUN_VERDICTS_BASENAME), 'w') as fh:
        fh.write('1 ok results_20260101_000000_{} L.fits\n'.format(
            img_dir[len('img_'):]))
    found = nml.FrameLocator(str(uploads), '', str(quarantine)).locate(
        'wcs_fd_L.fits')
    assert found is not None and os.path.samefile(found, good)


def test_quarantine_frames_never_get_a_download_link(site, monkeypatch,
                                                     capsys):
    # a quarantine tree inside the uploads tree is still not published
    quarantine = site.uploads / 'quarantine'
    img_dir = 'img_2026-12-09_CI_Cyg-07-Q2b1x1_214336_TTUQ2b1x1_3102539_x'
    touch(quarantine / img_dir / NEW)
    os.remove(str(site.archive / NEW))
    with open(os.path.join(str(site.uploads), nml.RUN_VERDICTS_BASENAME),
              'w') as fh:
        fh.write('1 ok results_20261209_214429_{} {}\n'.format(
            img_dir[len('img_'):], NEW[len('wcs_fd_'):]))
    site.config['IMAGE_QUARANTINE_DIR'] = str(quarantine)
    out = run(monkeypatch, capsys, query(NEW))
    assert 'data:image/png;base64,' in out
    assert 'download the FITS' not in out


def test_no_lookup_after_the_budget(site, monkeypatch, capsys):
    monkeypatch.setattr(mi, 'REQUEST_BUDGET_SECONDS', -1)

    def no_lookup(*args, **kwargs):
        raise AssertionError('looked up a frame after the deadline')
    monkeypatch.setattr(nml.FrameLocator, 'locate', no_lookup)
    out = run(monkeypatch, capsys, query(OLD))
    assert 'took too long' in out and site.sky2xy == []


# ---------- review round 4 ----------

def _sorted_frame_site(tmp_path):
    uploads = tmp_path / 'uploads'
    quarantine = tmp_path / 'quarantine'
    img_dir = 'img_2026-01-01_CI_Field-01_000000_C1_1_abcdefgh'
    with open(str(touch(uploads / nml.RUN_VERDICTS_BASENAME, b'')), 'w') as fh:
        fh.write('1 ok results_20260101_000000_{} K.fits\n'.format(
            img_dir[len('img_'):]))
    return uploads, quarantine, img_dir


def test_sorted_link_into_another_configured_tree_is_refused(tmp_path):
    uploads, quarantine, img_dir = _sorted_frame_site(tmp_path)
    elsewhere = touch(quarantine / 'img_2026-01-05_CI_Other_1' /
                      'wcs_fd_K.fits')
    os.makedirs(str(uploads / 'good_wcs_fd_images' / img_dir))
    os.symlink(elsewhere, str(uploads / 'good_wcs_fd_images' / img_dir /
                              'wcs_fd_K.fits'))
    assert nml.FrameLocator(str(uploads), '', str(quarantine)).locate(
        'wcs_fd_K.fits') is None


def test_remembered_sorted_frame_replaced_by_a_link_is_dropped(tmp_path):
    uploads, quarantine, img_dir = _sorted_frame_site(tmp_path)
    frame = touch(uploads / 'good_wcs_fd_images' / img_dir / 'wcs_fd_K.fits')
    other = touch(uploads / 'img_2026-01-02_CI_Field-01_2' / 'wcs_fd_K.fits')
    locator = nml.FrameLocator(str(uploads), '', str(quarantine))
    assert os.path.samefile(locator.locate('wcs_fd_K.fits'), frame)
    os.remove(frame)
    os.symlink(other, frame)
    assert locator.locate('wcs_fd_K.fits') is None


def test_path_inside_the_quarantine_gets_no_link_even_if_it_leads_out(
        site, monkeypatch, capsys):
    quarantine = site.uploads / 'quarantine'
    img_dir = 'img_2026-12-09_CI_Cyg-07-Q2b1x1_214336_TTUQ2b1x1_3102539_x'
    served = touch(site.uploads / 'good_wcs_fd_images' / 'img_2026-12-09_y' /
                   NEW)
    os.makedirs(str(quarantine / img_dir))
    os.symlink(served, str(quarantine / img_dir / NEW))
    site.config['IMAGE_QUARANTINE_DIR'] = str(quarantine)
    path = str(quarantine / img_dir / NEW)
    assert mi._fits_download_url(path, site.config, str(site.uploads)) == ''
