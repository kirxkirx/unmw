#!/usr/bin/env python3
"""CGI: inspect one measurement of a monitored source on its image.

The source pages of the source monitoring (uploads/monitoring/<source_id>/
index.html, see source_monitoring_design.md) link the image name of every
measurement whose frame is still on disk to

  /cgi-bin/unmw/monitoring_inspect.py?source=<source_id>&image=<image name>

This page shows a zoom-in of the frame with the photometric aperture drawn
at the measured position, the measurement and why it is published or
excluded (the publication pipeline of the source page, the publication
filters included), links to the previous and the next measurement of the
source whose image can be shown, and a link back to the measurement's row
on the source page.

Read-only towards the monitoring registry: only an image named in the
ledger of the requested source is looked up, the frame is found the way
the source pages find it (nmw_monitoring_lib.FrameLocator), and the zoom-in
is rendered into a private temporary directory and inlined in the page.
"""

import base64
import math
import os
import shutil
import stat
import sys
import tempfile
import time
import urllib.parse

import nmw_coord_lib as ncl
import nmw_monitoring_lib as nml
from nmw_coord_lib import html_escape, read_config_vars

MAX_QUERY_LENGTH = 2048
MAX_CONCURRENT = 2                  # requests at work at a time (own slots)
ZOOMIN_HALF_WIDTH_PIX = 40          # the zoom-in covers 2N x 2N frame pixels
ZOOMIN_MAX_HALF_WIDTH_PIX = 200     # ... widened to fit a large aperture
ZOOMIN_PNG_PIXELS = 480             # size of the inlined PNG
NEIGHBOUR_LOOKUPS = 25              # frames tried for previous / next
REQUEST_BUDGET_SECONDS = 45         # no step starts after this; one that
                                    # started keeps its tool timeout (30 s)
DEFAULT_UPLOADS_URL = '/unmw/uploads'
IMAGE_NAME_MAX_LENGTH = 255


def _bad_request(message):
    ncl.emit_message_page(
        'Invalid request', '<p>{}</p>'.format(html_escape(message)),
        status_line='Status: 400 Bad Request',
        search_again_url=ncl.main_page_url())


def _not_found(title, message):
    ncl.emit_message_page(
        title, '<p>{}</p>'.format(html_escape(message)),
        status_line='Status: 404 Not Found',
        search_again_url=ncl.main_page_url())


def parse_request(query):
    """(source_id, image) from the query string, or raise ValueError with a
    message for the visitor. Exactly one source and one image, nothing
    else; both are checked against the characters the registry and the
    pipeline use, so neither can name a path."""
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError('The request is too long.')
    try:
        params = urllib.parse.parse_qs(query, keep_blank_values=True,
                                       max_num_fields=4)
    except ValueError:
        raise ValueError('The request cannot be parsed.')
    if set(params) != {'source', 'image'} or \
            len(params['source']) != 1 or len(params['image']) != 1:
        raise ValueError('The page expects exactly one source and one image.')
    source_id = params['source'][0]
    image = params['image'][0]
    if source_id in ('.', '..') or source_id.startswith('.') or \
            not nml.SOURCE_ID_RE.match(source_id):
        raise ValueError('Not a monitored source name.')
    if len(image) > IMAGE_NAME_MAX_LENGTH or image.startswith('.') or \
            not nml.SOURCE_ID_RE.match(image) or \
            not nml.looks_like_fits(image):
        raise ValueError('Not an image name.')
    return source_id, image


def _is_regular_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def registry_source_dir(uploads_dir, source_id):
    """The registry directory of source_id when it is a real directory
    directly inside the registry root, else None."""
    root = nml.monitoring_root(uploads_dir)
    source_dir = nml.source_dir_path(uploads_dir, source_id)
    try:
        if not stat.S_ISDIR(os.lstat(source_dir).st_mode):
            return None
    except OSError:
        return None
    if os.path.dirname(os.path.realpath(source_dir)) != \
            os.path.realpath(root):
        return None
    if not _is_regular_file(os.path.join(source_dir, nml.LEDGER_BASENAME)):
        return None
    return source_dir


def list_entry(source_id):
    """The monitoring_list.txt entry of source_id, or None (a source removed
    from the list keeps its frozen registry directory)."""
    list_path = nml.monitoring_list_path()
    if not list_path:
        return None
    try:
        entries, _problems = nml.parse_monitoring_list(list_path)
    except OSError:
        return None
    for entry in entries:
        if entry['source_id'] == source_id:
            return entry
    return None


def publication_verdicts(source_dir, uploads_dir, rows):
    """(verdict by basename, the rows the source page lists in JD order,
    filters), or (None, None, None) when the frames excluded by hand or the
    publication filters cannot be read (the reason goes to the server log,
    not to the visitor). A verdict is (kind, text): kind 'published' or
    'excluded'. The frames excluded by hand are those the products honour:
    the list, or before it exists the manual rows of every ledger."""
    try:
        excluded_frames = frozenset(nml.excluded_frame_set(uploads_dir))
        filters = nml.read_publication_filters(source_dir)
    except (nml.ExcludedFramesUnreadable,
            nml.PublicationFiltersUnreadable) as exc:
        sys.stderr.write('monitoring_inspect: {}\n'.format(exc))
        return None, None, None
    detections, upperlimits, excluded, _threshold = nml.published_rows(
        source_dir, rows, excluded_frames, filters)
    verdicts = {}
    for row in detections:
        verdicts[row['basename']] = ('published', 'published as a detection')
    for row in upperlimits:
        if row['status'] == nml.STATUS_BELOW_THRESHOLD:
            text = ('published as an upper limit: fainter than the manual'
                    ' detection threshold of the source')
        else:
            text = 'published as an upper limit'
        verdicts[row['basename']] = ('published', text)
    for row in excluded:
        verdicts[row['basename']] = (
            'excluded', 'excluded from the lightcurve, reason {}'.format(
                row['reason']))
    listed = sorted(detections + upperlimits + excluded,
                    key=lambda r: (r['jd_float'], r['basename']))
    return verdicts, listed, filters


def neighbours(listed, row, locator, deadline):
    """(previous, next): the nearest listed rows before and after row in JD
    order whose measurement can be shown on its frame, each None when there
    is none within NEIGHBOUR_LOOKUPS frames or before the deadline
    (time.monotonic() value)."""
    key = (nml._float_or_none(row['jd']) or 0.0, row['basename'])
    earlier = [r for r in listed if (r['jd_float'], r['basename']) < key]
    later = [r for r in listed if (r['jd_float'], r['basename']) > key]

    def first_inspectable(candidates):
        for candidate in candidates[:NEIGHBOUR_LOOKUPS]:
            if time.monotonic() > deadline:
                return None
            if locator.inspectable_path(candidate) is not None:
                return candidate
        return None
    return first_inspectable(earlier[::-1]), first_inspectable(later)


def zoomin_half_width(aperture):
    """Half-width (frame pixels) of the zoom-in: wide enough to show the
    whole aperture with room around it."""
    if aperture is None:
        return ZOOMIN_HALF_WIDTH_PIX
    return max(ZOOMIN_HALF_WIDTH_PIX,
               min(ZOOMIN_MAX_HALF_WIDTH_PIX, int(math.ceil(aperture))))


def render_zoomin(path, x, y, aperture, vast_dir, half_width):
    """The zoom-in PNG as bytes, or (None, why not). The renderer
    (make_finding_chart, which reads .fz frames as well) writes into a
    private temporary directory that is always removed."""
    if not vast_dir or not os.path.isdir(vast_dir):
        return None, 'VaST (VAST_REFERENCE_COPY) is not configured here.'
    work_dir = tempfile.mkdtemp(prefix='monitoring_inspect_')
    try:
        png_name = ncl.make_zoomin_thumbnail(
            path, x, y, work_dir, vast_dir, ZOOMIN_PNG_PIXELS, half_width,
            suffix='inspect', aperture_circle_diameter=aperture)
        if not png_name:
            return None, 'The image could not be rendered.'
        with open(os.path.join(work_dir, png_name), 'rb') as fh:
            return fh.read(), None
    except OSError:
        return None, 'The image could not be rendered.'
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def acquire_slot(uploads_dir):
    """One of this page's concurrency slots (keep the returned file open
    while working), or None when all are busy."""
    try:
        lock_dir = nml._lock_dir(uploads_dir)
    except OSError:
        lock_dir = ncl.LOCK_DIR
    return ncl.acquire_concurrency_slot(prefix='monitoring_inspect',
                                        max_concurrent=MAX_CONCURRENT,
                                        lock_dir=lock_dir)


def _fits_download_url(path, cfg, uploads_dir):
    """The public URL of a frame: only when the file really lies in a
    web-served tree - the archive (IMAGE_ARCHIVE_URL) or the uploads tree
    with its sorted and frame-quality directories - never for the
    quarantine, nor through a symlink pointing out of the served tree."""
    import nmw_results_download_lib as ndl
    uploads_abs = os.path.abspath(uploads_dir)
    archive_dir = (cfg.get('IMAGE_ARCHIVE_DIR') or '').strip()
    archive_dir = os.path.abspath(archive_dir) if archive_dir else ''
    quarantine_dir = (cfg.get('IMAGE_QUARANTINE_DIR') or '').strip()
    real = os.path.realpath(path)

    def really_within(root):
        root = os.path.realpath(root)
        return real.startswith(root.rstrip(os.sep) + os.sep)
    # the quarantine is never published, even where it sits inside a served
    # tree - whether the path lies in it or only leads into it
    if quarantine_dir and (
            really_within(os.path.abspath(quarantine_dir)) or
            ndl._lexically_within(path, [os.path.abspath(quarantine_dir)])):
        return ''
    if archive_dir and ndl._lexically_within(path, [archive_dir]):
        tool = ndl.TOOL_ARCHIVE
        if not really_within(archive_dir):
            return ''
    elif ndl._lexically_within(path, [uploads_abs]):
        tool = ndl.TOOL_RECENT
        served = [uploads_abs] + [
            os.path.join(uploads_abs, sub)
            for sub in ndl.SORTED_SUBDIRS + (ndl.FRAME_QUALITY_SUBDIR,)]
        if not any(really_within(root) for root in served):
            return ''
    else:
        return ''
    try:
        return ndl.current_fits_url(
            path, tool, uploads_abs,
            (cfg.get('URL_OF_DATA_PROCESSING_ROOT') or '').strip(),
            archive_dir, (cfg.get('IMAGE_ARCHIVE_URL') or '').strip())
    except (OSError, ValueError):
        return ''


def _date_text(vast_dir, jd, work_dir):
    """The ATel-style UTC date of a JD, '' when it cannot be had."""
    if not vast_dir or nml._float_or_none(jd) is None:
        return ''
    try:
        date = nml.jd_to_atel_date(vast_dir, jd, work_dir=work_dir)
    except Exception:  # the date is a convenience
        return ''
    return '' if date == 'na' else date


def _link(href, text):
    return '<a href="{}">{}</a>'.format(html_escape(href), html_escape(text))


def page_html(ctx):
    """The inspection page; ctx holds everything main() found out."""
    row = ctx['row']
    name = ctx['name']
    date = ctx['date']
    out = ['<html><head><meta charset="utf-8">\n'
           '<meta name="viewport" content="width=device-width,'
           ' initial-scale=1">\n<title>{}</title>\n{}\n</head><body>\n'.format(
               html_escape('{} - {}'.format(name, row['basename'])),
               ncl._PAGE_CSS)]
    out.append(ncl.page_top_html(ncl.main_page_url(), [
        ('Lightcurve page', ctx['source_page_url']),
        ('All monitored sources', ctx['central_url']),
        ('Main page', ncl.main_page_url())]))
    out.append(ncl.page_title_html(
        name, 'Measurement {}{}'.format(
            'of {} UTC '.format(date) if date else '', 'on its image')))
    def neighbour_link(label, other):
        other_date = ctx['dates'].get(other['basename']) or other['jd']
        return _link(ctx['self_url'](other['basename']),
                     '{} measurement ({})'.format(label, other_date))
    nav = []
    if ctx['previous'] is not None:
        nav.append(neighbour_link('Previous', ctx['previous']))
    nav.append(_link(ctx['row_url'], 'Back to the lightcurve'))
    if ctx['next'] is not None:
        nav.append(neighbour_link('Next', ctx['next']))
    out.append('<p>{}</p>\n'.format(' &middot; '.join(nav)))
    if ctx['png'] is not None:
        out.append('<div class="plot"><img src="data:image/png;base64,{}"'
                   ' width="{}" height="{}" alt="{}"></div>\n'.format(
                       base64.b64encode(ctx['png']).decode('ascii'),
                       ZOOMIN_PNG_PIXELS, ZOOMIN_PNG_PIXELS,
                       html_escape('zoom-in of ' + row['basename'])))
    out.append('<p class="secondary">{}</p>\n'.format(ctx['picture_note']))
    dl = []

    def item(term, value_html):
        dl.append('<dt>{}</dt><dd>{}</dd>\n'.format(html_escape(term),
                                                    value_html))
    image_html = '<span class="code">{}</span>'.format(
        html_escape(row['basename']))
    if ctx['fits_url']:
        image_html += ' (' + _link(ctx['fits_url'], 'download the FITS') + ')'
    item('Image', image_html)
    if date:
        item('Date (UTC)', '<span class="code">{}</span>'.format(
            html_escape(date)))
    item('JD (UTC)', '<span class="code">{}</span>'.format(
        html_escape(row['jd'])))
    mag = nml._float_or_none(row['mag'].lstrip('<'))
    err = nml._float_or_none(row['err'])
    if mag is None or mag > 90.0:
        measurement_html = 'no magnitude'
    elif err is None or err >= 90.0:
        measurement_html = 'fainter than {}'.format(
            html_escape(row['mag'].lstrip('<')))
    else:
        measurement_html = '{} &plusmn; {}'.format(html_escape(row['mag']),
                                                   html_escape(row['err']))
    item('Measurement', '{} (ledger status <span class="code">{}</span>)'
         .format(measurement_html, html_escape(row['status'])))
    item('On the lightcurve', html_escape(ctx['verdict_text']))
    item('Camera', '<span class="code">{}</span>'.format(
        html_escape(row['camera'])))
    item('Field', '<span class="code">{}</span>'.format(
        html_escape(ncl.field_name_from_fits(row['basename']))))
    item('Aperture diameter', html_escape(ctx['aperture_text']))
    if ctx['position_text']:
        item('Aperture centre', html_escape(ctx['position_text']))
    out.append('<dl class="meta">\n{}</dl>\n'.format(''.join(dl)))
    out.append(ncl.page_end_html() + '\n')
    return ''.join(out)


def main():
    ncl.enable_cgi_error_logging()
    method = os.environ.get('REQUEST_METHOD', 'GET')
    if method not in ('GET', 'HEAD'):
        ncl.emit_message_page(
            'Invalid request', '<p>This page accepts GET requests only.</p>',
            status_line='Status: 405 Method Not Allowed',
            search_again_url=ncl.main_page_url())
        return
    try:
        source_id, image = parse_request(os.environ.get('QUERY_STRING', ''))
    except ValueError as exc:
        _bad_request(str(exc))
        return
    # local_config.sh and the uploads symlink are relative to the script,
    # which may be reached through cgi-bin/unmw/ symlinks
    script_dir = os.path.dirname(os.path.realpath(__file__))
    try:
        os.chdir(script_dir)
    except OSError:
        _not_found('Not available', 'The monitoring data are not available.')
        return
    cfg = read_config_vars(
        'IMAGE_DATA_ROOT', 'VAST_REFERENCE_COPY', 'IMAGE_ARCHIVE_DIR',
        'IMAGE_QUARANTINE_DIR', 'URL_OF_DATA_PROCESSING_ROOT',
        'IMAGE_ARCHIVE_URL', 'MONITORING_INSPECT_URL', 'NMW_CALIBRATION')
    # monitoring_list.txt (name and coordinates of the source) is found the
    # way the updater finds it; a configured NMW_CALIBRATION wins
    if (cfg.get('NMW_CALIBRATION') or '').strip() and \
            not os.environ.get('NMW_CALIBRATION'):
        os.environ['NMW_CALIBRATION'] = cfg['NMW_CALIBRATION'].strip()
    uploads_dir = (cfg.get('IMAGE_DATA_ROOT') or '').strip() or 'uploads'
    vast_dir = (cfg.get('VAST_REFERENCE_COPY') or '').strip()
    source_dir = registry_source_dir(uploads_dir, source_id)
    if source_dir is None:
        _not_found('Unknown source',
                   'No monitored source with this name on this server.')
        return
    rows, _keys = nml.read_ledger(source_dir)
    matches = [r for r in rows if r['basename'] == image]
    if not matches:
        _not_found('Unknown measurement',
                   'This source has no measurement on that image.')
        return
    if method == 'HEAD':
        sys.stdout.write('Content-Type: text/html; charset=utf-8\n\n')
        return
    # Everything that reads frames or runs a tool happens inside one of the
    # page's few concurrency slots
    slot = acquire_slot(uploads_dir)
    if slot is None:
        ncl.emit_message_page(
            'Server busy', '<p>Other images are being prepared right now -'
            ' reload the page in a few seconds.</p>',
            status_line='Status: 503 Service Unavailable',
            search_again_url=ncl.main_page_url())
        return
    try:
        page = inspection_page(cfg, uploads_dir, vast_dir, source_id,
                               source_dir, rows, matches[-1],
                               time.monotonic() + REQUEST_BUDGET_SECONDS)
    finally:
        slot.close()
    sys.stdout.write('Content-Type: text/html; charset=utf-8\n\n')
    sys.stdout.write(page)


def inspection_page(cfg, uploads_dir, vast_dir, source_id, source_dir, rows,
                    row, deadline):
    """Find out everything about one measurement and return its page. Past
    the deadline (time.monotonic() value) the optional parts - the image of
    a slow request, the previous/next links, the dates - are left out."""
    entry = list_entry(source_id)
    name = entry['name'] if entry else source_id
    verdicts, listed, filters = publication_verdicts(source_dir, uploads_dir,
                                                     rows)
    if verdicts is None:
        verdict_text = ('unknown: the publication settings of this source'
                        ' cannot be read right now')
        listed = []
    else:
        kind_text = verdicts.get(row['basename'])
        verdict_text = kind_text[1] if kind_text else (
            'not listed on the source page (status {})'.format(row['status']))
        if entry is None:
            verdict_text += (' - the source is no longer in the monitoring'
                             ' list, its page is frozen')
        elif nml.products_stale(source_dir):
            verdict_text += (' - the source page is being updated and may'
                             ' not show this yet')

    locator = nml.frame_locator_for(uploads_dir, cfg)
    aperture, x, y = nml.row_geometry(row)
    recorded_centre = x is not None and y is not None
    path = None
    looked_up = time.monotonic() < deadline
    if looked_up:
        path = locator.locate(row['basename'])
        if not recorded_centre and time.monotonic() < deadline:
            # sky2xy, which places such a measurement, needs an uncompressed
            # copy
            path = locator.locate(row['basename'], plain_only=True) or path
    # the aperture is drawn only where it was actually placed
    ring = aperture if recorded_centre else None
    png = None
    half_width = zoomin_half_width(ring)
    aperture_token = html_escape(nml.geometry_text(row.get('aperture'),
                                                   positive=True))
    if not looked_up:
        picture_note = ('Finding the image took too long - reload the page'
                        ' to try again.')
    elif path is None:
        picture_note = ('The image is no longer on disk on this server, so'
                        ' the measurement cannot be shown on it.')
    else:
        if not recorded_centre and entry is not None and \
                not path.endswith('.fz') and vast_dir and \
                time.monotonic() < deadline:
            # measured before the aperture centre was recorded: place it
            # with the current coordinates of the source
            position = nml.sky2xy_on_image(vast_dir, path, entry['ra'],
                                           entry['dec'])
            if position is not None:
                x, y = position
        if x is None or y is None:
            picture_note = ('The position of the measurement on the image'
                            ' cannot be determined, so the image is not'
                            ' shown.')
        elif time.monotonic() > deadline:
            picture_note = ('Finding the image took too long - reload the'
                            ' page to try again.')
        else:
            png, problem = render_zoomin(path, x, y, ring, vast_dir,
                                         half_width)
            area = '{} &times; {} pixels of the frame around it'.format(
                2 * half_width, 2 * half_width)
            if png is None:
                picture_note = html_escape(problem)
            elif ring is not None:
                picture_note = (
                    'The red circle is the photometric aperture: {} pixels in'
                    ' diameter, centred where the source was measured'
                    ' ({}).'.format(aperture_token, area))
            elif recorded_centre:
                picture_note = (
                    'The image is centred where the source was measured; the'
                    ' aperture diameter was not recorded, so no circle is'
                    ' drawn ({}).'.format(area))
            else:
                picture_note = (
                    'This measurement was made before its position on the'
                    ' image was recorded: the image is centred on the'
                    ' current position of the source and no aperture is'
                    ' drawn ({}).'.format(area))

    limit = filters[nml.FILTER_APERTURE_LIMIT] if filters else None
    if aperture is None:
        aperture_text = 'not recorded'
        if limit is not None:
            aperture_text += (' - the aperture limit of the source ({} pix)'
                              ' could not be checked'.format(
                                  nml.format_pixels(limit)))
    else:
        aperture_text = '{} pixels'.format(
            nml.geometry_text(row.get('aperture'), positive=True))
        if limit is not None:
            aperture_text += ' ({} the aperture limit of the source, {} pix)' \
                .format('larger than' if aperture > limit else 'within',
                        nml.format_pixels(limit))
    position_text = ''
    if x is not None and y is not None:
        position_text = 'x = {:.2f}, y = {:.2f} pixels{}'.format(
            x, y, '' if recorded_centre
            else ' (from the current coordinates of the source)')

    uploads_url = (cfg.get('URL_OF_DATA_PROCESSING_ROOT') or '').strip() \
        .rstrip('/') or DEFAULT_UPLOADS_URL
    source_page_url = '{}/{}/{}/index.html'.format(
        uploads_url, nml.MONITORING_SUBDIR,
        urllib.parse.quote(source_id, safe=''))
    self_base = os.environ.get('SCRIPT_NAME', '').strip() or \
        nml.inspect_cgi_url(cfg) or nml.INSPECT_CGI_DEFAULT_URL
    previous = following = None
    if listed:
        previous, following = neighbours(listed, row, locator, deadline)
    # util/get_image_date writes a scratch file into its working directory
    date_dir = tempfile.mkdtemp(prefix='monitoring_inspect_dates_')
    dates = {}
    date = ''
    try:
        for other in (row, previous, following):
            if other is None or time.monotonic() > deadline:
                continue
            dates[other['basename']] = _date_text(vast_dir, other['jd'],
                                                  date_dir)
        date = dates.get(row['basename'], '')
    finally:
        shutil.rmtree(date_dir, ignore_errors=True)
    ctx = {
        'row': row, 'name': name, 'date': date,
        'png': png, 'picture_note': picture_note,
        'verdict_text': verdict_text, 'aperture_text': aperture_text,
        'position_text': position_text,
        'fits_url': _fits_download_url(path, cfg, uploads_dir) if path
        else '',
        'source_page_url': source_page_url,
        'row_url': '{}#{}'.format(
            source_page_url, nml.image_anchor_fragment(row['basename'])),
        'central_url': '{}/{}/index.html'.format(uploads_url,
                                                 nml.MONITORING_SUBDIR),
        'self_url': lambda basename: nml.inspection_url(self_base, source_id,
                                                        basename),
        'previous': previous, 'next': following, 'dates': dates,
    }
    return page_html(ctx)


if __name__ == '__main__':
    main()
