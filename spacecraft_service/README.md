# Selected distant spacecraft

The service helps identify spacecraft among transient candidates. A match
produces a warning only. It never vetoes a nova or submits observations.
VaST can query it from multiple hosts. Only the designated measurement
host needs the local survey archive, astronomy packages and private ledger.

**For an existing installation**, follow the [maintenance guide](OPERATIONS.md)
for shell setup, routine orbit updates, page refreshes, release checks,
daily recovery and rollback. It uses the paths in your `local_config.sh`.

## Install on the measurement host

Start in the root of a new UNMW checkout. Leave the switches off until you have
checked a release. Keep the state directory outside all CGI, public and
archive directories. Use persistent local storage with SQLite locking,
atomic rename and hard-link support. Run the worker, publisher and CGI
under the same account or arrange equivalent private directory access.
Back up the ledger, imports, stamps and releases together, including
permissions and hard links. Use the SQLite backup command for a live ledger.

The serving entry point is `spacecraft.py` next to `local_config.sh`,
`nmw_coord_lib.py` and this package. The CGI uses Python's standard library.
Do not enable CGI execution in the package subdirectory. No daemon,
outbound requests or fits run on a web request.

Use Python 3.10 or newer for the optional workers. Install a C compiler
and the GSL development package. The administrator supplies the reviewed
private seed archive separately. No camera image or orbit input is downloaded
by the installation commands. Adjust the example paths to your installation.
Use the same state directory and worker Python in `local_config.sh`.

```sh
umask 077
base=/var/lib/unmw/spacecraft
py=/var/www/spacecraft-venv/bin/python3
python3 -m venv /var/www/spacecraft-venv
"$py" -m pip install -r spacecraft_service/requirements.txt
"$py" -c 'from PIL import features; import sys; sys.exit(0 if features.check("webp") else "Pillow needs WebP support")' || exit 1
mkdir -p "$base/bootstrap"
echo "a9de2005ba89e5b17674d41cd03a6de3c6272621c4b7b0f2bd567df25877f6e6  $HOME/spacecraft-bootstrap-20261229.tar.gz" | sha256sum -c - || exit 1
tar -xzf "$HOME/spacecraft-bootstrap-20261229.tar.gz" -C "$base/bootstrap"
cc -O3 -fPIC -shared spacecraft_service/gravity.c -o "$base/gravity.so" -lgsl -lgslcblas -lm
"$py" -m spacecraft_service.manage --state "$base" init "$base/bootstrap/data"
```

Run init once. It checks the reviewed optical snapshot, MPC records and
preview pixels, then populates a private ledger. It does not activate a
release. The seed contains TTU observations through 2026 December 28.
Historical dates are useful for testing. Obtain newer astrometry before
relying on extrapolations. Recompile gravity.so after changes to gravity.c.

## Build and review

From the same checkout and shell define a convenience function.

```sh
spacecraft_admin() { "$py" -m spacecraft_service.manage --state "$base" "$@"; }
spacecraft_admin fit --kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so" --web
```

The date defaults to today in UTC. Omit `--web` for an API-only release
without a page, images or MPC files. Reserve `--date YYYY-MM-DD` for an
intentional historical build. Record the printed release identifier.
Review the fit residuals by station and visit, changes from earlier
predictions, source links and measured pairs before promotion.
For inspection point a separate local CGI configuration at
`$base/releases/ID`. A new fit does not change
the public prediction until explicitly promoted.

Use `spacecraft_admin review ID` for the private diagnostics. The fit
summaries give median and maximum radial residuals in arcseconds. The
external-only fit evaluated on the survey points is a consistency check.
Prior information and guided searches may still link the two sets.
Visit offsets are observed minus computed, east and north, in arcseconds.
Check the review flags even when the overall fit looks good. As new
observations enter the fit, check `diagnostics.longest_gap_days` for
gaps in coverage.
Coherent residuals after a gap require independent observations before
attributing them to a maneuver.

The GSL integration includes Earth harmonics through J4, rotating C22/S22,
solar and lunar perturbations, Venus, Jupiter, Saturn and solar radiation
pressure with Earth shadow. Only passive objects with an arc spanning at
least 14 days and four nights have a fitted pressure coefficient. The
Spektr-RG coefficient is fixed at a trial 0.017 m^2/kg. The daily estimates
in the review are geocentric. The fit covariance, a 20 percent pressure
change and an active spacecraft velocity change of 0.03 m/s along each
axis are diagnostics. The public API leaves calibrated uncertainty unset.
With fitted velocity changes the covariance includes correlations between
the initial state and all fitted changes. It is conditional on the assumed
times and pressure model. For a fit with impulses, the review also tests
the last change at 5, 25, 75 and 95 percent of its gap. For epochs after
the last observation, `timing_trial_as` gives the largest separation from
the chosen prediction in arcseconds. The diagnostic `search_radius_as`
adds this separation to the other allowances. It does not change the
worker's fixed association gates. Failed trials are flagged for review.

```sh
spacecraft_admin promote ID
```

Replace ID with the printed identifier. This sets `$base/current`
atomically. A new measurement during review invalidates promotion. Refit
and review the changed data. To revert to a known previous version use
`spacecraft_admin rollback PREVIOUS_ID`. Old versions remain available
on disk. Remove superseded test releases only when no active request or
rollback depends on them. Never purge the corresponding ledger or stamps.

Set the options in `local_config.sh` following `local_config.sh_example`.
Enable UNMW_SPACECRAFT_API and set UNMW_SPACECRAFT_RELEASE to the absolute
current symlink. Keep UNMW_SPACECRAFT_WEB off for queries and source
metadata only. To enable the interface, promote a release built with
`--web`, set both options to yes and run `generate_htdocs.sh`.
Use Apache access controls if the API itself is private.

Test the endpoint with a representative epoch in range before setting
`VAST_SPACECRAFT_URL` on each VaST client. No API key is needed.
Give each client a writable persistent VAST_SPACECRAFT_STATE path for
suspensions. The default is ../spacecraft_service_state.json relative to
the VaST working directory. When configured, VaST takes both Spektr
positions exclusively from this service. It logs missing predictions.
With the URL unset, standalone VaST still queries Project Pluto for
Spektr-RG. JPL Horizons remains independent. Replace the example URL below with
your public CGI URL. The sample epochs are from
2026-12-28. For a recent release, use a JD inside its current coverage
or follow the [live API checks](OPERATIONS.md#5-verify-the-public-api-web-page-and-vast).

```sh
url=https://example.org/cgi-bin/unmw/spacecraft.py
curl -fsS "$url?site=TTU&jd=2461402.57656&jd=2461402.57716"
curl -fsS "$url?site=TTU&jd=2461402.57656&format=text"
curl -fsS "$url?sources=1"
```

Use TTU for the survey or a fixed MPC station code. TTU uses the survey
GPS position at 33.74828 N, 101.95839 W, 994 m above the WGS84 ellipsoid.
The build checks the station vector against the MPC roving location to
within one metre. V36 denotes another observatory. Roving code 247 requires
coordinates in a separate MPC v line. Each TTU observation is a V/v pair.
JD is UTC mid-exposure. The response is astrometric J2000 and the two
motion components are arcseconds per minute, positive east and north.
Each release covers three days before the build date through the full
UTC day 120 days ahead. We propagate the fitted orbits at build time.
The CGI interpolates within the resulting table. For Spektr-RG, the
Project Pluto optical H state supplies the initial estimate and a Gaussian
prior. The predicted positions come from our least-squares solution,
including any fitted velocity changes. Check `sources["2019-040A"].dynamics.orbit_fit`
and the fitted counts in `collections` for the release you are using.

In JSON, `start` is inclusive and `end` exclusive, both JD UTC. A
`forecast` follows the last fitted observation. From `nominal_end`
(JD UTC) onward, `recovery: true` marks a long-range forecast. The
default limits are 14 days after the latest measurement for Spektr-R
and four days for Spektr-RG. A maneuver or a long gap can put a spacecraft
degrees from its predicted position. Check the apparent motion as well.
`uncertainty_arcsec` stays null because we have no calibrated error bound.
Plain text contains coordinates and names only.

## Routine operation

Set `UNMW_SPACECRAFT_MEASURE=yes` on the measurement host only.
Export the worker interpreter,
state, release, local Gaia DR2 directory and camera calibration paths as in
the sample config. Use the matching VaST checkout with the local catalog
utility, the reviewed camera masks and the spacecraft handoff. Both
discovery exposures and both references must be present in the normal
TTU faint pass. The factory preserves the four WCS files and source lists
in the temporary VaST working directory before further passes can replace
them. FITS files are hard-linked when possible, copied otherwise.

Only after a successful transient search does the worker forecast positions
and measure the pair. The completed report must qualify for an OK summary
row under the same rules as combine_reports.sh. This includes the candidate
limits, both processing markers and absence of any ERROR, including no
pointing shift. Install report_helpers.sh with both shell scripts. The
ordinary spacecraft identification of transient candidates during report
generation is independent of this measurement step.

The worker and VaST's standalone Spektr-R recorder use
`util/correct_qhy600_timestamps.py` from the matching VaST checkout.
Both start from the original FITS header. For eligible TTU QHY600M
long-mode exposures they forecast first at the center row and then at
the predicted row. After fitting the source they recompute the forecast
at the measured one-based detector row Y. The UTC midpoint is

    DATE-OBS + EXPTIME/2 + (0.98 + 0.000085 * (Y - 3194.5)) seconds

The displacement check, discovery previews and MPC V/v records all use
this midpoint. The fitter reads the rounded MPC date. Other exposures
keep their nominal times. The private `measure.log` records whether the
correction was applied or skipped. The ledger keeps the original camera
and nominal millisecond UTC keys. Explicitly remeasuring a pair replaces
its measurements under the same ID. Existing pairs stay unchanged until
remeasured. Raw timing fields and detector rows stay private.

For the cloud test the worker prefers the reference from the discovery
camera, since Q2 can miss stars seen by Q1. If neither matches it uses the
first reference. The same selection applies to all monitored spacecraft.

* Through 3 predicted pixels of motion, use the point or short-trail
  fit at local peaks. For longer paths up to 80 pixels, search the same
  bounded field for a unique trail and fit both ends, the local sky and
  a linear brightness gradient. When only the brightness contrast hits
  its bound, retry with a linear gradient in log brightness, keeping
  the same contrast bound. Require resolved ends with support from the
  pixels on both sides. Reject missing ends, saturation, detector defects
  and paths whose predicted midpoint misses the chord midpoint by more
  than 0.25 pixel.
* Report one position for each resolved trail at the mean of its two
  measured endpoints. The corresponding UTC is the mean of the opening
  and closing epochs at their respective rows. For this linear timing
  correction that is the corrected midpoint at the mean row. Require
  the length and direction to agree with the motion between exposures,
  accounting for each effective duration and the change in forecast rate.
* Require unrounded S/N >= 3.5 in each exposure
  and a sum of the two S/N values divided by sqrt(2) >= 5.
* When either S/N is below 5, both fitted positions must be within 6 arcsec
  of their respective forecasts. Both must reach 5 to use the full
  45 arcsec window or to search in private recovery mode (300 arcsec).
* Check the displacement vector including timing uncertainty, with no
  lower limit on sky speed. Require the fitted centroids to differ by
  at least 2.0 pixels on the physical detector. A pointing shift can
  otherwise make a single hot pixel look like a moving spacecraft.
* Keep the detector masks, bright-star and blend tests. Reject a Gaia DR2
  source through G = 19 within one pixel of either measurement. Require
  both positions to be clear of detected sources in both references.
  Apply the same checks to both measured ends of a resolved trail.
  The fitter masks catalog stars in the interior and requires sufficient
  unmasked signal. The bright-star exclusion disks cover the entire path.
* At each fixed sky position, measure a stationary profile in each reference.
  Reject if the two signed S/N values at that position sum to at least
  2.5 times sqrt(2). Test the two positions separately.

For resolved trails the pair test and orbit fit use the covariance of
the fitted midpoint, retaining the 1.5 arcsec floor in each direction.
Both keep the one-second clock uncertainty along the motion. Endpoint
coordinates and fit diagnostics remain in the private ledger.

The 80 pixel search window covers the fastest predicted Spektr-R track
in the 2027 visibility simulation with some margin. For a 20 s exposure
at 5.9 arcsec/pixel the maximum was about 74 pixels, requiring altitude
at least 15 degrees, Sun at least 12 degrees below the horizon,
declination above -39 degrees and a sunlit spacecraft. Faster passes,
different orbits and longer exposures can exceed this window. Review
the cutout size, Gaia coverage, preview scale and ledger validation
together before extending it. The physical timing correction applies
independently of trail length.

Only a unique passing pair enters the ledger. Save both MPC measurements
and four previews together. The same orbit and publication rules apply
to all accepted pairs.
Failures are logged to the private measure.log. A failed ingest leaves the
per-run directory for diagnosis. Rejected runs leave no accepted measurements.
There is no queue of isolated detections.

The private ledger and stamps do not depend on the continued existence
of any FITS file. The images are resampled onto a common sky grid with
north up and east left. The grid covers both complete trails, with marks
at the reported midpoints. For fast pairs the grid scale can increase
from 5.9 to 23.6 arcsec per grid pixel, keeping the WebP side at or below
394 display pixels. The gallery reports the actual field width. Each
has an independent contrast stretch. Use the measured magnitude for
brightness comparisons. The worker and initial import encode each cutout
once as lossless WebP. Both require Pillow with WebP support.
The browser loads only the newest thumbnails
until a pair is opened. Each earlier or later pair comes from an indexed
read in the same release. Release changes require a page reload.

Run scheduled commands from the UNMW checkout with the configured Python,
absolute paths and private logs. The following examples assume the shell
function above. They illustrate the cadence. No cron jobs are installed.

```sh
# Daily. Advance the private search independently of network access.
spacecraft_admin recover --kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so"
# Optional. Download optical leads for review.
spacecraft_admin poll
# Build for review. Omit --if-needed after code or page changes.
spacecraft_admin fit --if-needed --kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so" --web
```

Use `report COSPAR ALIAS PATH SHA256` for an optical report after checking
its original identification, station, position and residuals. Use
`optical-state 2019-040A PATH SHA256` to replace the verified Project Pluto
H state after checking its observation cutoff. These commands store original
source bytes. They never enable an orbit. Treat repeated observations,
alternate designations and changes in the observing arc with care. Link
each source used in the fit. No NORAD elements are used even for recovery.

## Handling a gap in Spektr-RG observations

A consistent offset across a visit can indicate a change of orbit.
Check the station, clock, camera offsets and predicted motion first.
Keep both positions of each accepted pair. The fit can downweight a whole
night when a single smooth orbit cannot accommodate the latest visit.
To withhold unreliable public predictions use
`spacecraft_admin policy 2019-040A --suspended yes` followed by a reviewed
build and promotion. Policy changes only affect subsequent builds.

If there is no new optical state, try a velocity change at an assumed
UTC epoch in the gap. For example, for the gap from 2026 Nov 18 to Dec 28
the following trial uses midnight on Dec 8, approximately halfway through.
This is an example assumption, not a measured burn time.

```sh
spacecraft_admin policy 2019-040A --impulse-utc 2026-12-08
spacecraft_admin fit --date 2026-12-30 --kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so" --web
spacecraft_admin review "$(cat "$base/last-build")"
```

The fitter keeps position continuous and solves jointly for the initial
state and three J2000 velocity increments per gap. Each component has
a zero-mean prior with a trial width of 0.1 m/s. This represents the net
effect of unmodeled accelerations, including possible wheel unloading.
It cannot identify a thruster firing. The public source metadata records
the assumed epochs and effective vectors. Recovery propagates the fitted
state just after the last change without adding it again.
For earlier dates use a fitted table covering those dates. A private
recovery window cannot begin before the last fitted change.

Repeat `--impulse-utc` in the same command for several gaps. Each command
replaces the list. Use ascending dates or UTC times like
`2026-12-08T12:00:00Z`, after the optical seed. Each segment must contain
at least two positions. Never split a survey pair. Use `--clear-impulses`
to go back to a continuous fit. A new verified optical state supersedes
earlier corrections. To start a new arc use `--from-utc YYYY-MM-DD`.
The import and policy commands check the remaining arc before committing
a new cutoff. If the change leaves an assumed impulse without enough
observations on either side, clear or revise the list and retry. A
single complete pair can be fitted with the prior and triggers review.
The count of observing nights uses local noon to noon at each station.

Compare the review's `continuous_fit_as`, the corrected residuals and
predictions at later epochs for several choices of time. A single night
can tightly constrain the new sky position while leaving future motion
poorly determined. Changing the assumed time also changes the regularizing
prior's effect. Avoid selecting a date solely by the smallest residual.
Check an independent later visit before restoring suspended warnings
with `--suspended no`, a new fit and manual promotion.

## Private recovery

Fresh installations search for Spektr-RG for 60 days beyond its four-day
nominal forecast. To set the same limit on an existing ledger, run
`spacecraft_admin policy 2019-040A --recovery-days 60` and rebuild.
The private search uses a 300 arcsec radius after the nominal forecast
or during suspension and 45 arcsec otherwise. These settings are independent
of the public date range.

For seasonal Spektr-R recovery the private rolling table uses the last
approved trajectory beyond the public warning interval. Its wider search
checks the same two-exposure constraints. Re-run recover after promotion.
The pressure model is an effective spin average. A large change in attitude,
solar pressure or a close lunar passage can exceed the search region.
No automatic change of the public arc or association threshold follows a miss.

## Verification

Run the regular UNMW tests and the optional astronomy tests separately.
Check a local Apache installation of the CGI before enabling the client.
The astronomy tests use the private bootstrap files and a new temporary
ledger. Set VAST to the matching VaST checkout.

```sh
python3 -B -m pytest tests test_python.py
VAST=/path/to/vast
NMW_SPACECRAFT_FIXTURE="$base" ORBIT_KERNEL="$base/bootstrap/de440s.bsp" \
 ORBIT_LIBRARY="$base/gravity.so" PYTHONPATH="$VAST/util/experimental" \
 "$py" -B -m unittest spacecraft_service.test_measure spacecraft_service.test_sources \
 spacecraft_service.test_preview_stamps spacecraft_service.test_orbit spacecraft_service.test_dynamics
# With playwright-core installed, set CHROME to the browser executable.
node spacecraft_service/browser.cjs http://127.0.0.1:8000/cgi-bin/unmw/spacecraft.py
(cd "$VAST" && bash util/examples/test_spacecraft.sh && python3 util/examples/test_spacecraft_service.py)
```
