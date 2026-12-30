"""Small offline excerpts from the Project Pluto formats used by the worker."""
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from spacecraft_service import sources


STATE = b"""# Made by eph2tle, compiled Jan 11 2026 20:52:57
# Ephemeris start:  1 Jan 2026  0:00:00
# Times are all TDT
# Orbital elements:  2019-040A = NORAD 44432 = Spektr-RG
# 116 of 381 observations 2025 Dec. 9-2026 Feb. 8; mean residual 0".493/0.99 sigmas
# 235 of 318 observations 2026 Sept. 1-Nov. 2; mean residual 0".393/0.84 sigmas
# MJD 61347.000000 (2026 Nov  3  0:00)
2019-040A = NORAD 44432 = Spektr-RG
1 44432U 19040A   26306.99919926 +008BSUE4 +00NAGSCT +008094NTH 32292
2 44432                          -0001D294 +0000Q6LW +0000RW5K     07
# MJD 61348.000000 (2026 Nov  4  0:00)
"""
ROW = "     C46RTU1*1C2026 11 10.27965205 01 13.430+20 14 19.60   ~BA7o 20.24GVNEOCP703"
REPORT = (f'<pre> <a name="ast"></a>\n Astrometry: \n'
          f'<a href="#r001">{ROW[:12]}</a>{ROW[12:77]}<a href="#stn_703">703</a>\n'
          f'{ROW[:64]}x{ROW[65:]}\n'
          f'{ROW[:25]}<code class="neocp">redacted</code>M22\n'
          f'<a name="stations"></a></pre>').encode()
INDEX = b"""<a name="removed"></a><pre>
C46RTU1 is not a minor planet (2026 Nov. ??.?? UT) = 2019-040A = Spektr-RG
A11JwIW is not a minor planet (2026 Nov. ??.?? UT) = 2011-037A = Spektr-R
ZV29964 was not a minor planet (2026 Nov. 03.67 UT) = 2011-037H
A11BAD1 was not a minor planet (2026 Nov. 03.67 UT) = 2011-037AA
A11OLD1 was not a minor planet (2018 Nov. 03.67 UT) = 2011-037A
</pre>"""


class OpticalTest(unittest.TestCase):
    def test_report(self):
        self.assertEqual(sources.report(REPORT, 'C46RTU1'), [ROW])
        for bad in (REPORT.replace(b'10.279652', b'99.279652'), REPORT[:-14],
                    REPORT.replace(b'20 14 19', b'90 14 19'), REPORT.replace(b'C46RTU1', b'C46RTU2')):
            with self.assertRaises(ValueError):
                sources.report(bad, 'C46RTU1')

    def test_state(self):
        h = sources.optical_state(STATE)
        self.assertEqual(h['source'], 'https://www.projectpluto.com/tles/19040a26.tle')
        self.assertEqual(h['source_sha256'], hashlib.sha256(STATE).hexdigest())
        self.assertEqual(h['mjd_tt'], 61347)
        self.assertEqual(h['observations_through'], '2026-11-02')
        self.assertAlmostEqual(h['position_km'][1], 1408301.453)
        self.assertAlmostEqual(h['velocity_km_s'][0], -0.2289064)
        for bad in (STATE.replace(b'NTH', b'NT0'), STATE.replace(b'BSUE4', b'BSUE7'),
                    STATE.replace(b'TDT', b'UTC'), STATE.replace(b'44432', b'44431'),
                    STATE.replace(b'Nov. 2;', b'Nov. 31;')):
            with self.assertRaises(ValueError):
                sources.optical_state(bad)

    def test_leads(self):
        self.assertEqual(sources.leads(INDEX, 2027), {'C46RTU1':'2019-040A', 'A11JwIW':'2011-037A'})

    def test_poll(self):
        calls = []
        def fetch(request, timeout):
            url = request.full_url
            calls.append(url)
            if request.get_header('If-none-match') == '"1"':
                raise HTTPError(url, 304, 'unchanged', {}, None)
            data = {sources.INDEX: INDEX, sources.OPTICAL.format(26): STATE,
                    sources.REPORT.format('C46RTU1'): REPORT}.get(url)
            if not data:
                raise HTTPError(url, 404, 'missing', {}, None)
            answer = io.BytesIO(data)
            answer.geturl = lambda: url
            answer.headers = {'ETag':'"1"'}
            return answer

        with tempfile.TemporaryDirectory() as work, patch.object(sources, 'urlopen', fetch), \
                patch.object(sources.time, 'time', return_value=100000) as now, patch('builtins.print'):
            root = Path(work)
            sources.poll(root, 2026)
            for data in (REPORT, STATE, INDEX):
                self.assertEqual((root/'leads'/hashlib.sha256(data).hexdigest()).read_bytes(), data)
            self.assertIn(sources.REPORT.format('A11JwIW'), calls)
            calls.clear()
            now.return_value += 3600
            sources.poll(root, 2026)
            self.assertFalse(calls)
            now.return_value += sources.DAY
            sources.poll(root, 2026)
            self.assertEqual(calls.count(sources.INDEX), 1)
            self.assertEqual(calls.count(sources.REPORT.format('C46RTU1')), 0)
