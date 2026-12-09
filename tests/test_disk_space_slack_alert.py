"""Low disk space alerts of combine_reports.sh: VaST's disk space WARNING (the
line the summary page shows) posted to SLACK_WEBHOOK_URL_TEAM at most once per
hour, and 'Processing stopped - disk full' (upload.py3 refuses uploads) and
'Disk space issue resolved - processing can restart', each reported once per
change, on the summary page as a row that describes no field and on Slack.

Nothing here can reach Slack or any other host: combine_reports.sh runs with a
fake curl first in PATH (it records its arguments and answers "ok"), and
SLACK_WEBHOOK_URL_TEAM points at a loopback dummy that nothing listens on.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import types

import pytest

from tests.test_roof_closed_alert import (DUMMY_WEBHOOK, REPO, _run_combine_reports, _summary_rows, jd_hours_ago,
                                          ok_report, read_posts, slack_text)


WARNING = 'WARNING: server tau is low on disk space, only 79.3 GB free at .'
# upload.py3 refuses uploads below this many KB free: far more than any disk has
NO_DISK_IS_THIS_LARGE_KB = '999999999999999'
STOPPED_PREFIX = ':rotating_light: *Processing stopped - disk full*: ERROR: server '
REFUSED = ' - new uploads are refused until disk space is freed'


def report(disk_warning=True):
    html = ok_report(jd_hours_ago(0.5))
    if disk_warning:
        html = html.replace('Images processed 4\n', 'Images processed 4\n' + WARNING + '\n')
    return html


def make_sandbox(tmp_path, html, with_upload_cgi=False):
    unmw, data, env = _run_combine_reports(tmp_path, html)
    env['SLACK_WEBHOOK_URL_TEAM'] = DUMMY_WEBHOOK
    # 'python3' is the interpreter of the tests: it has what upload.py3 needs
    env['PATH'] = os.pathsep.join([str(tmp_path / 'bin'), str(Path(sys.executable).parent), env['PATH']])
    if with_upload_cgi:
        for name in ('upload.py3', 'nmw_fs_check.py'):
            shutil.copyfile(str(REPO / name), str(unmw / name))
        (unmw / 'uploads').symlink_to(data, target_is_directory=True)
    count = [0]

    def add_report(disk_warning=True):
        count[0] += 1
        results = data / 'results_20261112_0300{0:02d}_2026-11-12_CI_Pup-02-Q2b1x1_0259{0:02d}_TTUQ2b1x1_1767138_x{0}'.format(
            count[0])
        results.mkdir()
        (results / 'index.html').write_text(report(disk_warning))

    def run(**overrides):
        merged = dict(env)
        merged.update(overrides)
        merged = {key: value for key, value in merged.items() if value is not None}
        result = subprocess.run(['bash', str(unmw / 'combine_reports.sh')], cwd=str(tmp_path), env=merged,
                                capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def posts(marker):
        """The posts whose text contains marker (the first run also posts the new candidates list)"""
        return [post for post in read_posts(tmp_path / 'curl_calls.jsonl') if marker in slack_text(post)]

    def rows_with(status):
        """The summary page rows that describe no field, with this status"""
        return [(summary, line) for summary in data.glob('*_summary.html') if summary.is_file()
                for line in summary.read_text().splitlines() if '>{}<'.format(status) in line]

    return types.SimpleNamespace(data=data, add_report=add_report, run=run, posts=posts,
                                 disk_full_rows=lambda: rows_with('DISK FULL'),
                                 resolved_rows=lambda: rows_with('RESOLVED'), fail_flag=tmp_path / 'curl_fails')


# ---------------------------------------------------------------------------
# The disk space WARNING of a field's processing log
# ---------------------------------------------------------------------------

@pytest.fixture
def sandbox(tmp_path):
    """combine_reports.sh with one new field report that has the warning"""
    box = make_sandbox(tmp_path, report())
    box.state = box.data / 'disk_space_slack_alert.state'
    box.disk_posts = lambda: box.posts('low on disk space')
    return box


def test_warning_is_posted_at_most_once_per_hour(sandbox):
    # two new reports with the warning in one run: one post
    sandbox.add_report()
    output = sandbox.run()
    posts = sandbox.disk_posts()
    assert len(posts) == 1, output
    summaries = list(sandbox.data.glob('*_summary.html'))
    assert len(summaries) == 1
    assert slack_text(posts[0]) == ':warning: {}\nProcessing log: http://unused.test/uploads/{}'.format(
        WARNING, summaries[0].name)
    assert posts[0][-1] == DUMMY_WEBHOOK
    assert posts[0][posts[0].index('--max-time') + 1] == '30'
    assert 'Low disk space Slack alert: sent' in output
    # the summary page shows the warning as before
    assert summaries[0].read_text().count("<span class='disk-warning'>" + WARNING + '</span>') == 2
    # a new warning within the hour: no post
    sandbox.add_report()
    sandbox.run()
    assert len(sandbox.disk_posts()) == 1
    # an hour after the last post: the next warning is posted
    sandbox.state.write_text('{}\n'.format(int(time.time()) - 3601))
    sandbox.add_report()
    sandbox.run()
    assert len(sandbox.disk_posts()) == 2
    assert int(sandbox.state.read_text()) >= time.time() - 60


def test_failed_post_is_not_counted(sandbox):
    sandbox.fail_flag.touch()
    sandbox.add_report()
    output = sandbox.run()
    # one try per run, however many reports have the warning
    assert len(sandbox.disk_posts()) == 1
    assert 'Low disk space Slack alert: NOT delivered (curl exit code 7' in output
    assert DUMMY_WEBHOOK not in output
    assert not sandbox.state.exists()
    sandbox.fail_flag.unlink()
    sandbox.add_report()
    output = sandbox.run()
    assert len(sandbox.disk_posts()) == 2
    assert 'Low disk space Slack alert: sent' in output
    assert sandbox.state.exists()


def test_a_last_post_in_the_future_does_not_block_the_alert(sandbox):
    sandbox.state.write_text('{}\n'.format(int(time.time()) + 86400))
    sandbox.run()
    assert len(sandbox.disk_posts()) == 1


def test_no_post_without_the_webhook(sandbox):
    sandbox.run(SLACK_WEBHOOK_URL_TEAM=None)
    assert not (sandbox.data.parent / 'curl_calls.jsonl').exists()
    assert not sandbox.state.exists()


def test_no_post_without_the_warning(tmp_path):
    box = make_sandbox(tmp_path, report(disk_warning=False))
    box.run()
    assert box.posts('disk space') == []
    assert not (box.data / 'disk_space_slack_alert.state').exists()


# ---------------------------------------------------------------------------
# Processing stopped - disk full, and resolved: upload.py3 refuses uploads
# ---------------------------------------------------------------------------

FULL = {'WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB': NO_DISK_IS_THIS_LARGE_KB}
ENOUGH = {'WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB': '1', 'WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB': '1'}
# uploads are accepted, but the disk is below the soft limit
STILL_LOW = {'WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB': '1', 'WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB': NO_DISK_IS_THIS_LARGE_KB}
RESOLVED_PREFIX = ':white_check_mark: *Disk space issue resolved - processing can restart*: '
ACCEPTED = ' - new uploads are accepted again'


def cells(row):
    return re.findall(r'<td>(.*?)</td>', row)


def summary_page_names():
    names = subprocess.run(['bash', '-c', 'D=$(date +%Y%m%d); echo ${D}_morning_summary.html ${D}_evening_summary.html'],
                           capture_output=True, text=True, check=True)
    return names.stdout.split()


@pytest.fixture
def full_box(tmp_path):
    return make_sandbox(tmp_path, report(disk_warning=False), with_upload_cgi=True)


@pytest.mark.parametrize('existing_page', [False, True], ids=['new_page', 'page_with_altitude_only'])
def test_disk_full_is_reported_once_then_resolved_once(full_box, existing_page):
    box = full_box
    if existing_page:
        for name in summary_page_names():
            (box.data / name).write_text(
                "<table>\n<tr><th>Camera</th><th>Obs.Time(UTC)</th><th>Field</th><th>Preview</th><th>Status</th>"
                "<th>Log</th><th>Pointing.Offset(&deg;)</th><th>Altitude(&deg;)</th><th>mag.lim.</th>"
                "<th>FWHM(pix)</th><th>Candidates(new/total)</th><th>Comments</th></tr>\n")
    output = box.run(**FULL)
    rows = box.disk_full_rows()
    assert len(rows) == 1, output
    summary, row = rows[0]
    header_cells, _ = _summary_rows(summary)
    row_cells = cells(row)
    assert len(row_cells) == len(header_cells) == (12 if existing_page else 13)
    assert row_cells[0] == row_cells[2] == '&mdash;'
    assert re.fullmatch(r'\d\d\.\d\d\.\d{4} \d\d:\d\d:\d\d', row_cells[1])
    assert row_cells[4] == "<span class='status-error'>DISK FULL</span>"
    assert 'results_' not in row  # sort_workdir_images.sh reads only the rows of runs
    comment = row_cells[-1]
    assert comment.startswith('Processing stopped - disk full: ERROR: server ') and comment.endswith(REFUSED)
    assert ' is out of disk space, only ' in comment and ' GB free at {}'.format(box.data.resolve()) in comment
    # the field processed in the same run still gets its row, after the DISK FULL one
    lines = summary.read_text().splitlines()
    assert [i for i, line in enumerate(lines) if 'DISK FULL' in line][0] < [
        i for i, line in enumerate(lines) if 'results_' in line][0]
    if not existing_page:
        assert summary.name in (box.data / 'index.html').read_text()
    posts = box.posts('Processing stopped')
    assert len(posts) == 1
    text = slack_text(posts[0])
    assert text.startswith(STOPPED_PREFIX)
    assert text.endswith(REFUSED + '.\nProcessing log: http://unused.test/uploads/' + summary.name)
    assert 'Disk full Slack alert: sent' in output
    # still full: never again, however long ago it was reported
    box.run(**FULL)
    for name in ('disk_full_summary_row.state', 'disk_full_slack_alert.state'):
        (box.data / name).write_text('full {}\n'.format(int(time.time()) - 7 * 86400))
    box.run(**FULL)
    assert len(box.disk_full_rows()) == 1 and len(box.posts('Processing stopped')) == 1
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []
    # uploads accepted again: resolved, once
    output = box.run(**ENOUGH)
    rows = box.resolved_rows()
    assert len(rows) == 1, output
    row_cells = cells(rows[0][1])
    assert len(row_cells) == len(header_cells)
    assert row_cells[0] == row_cells[2] == '&mdash;'
    assert row_cells[4] == "<span class='status-ok'>RESOLVED</span>"
    comment = row_cells[-1]
    assert comment.startswith('Disk space issue resolved - processing can restart: INFO: server ')
    assert ' has sufficient free disk space available: ' in comment and comment.endswith(ACCEPTED)
    posts = box.posts('issue resolved')
    assert len(posts) == 1
    text = slack_text(posts[0])
    assert text.startswith(RESOLVED_PREFIX + 'INFO: server ')
    assert text.endswith(ACCEPTED + '.\nProcessing log: http://unused.test/uploads/' + summary.name)
    assert 'Disk space resolved Slack alert: sent' in output
    box.run(**ENOUGH)
    box.run(**STILL_LOW)
    assert len(box.resolved_rows()) == 1 and len(box.posts('issue resolved')) == 1
    # the next time the disk is full, that is news again
    box.run(**FULL)
    assert len(box.disk_full_rows()) == 2 and len(box.posts('Processing stopped')) == 2
    assert len(box.resolved_rows()) == 1 and len(box.posts('issue resolved')) == 1


def test_resolved_while_the_disk_is_still_low_says_so(full_box):
    full_box.run(**FULL)
    full_box.run(**STILL_LOW)
    (summary, row), = full_box.resolved_rows()
    comment = cells(row)[-1]
    assert comment.startswith('Disk space issue resolved - processing can restart: WARNING: server ')
    assert ' is low on disk space, only ' in comment and comment.endswith(ACCEPTED)
    assert slack_text(full_box.posts('issue resolved')[0]).startswith(RESOLVED_PREFIX + 'WARNING: server ')


def test_no_disk_full_alert_while_uploads_are_accepted(full_box):
    output = full_box.run(**ENOUGH)
    full_box.run(**STILL_LOW)
    assert full_box.disk_full_rows() == [] and full_box.resolved_rows() == []
    assert full_box.posts('Processing stopped') == [] and full_box.posts('issue resolved') == []
    assert 'disk full check' not in output
    assert not list(full_box.data.glob('disk_full_*.state'))


def test_the_summary_page_and_slack_each_get_resolved_only_after_their_own_full(full_box):
    # Slack is not configured while the disk is full: only the summary page is told
    full_box.run(SLACK_WEBHOOK_URL_TEAM=None, **FULL)
    assert len(full_box.disk_full_rows()) == 1 and full_box.posts('Processing stopped') == []
    full_box.run(**ENOUGH)
    assert len(full_box.resolved_rows()) == 1
    assert full_box.posts('issue resolved') == []


def test_failed_disk_full_post_is_tried_again_but_the_row_is_not_repeated(full_box):
    full_box.fail_flag.touch()
    output = full_box.run(**FULL)
    assert 'Disk full Slack alert: NOT delivered (curl exit code 7' in output
    assert not (full_box.data / 'disk_full_slack_alert.state').exists()
    full_box.fail_flag.unlink()
    output = full_box.run(**FULL)
    assert 'Disk full Slack alert: sent' in output
    assert len(full_box.posts('Processing stopped')) == 2
    assert len(full_box.disk_full_rows()) == 1


def test_row_is_tried_again_when_the_summary_page_cannot_be_written(full_box):
    # a directory in place of the page: nothing can be written there
    for name in summary_page_names():
        (full_box.data / name).mkdir()
    full_box.run(**FULL)
    assert full_box.disk_full_rows() == []
    assert not (full_box.data / 'disk_full_summary_row.state').exists()
    # Slack is told regardless
    assert len(full_box.posts('Processing stopped')) == 1
    for name in summary_page_names():
        (full_box.data / name).rmdir()
    full_box.run(**FULL)
    assert len(full_box.disk_full_rows()) == 1
    assert len(full_box.posts('Processing stopped')) == 1


def test_no_disk_full_check_without_the_upload_cgi(tmp_path):
    box = make_sandbox(tmp_path, report(disk_warning=False))
    box.run(**FULL)
    assert box.disk_full_rows() == [] and box.posts('Processing stopped') == []


def test_check_disk_space_command_line(tmp_path):
    def check(env):
        full_env = {'PATH': os.environ['PATH']}
        full_env.update(env)
        return subprocess.run([sys.executable, '-B', str(REPO / 'upload.py3'), '--check-disk-space', str(tmp_path)],
                              capture_output=True, text=True, env=full_env, cwd=str(tmp_path), timeout=60)
    ok = check(ENOUGH)
    assert ok.returncode == 0 and ok.stdout.startswith('server ') and ' has sufficient free disk space' in ok.stdout
    assert f' GB at {tmp_path}' in ok.stdout
    low = check(STILL_LOW)
    assert low.returncode == 1 and low.stdout.startswith('WARNING: server ') and 'low on disk space' in low.stdout
    assert f' GB free at {tmp_path}' in low.stdout
    full = check(FULL)
    assert full.returncode == 2 and full.stdout.startswith('ERROR: server ') and 'out of disk space' in full.stdout
    assert f' GB free at {tmp_path}' in full.stdout
    # never as CGI: there it is an ordinary request
    cgi = check(dict(FULL, GATEWAY_INTERFACE='CGI/1.1', REQUEST_METHOD='GET'))
    assert 'Content-Type: text/plain' in cgi.stdout and 'UNMW_STATUS:' in cgi.stdout
    assert not cgi.stdout.startswith('ERROR: server ')
