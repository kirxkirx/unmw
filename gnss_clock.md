# Nightly GNSS clock check

Use `gnss_clock.py` in UNMW to compare exposure times with the passage of
GNSS satellites across solved images. It compares the measured delays
on eligible TTU frames with [VaST's QHY600 timing correction](https://github.com/kirxkirx/vast/blob/master/util/correct_qhy600_timestamps.md).
It also measures a constant delay on other cameras. The check leaves
images and light curves unchanged.

## Nightly report

Use Python 3.10 or newer with NumPy, SciPy, Astropy and a timezone database.
Install Pillow with WebP support to include image cutouts. Without it the
report still shows the measurements and indicates why the images are missing.
The UNMW spacecraft worker environment already supplies the Python packages.
Build VaST and install its Gaia DR2 catalog locally. The command uses
`lib/catalogs/local_star_catalog` and defaults to `lib/catalogs/gaia_dr2`.
Pass `--gaia /path/to/gaia_dr2` to override the catalog directory.

Run from the UNMW checkout. Set `PYTHONPATH` to the same VaST
`util/experimental` directory used by the [spacecraft worker](spacecraft_service/README.md).
The timing model and the default Gaia directory come from that checkout.
Update VaST first if it lacks `util/correct_qhy600_timestamps.py` or
`util/experimental/spacecraft_trails.py`.

To check the UNMW work directory before archiving, run

```sh
VAST=/path/to/vast
PYTHONPATH="$VAST/util/experimental" python3 gnss_clock.py \
    --html "$HOME/gnss/latest.html" /data_ssd/NMW-TexasTech/workdir
```

For an archived night use the local evening date.

```sh
PYTHONPATH="$VAST/util/experimental" python3 gnss_clock.py \
    --night 2026-02-21 --html "$HOME/gnss/2026-02-21.html" /mnt/nmwttu1/NMW-TexasTech_archive
```

Supply individual plate-solved FITS files, a flat archive or the UNMW
work directory with its img_YYYY-MM-DD_* job subdirectories. Multiple
inputs are allowed. The default interval is noon yesterday through noon
today in America/Chicago, based on DATE-OBS in UTC. Run after observations
end. With cron supporting CRON_TZ, adapt the interpreter, checkout and
data paths to the host. This example runs at 09:00 local time.

```cron
CRON_TZ=America/Chicago
0 9 * * * PYTHONPATH=/path/to/vast/util/experimental OPENBLAS_NUM_THREADS=1 /var/www/spacecraft-venv/bin/python3 /path/to/unmw/gnss_clock.py --html "$HOME/gnss/latest.html" /data_ssd/NMW-TexasTech/workdir
```

The report is a single HTML file. Once the dependencies load, a failed
measurement also replaces the previous report and explains the error.
Check the night at the top and the command exit status. No report is
submitted and no calibration is changed. The check is independent of
the transient search.

The program caches [ESA orbit products](https://navigation-office.esa.int/products/gnss-products/)
and [IERS Earth orientation](https://datacenter.iers.org/data/9/finals2000A.all)
under `~/.cache/vast-gnss`. A failed IERS refresh gives a warning and
nonzero exit status. Measurements still run with cached data covering
the night if the predictions are at most 30 days ahead of observations.
For offline replay pass `--sp3 FILE.sp3.gz`
and `--iers finals2000A.all`. The SP3 file must use GPS time and cover the
entire observing interval. With only --sp3, the program uses Astropy's
bundled Earth orientation data. For a different site, check SITELONG,
SITELAT and SITEELEV or supply `--site EAST_DEG LAT_DEG HEIGHT_M` using
ellipsoidal height. The TTU site uses the same coordinates as the MPC
roving records. The times must be UTC exposure commands or starts.

The program predicts topocentric trails with light travel time, Earth
rotation, polar motion and differential stellar aberration. It registers
stars against Gaia, masks field stars, fits the trail profile and measures
both ends separately and jointly. A positive opening delay means the
exposure started after DATE-OBS. The closing delay is relative to
DATE-OBS + EXPTIME. For TTU it compares each end to its own detector row.
The report also fits a row slope independently when at least five trails
from two satellites span over 40 percent of the height. A constant delay
is estimated for other cameras. MAD is the median absolute deviation.
A single trail can suggest an offset but cannot establish a clock drift.

Open **Inspect trail cutouts** to see the measured trails. The cyan circle
marks the opening edge and the orange square the closing edge. Hover over
an image or focus it with the keyboard to hide the markers. The cutouts
use detector orientation with FITS Y increasing upwards. The compass uses
the local plate solution. Each HTML file contains its own contrast-scaled
WebP images so you can inspect the night after deleting the input frames.
Keep dated reports if you want to retain more than the latest night.

## Interpreting the accuracy

For a steady point source in a normal TTU 20 s exposure, the measured
timing accuracy after correction is about **0.05 s RMS**. The fixed row
law was tested on Dec 11 and 16, 2026 UTC, two nights held out of the
calibration. The 69 usable trails in 67 exposures gave 46 ms RMS, 27 ms
median absolute residual and 92 ms at the 95th percentile. Q1 and Q2
each gave about 46 ms RMS. The check includes orbit, plate and trail
measurement errors. It does not bound rare clock jumps, very short
flashes or changes to acquisition software. The same correction applies
to every supported long-mode duration. The optical test used 20 s.

The nightly RMS includes any clock offset remaining after applying the
fixed correction. The report shows the 95th percentile of absolute
residuals for samples of at least 20 trails. Repeated observations in a
night may share clock and orbit errors. Rounding a date to six decimals
of a day for MPC adds at most 43.2 ms of rounding error.

The standard search window runs from -1.4 to +1.8 s. If a clock error of
several seconds is suspected, use e.g. `--delay 4` to shift that window
by +4 s. Short, clipped, faint or confused trails may be unusable. A night
without usable trails provides no timing measurement.

## Regression data

The UNMW checkout includes four files under `tests/fixtures/gnss/`
(about 333 KiB together). The tests need the matching VaST Python
modules. They run offline without a compiled VaST, a local catalog or
full-frame images. The tests verify the timing measurements as well as
the independent VaST spacecraft trail fit on both real trails.

From the UNMW checkout, run

```sh
VAST=/path/to/vast
PYTHONPATH="$VAST/util/experimental" OPENBLAS_NUM_THREADS=1 \
    python3 -m unittest -v tests.gnss_clock_checks tests.gnss_trails_checks
```

Ubuntu CI runs these tests in the Python 3.12 scientific job against the
same VaST checkout as its end-to-end test.

R20 and E36 are unresampled 330 x 330 pixel crops from NMW-TexasTech
exposures on 2026-02-22 UTC. The WCS is shifted to the crop. XORGSUBF
and YORGSUBF are zero-based offsets into the original detector.

* R20 comes from wcs_fd_Gem-02-Q1b1x1_2026-02-21_22-52-50_20.00sec_-15.00C_LIGHT_0178.fits
* E36 comes from wcs_fd_Crt-02-Q2b1x1_2026-02-22_00-02-05_20.00sec_-15.00C_LIGHT_0199.fits

Each GAIA extension contains RA, Dec and G for nearby stars from
[Gaia DR2](https://www.cosmos.esa.int/web/gaia/dr2), produced by ESA's
Gaia mission and the Gaia Data Processing and Analysis Consortium (DPAC).
The orbit fixture keeps the R20 and E36 positions and time records from
[ESA's final multi-GNSS product for day 053 of 2026](https://navigation-office.esa.int/products/gnss-products/2407/ESA0MGNFIN_20260530000_01D_05M_ORB.SP3.gz).
The IERS fixture contains MJD 61091 through 61399 of finals2000A.all,
including the first prediction row required by Astropy's IERS-A reader.
