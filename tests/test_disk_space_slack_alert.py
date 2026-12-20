"""Low disk space alerts of combine_reports.sh: VaST's disk space WARNING (the
line the summary page shows) posted to SLACK_WEBHOOK_URL_TEAM at most once per
hour, and 'Processing stopped - disk full' (upload.py3 refuses uploads) and
'Disk space issue resolved' (the disk check finds no problem: the free space
is back at or above the soft limit, not merely above the hard limit, and btrfs
has no warning), each reported once per episode, on the summary page as a row
that describes no field and on Slack.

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
REFUSED = ' - new uploads are refused'
REFUSED_SLACK = REFUSED + '. Free disk space: this is resolved only when the low disk space warning is gone too.'
REFUSED_ROW = REFUSED + '; resolved only when the low disk space warning is gone too'

# The btrfs part of the disk check, as the copied upload.py3 sees it: the real
# nmw_fs_check.py, whose btrfs_space_status answers FAKE_BTRFS_STATUS (OK,
# WARNING or ERROR) with the real message texts. Without FAKE_BTRFS_STATUS the
# real check runs against an empty sysfs directory (UNMW_BTRFS_SYSFS_ROOT), so
# it is skipped whatever filesystem the test host has.
FAKE_BTRFS = '''

_real_btrfs_space_status = btrfs_space_status


def btrfs_space_status(directory, sysfs_root=None, mountinfo_path=DEFAULT_MOUNTINFO, hostname=None):
    fake = os.environ.get('FAKE_BTRFS_STATUS')
    if not fake:
        return _real_btrfs_space_status(directory, sysfs_root, mountinfo_path, hostname)
    hostname = hostname or socket.gethostname()
    if fake == 'WARNING':
        return 'WARNING', ('WARNING: server {} is low on disk space at {}: btrfs has only 0.001 GB unallocated,'
                           ' metadata cannot grow beyond its 7.755 GB headroom - run balance'.format(hostname, directory))
    if fake == 'ERROR':
        return 'ERROR', ('ERROR: server {} is out of disk space at {}: btrfs metadata is exhausted'
                         ' (0.001 GB unallocated, 0.500 GB metadata headroom) although df reports free space'
                         .format(hostname, directory))
    return 'OK', 'server {} btrfs at {}: 11.001 GB unallocated, 11.166 GB metadata headroom'.format(hostname, directory)
'''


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
        with open(str(unmw / 'nmw_fs_check.py'), 'a') as fs_check:
            fs_check.write(FAKE_BTRFS)
        (tmp_path / 'no_sysfs').mkdir()
        env['UNMW_BTRFS_SYSFS_ROOT'] = str(tmp_path / 'no_sysfs')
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
RESOLVED_PREFIX = ':white_check_mark: *Disk space issue resolved*: '
ACCEPTED = ' - new uploads are accepted'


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
    assert comment.startswith('Processing stopped - disk full: ERROR: server ') and comment.endswith(REFUSED_ROW)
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
    assert text.endswith(REFUSED_SLACK + '\nProcessing log: http://unused.test/uploads/' + summary.name)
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
    assert comment.startswith('Disk space issue resolved: INFO: server ')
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


def state_files(box):
    return [box.data / name for name in ('disk_full_summary_row.state', 'disk_full_slack_alert.state')]


def test_uploads_accepted_while_the_disk_is_still_low_is_not_resolved(full_box):
    # 2026-12-20 on tau: refused at 4.9 GB free, accepted again 3 minutes later
    # at 5.4 GB, which was reported as resolved
    box = full_box
    box.run(**FULL)
    for _ in range(3):
        box.run(**STILL_LOW)
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []
    assert len(box.disk_full_rows()) == 1 and len(box.posts('Processing stopped')) == 1
    for state in state_files(box):
        assert state.read_text().split()[0] == 'reopened'
    # still low, and full again within the hour: the same episode, nothing new
    box.run(**FULL)
    box.run(**STILL_LOW)
    assert len(box.disk_full_rows()) == 1 and len(box.posts('Processing stopped')) == 1
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []
    # no problem left: resolved, once, and it says how much is free
    output = box.run(**ENOUGH)
    (summary, row), = box.resolved_rows()
    comment = cells(row)[-1]
    assert comment.startswith('Disk space issue resolved: INFO: server ')
    assert ' has sufficient free disk space available: ' in comment and comment.endswith(ACCEPTED)
    posts = box.posts('issue resolved')
    assert len(posts) == 1 and slack_text(posts[0]).startswith(RESOLVED_PREFIX + 'INFO: server ')
    assert 'Disk space resolved Slack alert: sent' in output
    box.run(**STILL_LOW)
    box.run(**ENOUGH)
    assert len(box.resolved_rows()) == 1 and len(box.posts('issue resolved')) == 1


def test_disk_full_again_after_an_hour_of_uploads_is_news(full_box):
    box = full_box
    box.run(**FULL)
    box.run(**STILL_LOW)
    # uploads have been accepted for an hour, still below the soft limit
    for state in state_files(box):
        state.write_text('reopened {}\n'.format(int(time.time()) - 3601))
    box.run(**FULL)
    assert len(box.disk_full_rows()) == 2 and len(box.posts('Processing stopped')) == 2
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []
    # a reopened time in the future (the clock was wrong) counts as long ago
    box.run(**STILL_LOW)
    for state in state_files(box):
        state.write_text('reopened {}\n'.format(int(time.time()) + 86400))
    box.run(**FULL)
    assert len(box.disk_full_rows()) == 3 and len(box.posts('Processing stopped')) == 3


def test_failed_resolved_post_after_reopened_is_tried_again(full_box):
    box = full_box
    box.run(**FULL)
    box.run(**STILL_LOW)
    box.fail_flag.touch()
    output = box.run(**ENOUGH)
    assert 'Disk space resolved Slack alert: NOT delivered (curl exit code 7' in output
    assert (box.data / 'disk_full_slack_alert.state').read_text().split()[0] == 'reopened'
    # the summary page row was written and is not repeated
    assert len(box.resolved_rows()) == 1
    box.fail_flag.unlink()
    output = box.run(**ENOUGH)
    assert 'Disk space resolved Slack alert: sent' in output
    assert len(box.posts('issue resolved')) == 2 and len(box.resolved_rows()) == 1


def test_reopened_is_not_recorded_without_a_reported_disk_full(full_box):
    full_box.run(**STILL_LOW)
    assert not list(full_box.data.glob('disk_full_*.state'))


def test_reopened_keeps_its_first_time_and_full_within_the_hour_is_recorded(full_box):
    box = full_box
    box.run(**FULL)
    since = int(time.time()) - 3000
    for state in state_files(box):
        state.write_text('reopened {}\n'.format(since))
    box.run(**STILL_LOW)
    for state in state_files(box):
        assert state.read_text() == 'reopened {}\n'.format(since)
    # full again 50 minutes after uploads were accepted again: recorded, not reported
    box.run(**FULL)
    for state in state_files(box):
        assert state.read_text().split()[0] == 'full'
    assert len(box.disk_full_rows()) == 1 and len(box.posts('Processing stopped')) == 1
    # the next reopening starts a new hour
    box.run(**STILL_LOW)
    for state in state_files(box):
        assert state.read_text().split()[0] == 'reopened' and int(state.read_text().split()[1]) >= time.time() - 60


@pytest.mark.parametrize('bad_time', ['', '08', 'abc', '1797754860x', '1234567890123'])
def test_a_malformed_reopened_time_counts_as_long_ago(full_box, bad_time):
    box = full_box
    box.run(**FULL)
    for state in state_files(box):
        state.write_text('reopened {}\n'.format(bad_time))
    output = box.run(**FULL)
    assert 'syntax error' not in output
    assert len(box.disk_full_rows()) == 2 and len(box.posts('Processing stopped')) == 2


def test_failed_repeat_disk_full_post_keeps_reopened_and_is_tried_again(full_box):
    box = full_box
    box.run(**FULL)
    since = int(time.time()) - 3601
    for state in state_files(box):
        state.write_text('reopened {}\n'.format(since))
    box.fail_flag.touch()
    box.run(**FULL)
    assert (box.data / 'disk_full_slack_alert.state').read_text() == 'reopened {}\n'.format(since)
    assert len(box.disk_full_rows()) == 2
    box.fail_flag.unlink()
    output = box.run(**FULL)
    assert 'Disk full Slack alert: sent' in output
    assert len(box.posts('Processing stopped')) == 3 and len(box.disk_full_rows()) == 2


def test_a_state_that_cannot_be_written_keeps_the_previous_one(full_box):
    # on a full disk the state may not be writable; the reported DISK FULL must
    # survive, or the real RESOLVED is lost
    box = full_box
    box.run(**FULL)
    for state in state_files(box):
        Path(str(state) + '.new').mkdir()
    output = box.run(**STILL_LOW)
    assert 'Low disk space alerts: cannot record' in output
    for state in state_files(box):
        assert state.read_text().split()[0] == 'full'
        Path(str(state) + '.new').rmdir()
    box.run(**ENOUGH)
    assert len(box.resolved_rows()) == 1 and len(box.posts('issue resolved')) == 1
    assert not list(box.data.glob('*.state.new'))


def test_a_directory_in_place_of_the_state_file_is_not_written_into(full_box):
    box = full_box
    for state in state_files(box):
        state.mkdir()
    output = box.run(**FULL)
    assert 'Low disk space alerts: cannot record' in output
    for state in state_files(box):
        assert state.is_dir() and list(state.iterdir()) == []
    assert box.disk_full_rows() == [] and box.posts('Processing stopped') == []


def test_a_report_that_cannot_be_recorded_is_not_made(full_box):
    box = full_box
    for state in state_files(box):
        Path(str(state) + '.new').mkdir()
    output = box.run(**FULL)
    assert 'Low disk space alerts: not reported now' in output
    assert box.disk_full_rows() == [] and box.posts('Processing stopped') == []


def test_btrfs_error_with_plenty_of_free_space_is_disk_full(full_box):
    box = full_box
    box.run(FAKE_BTRFS_STATUS='ERROR', **ENOUGH)
    (summary, row), = box.disk_full_rows()
    assert 'btrfs metadata is exhausted' in cells(row)[-1]
    assert len(box.posts('Processing stopped')) == 1


def test_btrfs_warning_alone_keeps_the_episode_open(full_box):
    # 1 TB freed, but btrfs metadata still cannot grow: not resolved until the balance
    box = full_box
    box.run(**FULL)
    box.run(FAKE_BTRFS_STATUS='WARNING', **ENOUGH)
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []
    for state in state_files(box):
        assert state.read_text().split()[0] == 'reopened'
    box.run(FAKE_BTRFS_STATUS='OK', **ENOUGH)
    assert len(box.resolved_rows()) == 1 and len(box.posts('issue resolved')) == 1


def test_a_long_flapping_episode_is_reported_once(full_box):
    # the free space wobbling around the hard limit every few minutes: one DISK FULL, no RESOLVED
    box = full_box
    for _ in range(5):
        box.run(**FULL)
        box.run(**STILL_LOW)
    assert len(box.disk_full_rows()) == 1 and len(box.posts('Processing stopped')) == 1
    assert box.resolved_rows() == [] and box.posts('issue resolved') == []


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
