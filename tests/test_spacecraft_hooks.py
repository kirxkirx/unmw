"""Exercise the upload lifecycle and landing page in isolated UNMW trees."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from bs4 import BeautifulSoup

from tests.test_roof_closed_alert import (
    AutoprocessSandbox, _run_combine_reports, _summary_rows, ok_report, write_executable,
)


REPO = Path(__file__).resolve().parents[1]


def test_spacecraft_navigation(tmp_path):
    shutil.copyfile(REPO / 'generate_htdocs.sh', tmp_path / 'generate_htdocs.sh')
    shutil.copytree(REPO / 'move_to_htdocs', tmp_path / 'move_to_htdocs')
    target = tmp_path / 'web'
    target.mkdir()
    config = tmp_path / 'local_config.sh'
    for api, web in [('', ''), ('yes', 'yes'), ('yes', 'no'), ('no', 'yes')]:
        if api:
            config.write_text('export UNMW_SPACECRAFT_API="{}" UNMW_SPACECRAFT_WEB="{}"\n'.format(api, web))
        subprocess.run(['bash', 'generate_htdocs.sh', str(target)], cwd=tmp_path, check=True,
                       timeout=10, env={'PATH': os.environ['PATH']})
        index = (target / 'index.html').read_text()
        assert 'Monitored sources' in index and 'Reference images' in index
        page = BeautifulSoup(index, 'html.parser')
        enabled = api == web == 'yes'
        for section in ('header nav', 'main .entry h2'):
            links = page.select(section + ' a[href="/cgi-bin/unmw/spacecraft.py"]')
            assert [link.get_text(strip=True) for link in links] == (['Selected distant spacecraft'] if enabled else [])
        assert ('spacecraft ephemerides' in page.main.get_text()) == enabled


@pytest.fixture
def pipeline(tmp_path):
    job = AutoprocessSandbox(tmp_path)
    shutil.copyfile(REPO / 'report_helpers.sh', job.unmw / 'report_helpers.sh')
    for key in list(job.env):
        if key.startswith(('UNMW_SPACECRAFT_', 'VAST_SPACECRAFT_')):
            del job.env[key]
    state = tmp_path / 'private state'
    state.mkdir(mode=0o700)
    (tmp_path / 'release').mkdir()
    (tmp_path / 'current').symlink_to('release')
    job.env.update(UNMW_SPACECRAFT_STATE=str(state), UNMW_SPACECRAFT_MEASURE='yes',
                   UNMW_SPACECRAFT_RELEASE=str(tmp_path / 'current'), UNMW_SPACECRAFT_PYTHON=sys.executable,
                   UNMW_SPACECRAFT_RUN='stale', UNMW_SPACECRAFT_HOOK='old_hook', UNMW_SPACECRAFT_LOG='old_log')
    worker = job.unmw / 'spacecraft_service' / 'worker.py'
    worker.parent.mkdir()
    worker.write_text("""import json, os, sys
from pathlib import Path
run = Path(os.environ['UNMW_SPACECRAFT_RUN'])
if sys.argv[1] == '--capture':
    (run / 'cwd').write_text(str(Path.cwd()))
else:
    assert (run / 'cwd').read_text() == str(Path.cwd())
    assert Path('transient_report/index.html').is_file()
print(json.dumps([sys.argv[1:], str(run), run.stat().st_mode & 0o777]))
if os.environ.get('FAIL_FINISH') and sys.argv[1] == '--finish':
    sys.exit(1)
""")
    factory = tmp_path / 'vast' / 'util' / 'transients' / 'transient_factory_test31.sh'
    write_executable(factory, """
if [ -n "$UNMW_SPACECRAFT_HOOK" ]; then
 "$UNMW_SPACECRAFT_PYTHON" "$UNMW_SPACECRAFT_HOOK" --capture field ref1 ref2 new1 new2 >> "$UNMW_SPACECRAFT_LOG" || exit 1
elif [ -n "$UNMW_SPACECRAFT_RUN$UNMW_SPACECRAFT_LOG" ]; then
 exit 1
fi
cp "$UNMW_TEST_FAKE_REPORT" transient_report/index.html
exit "${TEST_FACTORY_EXIT:-0}"
""")
    return job, state


@pytest.mark.parametrize('condition, verdict', [
    ('ok', 'ok'), ('late_error', 'error'), ('no_shift', 'error'),
    ('incomplete', 'failed'), ('nonzero', 'failed'), ('empty', 'failed'),
])
def test_finish_after_verdict(pipeline, condition, verdict):
    job, state = pipeline
    report = ok_report(2461402.5)
    if condition == 'late_error':
        report += 'ERROR processing example field'
    elif condition == 'no_shift':
        report += 'ERROR: no shift applied between second-epoch images!'
    elif condition == 'incomplete':
        report = report.replace('Processing complete!', 'Incomplete')
    elif condition == 'nonzero':
        job.env['TEST_FACTORY_EXIT'] = '1'
    elif condition == 'empty':
        report = ''
    else:
        # Even a broken optional ingest must leave a good survey run intact.
        job.env['FAIL_FINISH'] = 'yes'
    job.run(report)
    log = state / 'measure.log'
    capture, finish = [json.loads(line) for line in log.read_text().splitlines()]
    assert log.stat().st_mode & 0o077 == 0
    assert capture[0] == ['--capture', 'field', 'ref1', 'ref2', 'new1', 'new2']
    assert Path(capture[1]).parent == state and Path(capture[1]).name.startswith('run.')
    assert capture[2] == 0o700
    assert finish == [['--finish', verdict], capture[1], 0o700]
    assert ' ' + verdict + ' results_' in (job.data / 'transient_search_verdicts.txt').read_text()


@pytest.mark.parametrize('case, expected', [
    ('warning', 'ok'), ('missing_fields', 'error'), ('missing_count', 'error'),
    ('too_many_unidentified', 'error'), ('total_limit', 'error'),
    ('relaxed_limit', 'ok'), ('exempt', 'ok'), ('override', 'error'),
    ('no_shift', 'error'),
])
def test_spacecraft_verdict_matches_summary_row(pipeline, tmp_path, case, expected):
    job, state = pipeline
    field = 'Sco-04-Q1b1x1' if case == 'exempt' else 'Pup-02-Q2b1x1'
    html = ok_report(2461402.5, field=field)
    settings = {}
    if case == 'warning':
        html += 'WARNING: cloud check\n'
    elif case == 'no_shift':
        html += 'ERROR: no shift applied between second-epoch images!\n'
    elif case == 'missing_fields':
        html = html.replace('Processing fields', 'Fields')
    elif case == 'missing_count':
        html = html.replace('Found 0 unidentified', 'Missing count')
    elif case in ('too_many_unidentified', 'exempt'):
        html = html.replace('Found 0 unidentified', 'Found 40 unidentified')
    elif case == 'override':
        settings['MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST'] = '2'
        html = html.replace('Found 0 unidentified', 'Found 2 unidentified')
    else:
        count = 19 if case == 'relaxed_limit' else 20
        html = html.replace('Found 0 unidentified', f'Found {count} unidentified')
        html += '<script>printCandidateNameWithAbsLink()</script>\n' * 120
    # The cron job can reject a completed report even without a literal
    # ERROR. Compare the actual summary status with the worker invocation.
    job.env.update(settings)
    job.run(html)
    finish = json.loads((state / 'measure.log').read_text().splitlines()[-1])
    assert finish[0] == ['--finish', expected]
    summary = tmp_path / 'summary'
    summary.mkdir()
    unmw, data, env = _run_combine_reports(summary, html)
    env.update(settings)
    subprocess.run(['bash', str(unmw / 'combine_reports.sh')], cwd=summary,
                   env=env, capture_output=True, text=True, timeout=120, check=True)
    page, = [path for path in data.glob('*_summary.html') if 'results_' in path.read_text()]
    row, = _summary_rows(page)[1]
    assert f"class='status-{expected}'" in row


@pytest.mark.parametrize('setting', ['MEASURE', 'RELEASE', 'PYTHON', 'STATE'])
def test_disabled_or_invalid_settings_clear_inherited_hooks(pipeline, setting):
    job, state = pipeline
    job.env.pop('UNMW_SPACECRAFT_' + setting)
    job.run(ok_report(2461402.5))
    assert not list(state.iterdir())
    assert ' ok results_' in (job.data / 'transient_search_verdicts.txt').read_text()
