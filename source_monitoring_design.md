# Source monitoring: design + implementation plan

## 1. Overview

A source is added to the monitoring list by its equatorial coordinates
(`HH:MM:SS.SS +DD:MM:SS.S`) and a name (spaces, upper/lowercase English
letters, digits, `+` and `-`). On the first update run after the addition the
source's lightcurve is backfilled from the long-term image archive and from
the recent `uploads/img_*` directories; afterwards, every successful
`autoprocess.sh` run of a field containing the source appends new
measurements. Each source has:

- a plain three-plus-one-column ASCII lightcurve (`JD(UTC) mag err camera`),
- an upper-limits file (`JD limit_mag camera`),
- an AAVSO Extended Format file including the upper limits as fainter-than
  records,
- an HTML page with the lightcurve plot (same rendering machinery and style
  as the archive forced photometry pages) and links to the data files,

plus one central page listing all monitored sources.

NO JSON anywhere in this feature: the master list, the per-source info file
and the measurement ledger are all plain ASCII.

## 2. Decisions fixed by the user (2026-07-06)

1. Master list is an ASCII file in the calibration folder:
   `$NMW_CALIBRATION/monitoring_list.txt` (next to `neverexclude_list.txt`).
2. Adding sources is server-side only: edit `monitoring_list.txt` by hand,
   then run `monitoring_update.py --reconcile`. That is the whole workflow -
   there is NO add-wrapper command (rejected as redundant by the user) and
   no web form, no auth. `monitoring_list.txt` is the SINGLE source of truth
   for every source's name and coordinates; the registry never duplicates
   them.
3. Updates run from `autoprocess.sh`, on successful (report OK) runs only.
   A run whose report contains any processing ERROR line (the nightly
   summary's own red-row test, no fatal/non-fatal distinction), whose report
   is missing or incomplete, or whose factory exited with an error is
   rejected: its measurements are never published, and the factory itself
   does not measure the monitored positions on a field that raised an ERROR
   earlier in the same run. (2026-10-02, user: "the manual run should
   honour the factory's verdict") The images of a rejected run are recorded
   in the ledgers as processed-and-rejected (status `run_error`), and the
   verdict of every run is kept in `transient_search_verdicts.txt` (section
   6.5), so the manual modes never measure them either.
4. Multi-camera sources produce ONE combined lightcurve; the camera name is
   the fourth column of the ASCII lightcurve file and appears in the AAVSO
   records.
5. Upper limits are included (ASCII upper-limits file, plotted, and reported
   in the AAVSO file as fainter-than records per the AAVSO documentation);
   `edge` / `saturated` / `bad_region` measurements are excluded from all
   published products. `edge` covers positions off the frame, positions
   whose sky annulus does not fit, and positions closer than
   `MONITORING_EDGE_MARGIN_PIX` (default 100) pixels to a frame edge, in
   both the nightly factory measurements and the backfill.
6. No nightly averaging: every image yields its own point.
7. Archive backfill happens only on the source's first update run.
8. One AAVSO OBSCODE for everything, overridable via `local_config.sh`
   (`AAVSO_OBSCODE`); `util/format_lightcurve_AAVSO.sh` in VaST must honor
   the same variable.
9. Monitoring measurements always run with
   `FORCED_PHOTOMETRY_AIRMASS_ZEROPOINT=yes`.
10. No retirement mechanism for now: a source removed from
    `monitoring_list.txt` simply stops being updated; its directory and page
    remain frozen in place.
11. NO lazy/opportunistic reconcile (user, 2026-07-06): the archive backfill
    and any recent-images reprocessing run ONLY when triggered manually from
    the command line. The per-run hook operates exclusively on sources that
    already have a registry directory; on a fresh install with a populated
    `monitoring_list.txt`, uploads trigger nothing for monitoring until the
    admin runs the reconcile once. This avoids the fresh-install hot mess of
    every incoming upload racing to start (or queue behind) heavy backfills.
12. The recent-images rescan must be able to process ALL `img_*` directories
    regardless of their number or age - no window cap, no image-count cap.
    It is a command-line tool, not a CGI, so there is no rush and no need
    for limits.
13. An image excluded by hand is excluded for EVERY monitored source on it,
    and the decision is kept, so a source added later that falls on the
    image gets it excluded too (2026-10-05, user request). There is no
    per-source exclusion of a FRAME any more (section 6.6). (2026-12-10:
    the per-source publication filters of section 6.7 are rules of one
    source - a camera or field it is blended or vignetted on, a largest
    usable aperture - not verdicts on frames, and do not change this.)
14. (2026-12-10, user request, for blended sources like BL Lac) Every new
    measurement records its geometry - the aperture diameter and the
    aperture centre, in pixels - and a source may get an aperture-diameter
    limit in pixels: ANY measurement made with a larger aperture is
    rejected, detection or upper limit alike, because the aperture then
    takes in light from the blended neighbour. Measurements made before the
    geometry was recorded stay published (aperture unknown). A source may
    also exclude whole cameras or fields (section 6.7).
15. (2026-12-10, user request) The image of a lightcurve point can be
    inspected with the measurement aperture overlaid, through an on-demand
    CGI linked from the image name on the source page; the lightcurve data
    stay plain files. Images no longer on disk get no link (section 6.8).

## 3. Master list format

`$NMW_CALIBRATION/monitoring_list.txt`, one source per line:

```
HH:MM:SS.SS +DD:MM:SS.S Source Name With Spaces
# comment lines and blank lines are ignored
20:00:05.12 +19:59:52.3 V0615 Vul
17:55:00.01 -21:22:42.4 N Sgr 2020 N4
```

- First two whitespace-separated tokens are RA and Dec (sexagesimal, signed
  Dec); everything after them is the display name.
- Name charset validation: `[A-Za-z0-9+.()= _-]` - letters, digits, spaces,
  `+`, `-`, `.`, `_`, `(`, `)` and `=` (dot/underscore and later parentheses
  and the equals sign added by user request; the dot lets survey names with
  decimal coordinates, e.g. `ASASSN-V J010901.57+471816.4`, be pasted
  verbatim, and the 2026-07-07 additions allow AAVSO-style blazar aliases
  like `QSO B1420+326 - blazar (AAVSO name)` and `AU CVn = 1308+326 - blazar`). Leading/trailing
  whitespace and trailing dots are trimmed. Lines failing coordinate or name
  validation are reported to the update log and skipped, never fatal.
  Note that since whitespace maps to `_` in the id, the names `V0615 Vul`
  and `V0615_Vul` produce the SAME id: if both appear as separate list
  lines, the second is refused by the id-collision check (logged) - which is
  the intended behavior, they would be the same directory.

Sanitization examples (whitespace runs collapse to a single `_`; everything
else passes through - the charset is already filesystem- and URL-safe, and a
literal `+` or `.` is legal in a URL path):

```
N Sgr 2020 N4                   -> monitoring/N_Sgr_2020_N4/
V0615 Vul                       -> monitoring/V0615_Vul/
TCP J15030519+2202041           -> monitoring/TCP_J15030519+2202041/
OGLE-BLG-RRLYR-00001            -> monitoring/OGLE-BLG-RRLYR-00001/
ASASSN-V J010901.57+471816.4    -> monitoring/ASASSN-V_J010901.57+471816.4/
Nova  Sgr   2026 (double space) -> monitoring/Nova_Sgr_2026/
```

Page URL: `$URL_OF_DATA_PROCESSING_ROOT/monitoring/<source_id>/index.html`
with `lightcurve.dat`, `upperlimits.dat`, `lightcurve_aavso.txt` and
`lightcurve.png` next to it; the central page is
`$URL_OF_DATA_PROCESSING_ROOT/monitoring/index.html`. Note that ids are
case-sensitive (Linux directories): `V0615 Vul` and `v0615 VUL` would be two
different sources; the reconcile warns on case-insensitive near-duplicates.
- `NMW_CALIBRATION` is resolved exactly like `transient_factory_test31.sh`
  does (`$HOME/nmw_calibration`, `/dataX/cgi-bin/unmw/uploads/nmw_calibration`,
  `/home/apache/nmw_calibration`, `/var/www/nmw_calibration`, first existing;
  env `NMW_CALIBRATION` wins).

## 4. On-disk registry (all ASCII)

```
uploads/monitoring/                          registry root
uploads/monitoring/index.html                central page (derived)
uploads/monitoring/<source_id>/
    measured_images.txt                      the measurement ledger (the ONLY primary data)
    backfill_done                            empty marker file (initial backfill completed)
    detection_threshold.txt                  optional manual detection threshold (--set-detection-threshold)
    publication_filters.txt                  optional publication filters (section 6.7)
    lightcurve.dat                           derived: JD mag err camera
    upperlimits.dat                          derived: JD limit_mag camera
    lightcurve_aavso.txt                     derived: AAVSO Extended incl. fainter-thans
    lightcurve.png, lightcurve.eps           derived plot
    index.html                               derived page
uploads/.monitoring_locks/                   flock files (per source + one global)
uploads/monitoring_excluded_frames.txt       frames excluded by hand, for every source (section 6.6)
```

`<source_id>` = display name with whitespace runs replaced by `_`, restricted
to `[A-Za-z0-9+.()=_-]` (dot, parentheses and equals allowed, see section 3); the id is the join key
back to the `monitoring_list.txt` line, which remains the only home of the
name and coordinates. The reconciler refuses a new list line whose id
collides with an existing different source (logged, skipped) and warns on
case-insensitive near-duplicates.

There is deliberately NO per-source metadata file: name and coordinates are
always read from `monitoring_list.txt` (so a coordinate typo is fixed by
editing the list - the next measurements simply use the corrected position),
and the existence of the registry directory itself means "activated on this
machine". A source whose line disappears from the list keeps its directory
and page frozen (no-retirement decision), with the page noting that the
source is no longer in the list.

The `backfill_done` empty marker replaces any completion flag: `--reconcile`
skips sources whose marker exists, and an interrupted backfill is resumable -
rerun `--reconcile`, the marker is absent, enumeration repeats and the
ledger's basename dedup skips the already-measured images.

There is also NO covering-fields cache: the pre-factory prep decides whether
an activated source falls on the field being processed with one direct
`sky2xy` call per source against a freshly unpacked frame (a second or two
for tens of sources), which cannot go stale when the reference set changes.

`measured_images.txt` — the append-only ledger, one line per measured image:

```
# image_basename JD mag err status camera [aperture_pix x_pix y_pix]
wcs_fd_068_2024-10-30_16-24-33_002.fts 2460614.18507 12.3450 0.0210 detection STL-11000M
wcs_fd_068_2024-10-30_16-25-26_003.fts 2460614.18571 17.5000 99.0000 upperlimit STL-11000M
wcs_068_2022-8-29_19-6-38_001.fts 2459821.29123 99.0000 99.0000 edge STL-11000M
wcs_fd_Cyg-07-Q2b1x1_2026-12-09_21-42-40_20.00sec_-4.90C_LIGHT_0165.fits 2461384.65475157 12.8267 0.0292 detection TTUQ2b1x1 5.0 3292.406 575.554
```

An upper limit carries its limiting magnitude and the error 99.0000; a row
without a measured value carries 99.0000 99.0000. Since 2026-12-10 a row of
an actual measurement carries three more columns, the geometry of the
measurement: the aperture diameter and the aperture centre (x, y) in pixels
of the measured frame (`na` for a value that is not known); rows written
before - and the rows of images recorded without measuring them - keep six
columns, which every reader accepts. A row that replaces a `run_error` row
replaces its geometry too.

- The ledger records EVERY attempted image (including excluded statuses) so
  an image is never re-measured: dedup key = image basename with a trailing
  `.fz` stripped. This makes archive/recent overlaps and upload reprocessing
  self-deduplicating. The one exception: a `run_error` row is replaced by
  the measurement of a later reprocessing run of the image that succeeds
  (`--ingest` only; the manual modes never re-measure it).
- All published files (`lightcurve.dat`, `upperlimits.dat`,
  `lightcurve_aavso.txt`, plot, pages) are REBUILT from the ledger after
  every append, sorted by JD, via temp-file + atomic rename. `detection`
  rows go to `lightcurve.dat` and AAVSO magnitudes; `upperlimit` rows go to
  `upperlimits.dat` and AAVSO fainter-thans. Everything else is excluded
  from the published products and, except `edge` (the image does not cover
  the source), listed in `excluded_measurements.dat` and the page's
  "excluded" table with a reason:
  - `cloudy` (the frame-quality cloud check at ingest), `manual` (a frame
    excluded by hand with `--exclude-measurement`, for every source on it,
    section 6.6) and the within-visit consistency check keep the measured
    value;
  - `bad_region`, `saturated`, `nan_pixel`, `calib_fail`, `fail`,
    `tool_fail`: no measurement could be made (99.0000 99.0000);
  - `bad_wcs` (TAN-only plate solution of a wide field) and
    `no_nearby_stars` (no stars detected within 0.5 deg of the position):
    the frame-level checks of VaST's `util/forced_photometry`, which both
    measuring paths turn on (`FORCED_PHOTOMETRY_FRAME_CHECKS=yes`); the
    measured value is kept but means nothing;
  - `run_error`: the image belongs to a rejected transient-search run
    (section 6.5); the factory's measured value is kept when there was one.
- Camera token = `CAMERA_SETTINGS` value (`Stas`, `STL-11000M`, `TTUQ1b1x1`,
  ...), derived per image via `camera_settings_for_path()` with an
  INSTRUME-header fallback for archival paths that do not carry the token.

## 5. Data products

### 5.1 ASCII lightcurve

`lightcurve.dat`: `# JD(UTC) mag err camera` header, rows
`%.5f %.4f %.4f %s` sorted by JD. The camera token contains no spaces, so
the file remains trivially awk-parseable. `upperlimits.dat`:
`# JD(UTC) limit_mag camera`, rows `%.5f %.4f %s`.

The plot renderers read these files directly: both the matplotlib reader
(`_read_numeric_columns` parses only the leading numeric columns and
ignores trailing tokens - verified) and VaST's `lib/lightcurve_png`
tolerate the trailing camera column, so no projection files are needed.
Rendering itself is the existing `render_lightcurve_plots()` from
`nmw_forced_phot_lib.py` - identical style to the archive forced
photometry pages, upper limits included.

### 5.2 AAVSO Extended Format file

`lightcurve_aavso.txt`, following the conventions of VaST's
`util/format_lightcurve_AAVSO.sh` and the AAVSO Extended Format
specification (to be re-verified against the online AAVSO documentation at
implementation time, specifically the fainter-than convention):

```
#TYPE=EXTENDED
#OBSCODE=<from AAVSO_OBSCODE, see 5.3>
#SOFTWARE=VaST <version> + unmw source monitoring
#DELIM=,
#DATE=JD
#OBSTYPE=CCD
<NAME>,<JD .4f>,<mag .3f>,<err .3f>,CV,NO,STD,ENSEMBLE,na,na,na,na,na,na,<camera comment string>
```

- Fainter-than records: magnitude field is the limit preceded by `<`
  (e.g. `<17.500`) and the uncertainty field is `na` - the standard AAVSO
  fainter-than convention (verify the current wording of the spec online
  before finalizing).
- FILT=CV for all NMW cameras (unfiltered CCD with V zero point), MTYPE=STD,
  CNAME=ENSEMBLE (the zero point is fitted to many catalog stars), the
  remaining comparison/check fields `na`.
- NOTES = the per-camera `AAVSO_COMMENT_STRING`, extracted by PARSING
  `util/transients/transient_factory_test31.sh` (a small Python helper greps
  the per-camera blocks for `CAMERA_SETTINGS` -> `AAVSO_COMMENT_STRING`), so
  the camera description table is never duplicated.

### 5.3 OBSCODE

- unmw side: `AAVSO_OBSCODE` exported from `local_config.sh` (added to
  `local_config.sh_example` with a placeholder). The monitoring AAVSO writer
  uses it; if unset, falls back to the value in
  `AAVSO_previously_used_header.txt` if present in the VaST copy, else `XXX`
  with a warning in the log.
- VaST side (the one VaST change besides nothing): in
  `util/format_lightcurve_AAVSO.sh` the OBSCODE resolution becomes
  env-overridable - a preset `AAVSO_OBSCODE` environment variable wins over
  the `AAVSO_previously_used_header.txt` lookup and the `SKA` default.

## 6. Update flows

One entry point, `monitoring_update.py` (importable helpers in
`nmw_monitoring_lib.py`), invoked in two modes. All measurement work uses the
existing engine: `setup_vast_working_copy()`, `_phase1_parallel_solve_plate()`,
`run_forced_photometry_c()` / `util/forced_photometry.sh --list`, with
`FORCED_PHOTOMETRY_AIRMASS_ZEROPOINT=yes` always in the environment.

### 6.1 Manual modes (command line ONLY - never invoked by uploads)

All manual modes refuse to run under a CGI environment (`GATEWAY_INTERFACE`
check, like `archive_phot_worker.py`), take the global monitoring flock in
`uploads/.monitoring_locks/` (a second instance EXITS with a clear message
instead of queuing), and have no window, image-count or runtime caps.

- `monitoring_update.py --reconcile`
  Run by hand after editing `monitoring_list.txt` - this is the only way a
  source gets activated. It validates every list line (malformed lines are
  reported and skipped, never fatal) and, for every valid line whose id has
  no registry directory OR whose `backfill_done` marker is missing
  (interrupted-backfill resume):
  1. create `uploads/monitoring/<source_id>/` if needed;
  2. determine covering fields with `run_sky2xy_scan()` over
     `$REFERENCE_IMAGES` (used only within this backfill run - not cached);
  3. ONE-TIME BACKFILL:
     a. archival pass - `discover_archive_images($IMAGE_ARCHIVE_DIR,
        covering_fields)`, measure the source on every archive image,
        append ledger. If `IMAGE_ARCHIVE_DIR` is unset, or the directory is
        missing or empty (machines with no long-term archive, only the
        `uploads/img_*` backlog), the pass is SKIPPED with a clear log note
        - never an error;
     b. recent pass - enumerate ALL `uploads/img_*` directories (NOT the
        windowed `list_recent_field_images()` - no age cap; on archiveless
        machines this months-long backlog IS the whole backfill), measure on
        every field-matching solved image, append ledger (basename dedup
        makes the archive/recent overlap harmless);
     c. touch `backfill_done` (meaning: the initial enumeration completed
        over whatever populations existed at that time; an archive attached
        LATER is picked up by the manual `--rescan-archive`);
  4. rebuild derived files, plot, per-source page, central page.
  Sources with an existing `backfill_done` marker get an INCREMENTAL
  sweep instead (2026-07-07 change, user request): the archive and ALL
  `uploads/img_*` directories are re-enumerated and only ledger-missing
  images are measured, so images that migrated into the permanent archive
  since the previous run (e.g. after passing quality control in a staging
  folder that monitoring deliberately does not scan) are picked up by any
  later `--reconcile`. When nothing is new this costs a directory walk plus
  filename matching; products are rebuilt only when new measurements were
  appended. Note the ledger dedup key strips a trailing `.fz`, so an image
  measured while in `uploads/img_*` is NOT re-measured after it gets
  fpack-compressed on archiving. The backfill measures per image at archive-photometry cost
  (~0.5-2 min/image), so a well-covered field means hours - run under
  nohup/screen; per-image progress is printed.

- `monitoring_update.py --rescan-recent [<source_id> | --all]`
  Re-enumerate ALL `uploads/img_*` directories for the given (or every)
  registered source and measure only the images missing from the ledger.
  Incremental by construction; safe to run any time; intended for filling
  gaps after monitoring outages or after adding the hook to an already-busy
  server.

- `monitoring_update.py --rescan-archive [<source_id> | --all]`
  Same, over `$IMAGE_ARCHIVE_DIR` - the manual gap-filler for images that
  migrated into the archive without ever being measured. Does NOT depend on
  `BACKFILL_DONE` (that flag only prevents the automatic first-time backfill
  from repeating).

All manual modes (and the quarantine pass of `--reconcile` and
`--rescan-recent` over `IMAGE_QUARANTINE_DIR`) honour the verdict of the
transient-search run that processed each image (section 6.5): an image of a
rejected run gets a `run_error` ledger row without being plate-solved or
measured - or no row when sky2xy puts the position off the image (the
rejected run's plate solution is not trusted for a permanent `edge` row;
the image is simply checked again by the next rescan; an fpack-compressed
copy, which sky2xy cannot read, is recorded without the test); an image of a
run still in progress is skipped and picked up by a later rescan; images of
successful runs, and images whose run is unknown, are measured as before.
When the same image exists in several places, a successful run of any copy
wins, then a rejected run, then a run in progress. The manual modes never
re-measure an image that is already in the ledger, whatever its status.

The manual modes also reuse the verdict of the ingest's frame-quality
(cloud) check (2026-10-03, user request). The ingest records that verdict in
the ledgers of the sources it measured on the frame (status `cloudy`), so a
frame with a `cloudy` row in ANY source's ledger counts as condemned: a
manual run measures it and records a detection or upper limit on it as
`cloudy`, with the measured values, exactly as the ingest does (edge,
bad_region and the other refusals keep their status). Since the manual rows
are `cloudy` rows too, a frame stays condemned until every `cloudy` row of
it, in every ledger, has been edited back by hand. The check itself is never
run in the manual path; frames the ingest never checked are measured as
before. A rejected run takes precedence over a cloud verdict.

Frames excluded by hand (section 6.6) are applied the same way: a manual
run measures such a frame and records a detection or upper limit on it as
`manual`, with the measured values. A cloud verdict takes precedence (the
row is recorded as `cloudy`).

The images of a manual run are processed camera by camera. Before the
plate-solve/catalog pass of a camera's images, the bad-region list the
transient factory uses for that camera - the `BAD_REGION_FILE` of the
camera's settings block in `transient_factory_test31.sh`, with
`$NMW_CALIBRATION` and `$CAMERA_SETTINGS` expanded - is copied into the
working copy as `bad_region.lst` (cameras without a list get the VaST copy's
default back), so the plate solution, the aperture estimate and the
measurement all see it, as in the factory. Positions in a listed region come
back as `bad_region`; for NMW-TexasTech Q2 this is the degraded strip at
x >= 7500. When the list cannot be installed, that camera's images are left
for the next rescan.

### 6.2 The per-upload path: measure INSIDE the factory run, ingest after

No working copy is ever created on this path (user requirement): the
measurement happens inside the factory's own disposable VaST copy, which
already holds every expensive per-image product.

**(a) Pre-factory prep, in `autoprocess.sh` after unpacking, before the
factory run** (pure text work, no VaST tools except sky2xy):
- If the registry root `uploads/monitoring/` DOES NOT EXIST: exit silently.
  The root is only ever created by the first manual `--reconcile` run on
  that machine, so its existence is the per-machine "monitoring is deployed
  here" switch. Machines that merely received `monitoring_list.txt` through
  the shared calibration tree (the list is distributed via git across
  processing machines) behave exactly as before monitoring existed - no
  warnings, no log noise, no cost.
- If the root exists but `monitoring_list.txt` contains valid sources that
  are NOT activated (no registry dir), log loudly:
  `monitoring: N sources in monitoring_list.txt are not activated on this
  machine - run monitoring_update.py --reconcile`.
- For each ACTIVATED source (registry dir exists; coordinates read from the
  list line matching the dir id): one `sky2xy` call against a freshly
  unpacked frame decides on-field membership (a second or two for tens of
  sources; no covering-fields cache to go stale).
- If any sources are on-field: write an ASCII positions file
  (`RA Dec source_id` per line) and `export MONITORING_POSITIONS_FILE=<path>`
  for the factory. Otherwise leave the variable unset.

**(b) In-factory measurement block, in `transient_factory_test31.sh`**,
gated by `MONITORING_POSITIONS_FILE` being set and non-empty (unset = the
block does not exist; fully backward compatible). Runs after the per-ref
forced-photometry calibration block, operating on the SECOND-EPOCH images
only (the reference frames belong to the archive backfill; the ledger would
dedup them anyway):
1. For each second-epoch image: build its zero-point calibration reusing the
   run's own products - the solved `wcs_fd_*` frame and its `.wcscat`
   catalog already exist in CWD, so this is only the catalog match +
   `fit_zeropoint` (+ the airmass zero-point fit; monitoring always runs
   with `FORCED_PHOTOMETRY_AIRMASS_ZEROPOINT=yes`) - seconds per image, via
   the same per-camera calibrator dispatch as the per-ref block (local
   Tycho-2 for TYCHO2_V fields, never a per-image VizieR round trip).
2. `sky2xy` the monitored positions onto each image; run ONE
   `util/forced_photometry <image> --list <pixlist> <aper> --calib <that
   image's param>` call per image; apply the airmass term the same way
   `report_transient.sh` does.
3. Append the results to an ASCII hand-off file next to the report:
   `monitoring_raw_measurements.txt`, one line per (source, image):
   `source_id image_basename JD mag err status camera`; since 2026-12-10 a
   measured row adds `aperture_pix x_pix y_pix` - the aperture the factory
   used for the image (`MONITORING_AP`, `na` when it is not a plain number)
   and the pixel position from the list-mode output. The ingest reads the
   first seven fields as before and records the three extra ones when
   present, so old factories and old ingests mix freely.
   Off-frame positions yield `edge` rows (recorded in the ledger so they are
   never retried, published nowhere). The forced photometry runs with
   `FORCED_PHOTOMETRY_FRAME_CHECKS=yes`, so its rows may carry `bad_wcs` or
   `no_nearby_stars`.
4. On a field that raised an ERROR earlier in the run the block measures
   nothing; it writes a `run_error` row for every monitored position on each
   second-epoch image instead, so the images enter the ledgers as processed
   and rejected. Positions off the field (judged on the plate-solved frame
   or, when that is gone, on the field's reference image) get no row: the
   rejected run's plate solution may be what failed, and a permanent `edge`
   row could never be replaced.
Added latency to the upload processing: ~5-15 s total when sources are
in-field, zero otherwise.

**(c) Post-factory ingest**, from `autoprocess.sh`, synchronously after the
transient alerts and before the VaST working copy is deleted (the
frame-quality check needs the catalogs in it). A rejected run's verdict
(section 6.5) is recorded right after the factory; a successful run's `ok`
only after this ingest, so that a manual rescan cannot measure the frames
first and bypass the frame-quality check. Then:
- verdict `ok`: `--frame-quality` (the cloud check rewrites rows of
  cloud-affected frames to `cloudy`) and `--ingest`;
- any other verdict: `--ingest-rejected`, which records every row except the
  `edge` ones as `run_error`, keeping the measured values. Nothing of a
  rejected run is published, and its images are never measured later.

`--ingest` is pure text processing plus one plot render per touched source:
check-then-append each raw line into the source's ledger under its flock
(basename dedup - reprocessed uploads no-op here, except that a row replaces
the `run_error` row of an earlier rejected run of the same image), then
rebuild the derived files, plot, source page and the central page
atomically. No VaST copy, no solving, no calibration; a few seconds.
`--ingest-rejected` never replaces an existing row.

### 6.3 Trigger timeline - when each image population is measured

| population | measured when | triggered by |
|---|---|---|
| archive images | once, during the source's first `--reconcile` backfill; gaps later only via manual `--rescan-archive` | command line only |
| recent images (`uploads/img_*`, all ages) | once, during the same backfill; gaps later only via manual `--rescan-recent` | command line only |
| latest images (the just-processed upload) | inside the factory run itself (block 6.2b), for activated sources only; ledger append by the detached `--ingest` on the SUCCESS branch | the per-upload path |

Interactions: a source added to the list is invisible to the per-upload path
until `--reconcile` activates it; uploads processed between activation and
any rescans are caught by the per-upload path; an upload processed while a
backfill runs is handled by the per-source flock + basename dedup (worst
case the same image is measured twice, stored once).

### 6.4 Pages

- Per-source `index.html`: display name, coordinates, point/limit counts,
  the observation DATE RANGE shown in both ATel-style UTC calendar dates and
  JD, the `lightcurve.png` plot, links to `lightcurve.dat`, `upperlimits.dat`,
  `lightcurve_aavso.txt`, and a table of ALL published measurements (newest
  first) whose FIRST column is the ATel-style UTC calendar date, then JD, mag,
  err, status, camera, aper (the aperture diameter in pixels, `-` when not
  recorded), image. The image name links to the inspection CGI (section
  6.8) when the image can still be found; every row has an anchor the CGI
  links back to. Calendar dates are produced by
  `util/get_image_date <JD>` (parsing its `ATel style` output line) so they
  match the rest of VaST; the JD->date conversion is memoized per process run.
  Rebuilt atomically.
- Central `uploads/monitoring/index.html`: one row per source (name, coords,
  N detections, N upper limits, last date in ATel-style UTC and last JD,
  link), sorted by name; rebuilt on every change; linked from
  `move_to_htdocs/index.html` next to the forced photometry links.

Applying template changes: because every page is DERIVED from the ledger,
`monitoring_update.py --rebuild-pages` re-renders all products for every
activated source from the existing ledgers without measuring anything - run
it after changing the page/plot rendering. (`--reconcile` only re-renders
sources that gained new measurements, so it is not sufficient on its own to
push a template change to up-to-date sources.)

### 6.5 Transient-search run verdicts

The manual modes find images long after the run that processed them, in
uploads, in the quarantine tree and in the long-term archive, so the run's
verdict must outlive the processing logs and the moves of the image files.
`autoprocess.sh` appends it to `$IMAGE_DATA_ROOT/transient_search_verdicts.txt`,
one line per image of the upload:

```
<unix time> <verdict> <results_* directory> <image name> [<reason>]
1790971801 error results_20260917_230531_2026-09-17_CI_Per-02-Q1b1x1_230448_TTUQ1b1x1_1712436_eIesSJ9U Per-02-Q1b1x1_2026-09-17_23-03-28_20.00sec_0.00C_LIGHTs_0111.fits ERROR: ...
```

- The image name is the uploaded file name without the `wcs_`/`fd_`/`d_`
  prefixes and the `.fz` suffix of the copies the pipeline makes
  (`nml.image_core_name`), so every copy of the frame finds its line. The
  newest line of an image wins: a reprocessing run overrides the verdict of
  the original one - except that a run that never judged the frames (a
  `failed` one, or a `pending` one older than a day) leaves an earlier `ok`
  or `error` verdict of the frame in force.
- Verdicts: `pending` (written right before the factory starts - the
  `wcs_*` frames appear in the upload directory while the run is still
  going), `ok` (written after the run's own monitoring ingest), `error` (the
  report holds a line containing ERROR, the first one is the reason),
  `failed` (no report, a report without "Processing complete!", or a
  nonzero exit code). A `pending` verdict older than a day counts as
  `failed` (the run was killed).
- A manual run follows the file as it grows (it reads only the appended
  lines), so the uploads processed while it runs are honoured too.
- The file is world-readable (the manual modes may run as another user than
  apache); an unreadable file is logged and the verdicts then come from the
  reports only. It belongs to the user that created it - the web server
  user on a server - so manual reprocessing runs must run as that user
  too, or their appends fail with a WARNING.
- Images processed before the file existed: the verdict comes from the
  report of the newest run of the image that left one, by the same rules -
  found through the name of the `img_*` directory holding the image
  (results directories stay in `IMAGE_DATA_ROOT` when an upload directory
  moves to quarantine), or, for an archive copy, through the preview image
  of the frame the run left in its `results_*` directory (since about
  2026-01; when the run's `fits_images_for_download.txt` exists, it must
  list the frame as a second-epoch image - runs also leave previews of
  their reference frames). With neither, the verdict is unknown and the
  image is measured as before. On 2026-10-02 about 11% of a random sample of archive frames
  came from rejected runs.

### 6.6 Frames excluded by hand

A frame that is bad for one source is bad for every source on it, so an
exclusion by hand applies to the FRAME, for every monitored source that
falls on it, now and in the future (decision 13; until 2026-10-05
`--exclude-measurement` could be limited to one source with `--source`,
which no longer exists).

- The record is `$IMAGE_DATA_ROOT/monitoring_excluded_frames.txt`, one line
  per frame:
  ```
  # comment lines
  <image core name> <UTC time of the exclusion> <note>
  Per-02-Q1b1x1_2025-12-23_00-38-06_20.00sec_-14.90C_LIGHT_0322.fits 2026-10-05T22:31:07Z --exclude-measurement
  ```
  Frames are identified by `nml.image_core_name`, so every copy matches (a
  directory, a trailing `.fz` and the `wcs_`/`fd_`/`d_` prefixes are
  ignored). The list is rewritten atomically (fsynced, then renamed) under
  the global monitoring lock and kept world-readable. It lives next to
  `transient_search_verdicts.txt`, outside the registry, so a registry
  wipe + `--reconcile` re-applies the exclusions instead of forgetting them.
- The list is the single source of truth. The products
  (`rebuild_source_products`, `rebuild_central_index`) never publish a
  detection or upper limit on a listed frame, whatever its ledger status
  says - a source re-added with the registry directory it had before the
  exclusion, a ledger restored from a backup or a row appended by an ingest
  racing the exclusion are all covered. The measurement paths keep the
  ledgers consistent with it: the ingest (`--ingest`, re-reading the list
  for every source) and the manual modes record a detection or upper limit
  on a listed frame as `manual`, keeping the measured values (a cloud
  verdict comes first: such a row is recorded as `cloudy`).
- `monitoring_update.py --exclude-measurement <image>` adds the frame to the
  list and flips every `detection` or `upperlimit` row on it, in the ledger
  of every activated source, to `manual`; every source with a row on the
  frame is rebuilt, whatever happened to its rows (so a re-run repairs what
  an interrupted run left behind). The frame must be in at least one
  activated source's ledger (a guard against typos); excluding an excluded
  frame again succeeds.
- `--restore-measurement <image>` removes the frame from the list and flips
  its `manual` rows back to `detection` / `upperlimit` in every activated
  source's ledger - a true undo - and rebuilds every source with a row on
  the frame. It exits 1 when the frame was not excluded and nothing
  changed.
- Every rebuild these modes make compares the source's
  `lightcurve_aavso.txt` before and after and logs each record it adds or
  removes on another frame ("NOW PUBLISHED by this rebuild - check it" /
  "withdrawn by this rebuild"). Without the frame (or with it again) the
  within-visit consistency check may judge a visit differently - a visit it
  held back can pass - and an exclusion applied to a source for the first
  time removes points; the operator sees the points nobody vetted before
  the AAVSO robot submits them.
- Every mode that holds the global lock - the two above,
  `--sync-exclusions`, the manual modes, `--rebuild-pages` and
  `--set-detection-threshold` - starts by creating the list if there is
  none yet and by bringing the ledgers and products of every activated
  source in line with it: detections and upper limits on listed frames are
  flipped to `manual` and those sources (and any whose products are older
  than their ledger) are rebuilt, with the report above. This repairs a
  source re-added with its old registry directory, the rows of an ingest
  that raced an exclusion, and applies the migration in the run that
  creates the list.
- Migration: until the list exists, the frames with a `manual` row in any
  registry ledger stand in for it (the per-source exclusions made before);
  the first locked run writes them into a new list - and refuses to when a
  ledger or the registry cannot be read, rather than writing a list that
  misses their exclusions. From then on a `manual` row on a frame that is
  not listed is an exclusion left for one source only (a restore made while
  a source was off the list, a hand edit); it stays excluded for that
  source and never spreads.
- `--sync-exclusions` (idempotent) runs only that first step, then reports
  each exclusion left for one source only with the command that settles
  it. Run it once after upgrading. On tau.kirx.net on 2026-10-05 the
  migration concerns 4 rows: two frames excluded for GB6 J0128+4901 were
  published for RX And, and two excluded for PKS 0716+71 for Z Cam - both
  sources were added after the exclusions.
- A list that exists but cannot be read, is empty or lacks its comment
  header stops every mode that would use it - the exclusion modes,
  `--sync-exclusions`, the manual modes, `--rebuild-pages`,
  `--set-detection-threshold` and the ingest (whose raw file is kept) -
  without changing anything: treating it as empty would publish the
  excluded frames, and rewriting it would lose them. To recover, restore it
  from a backup, or delete it to rebuild it from the `manual` rows of the
  ledgers.
- The central page counts what the products publish (the same pipeline:
  frames excluded by hand, the visit check and the detection threshold).
- Sources removed from the list (frozen registry directories) are neither
  changed nor rebuilt; their `manual` rows count in the one-time migration.
- A frame excluded after the AAVSO submission robot submitted some of its
  points removes those points from the local products; the robot then
  reports them as rows to delete by hand in WebObs.

### 6.7 Per-source publication filters (2026-12-10)

`publication_filters.txt` in the source's registry directory, machine-local
like `detection_threshold.txt` (both depend on this machine's cameras), one
rule per line after a comment header:

```
# publication filters of this monitored source, one rule per line
# (managed with monitoring_update.py --set-filter / --clear-filter):
#   aperture_limit <pix> | exclude_camera <camera> | exclude_field <field>
aperture_limit 5.5
exclude_camera TTUQ2b1x1
exclude_field Cyg-07-Q1b1x1
```

`aperture_limit` is in pixels (a measurement with a larger aperture diameter
is not published), `exclude_camera` takes a `CAMERA_SETTINGS` value and
`exclude_field` a field name as in the image names. Comments are whole lines
only; the limit is written in a form that reads back as exactly the number
given. A file that exists but is empty, or holds any other line, is refused
(see below).

- Managed with `monitoring_update.py --set-filter <source> aperture-limit
  <pix> | exclude-camera <camera> | exclude-field <field>` and
  `--clear-filter <source> aperture-limit | exclude-camera <camera> |
  exclude-field <field>` (global lock; the file is written atomically under
  the source lock; a camera or field must occur in the source's ledger when
  it is excluded). Clearing the last rule leaves the header-only file, so an
  interrupted clear still makes the products stale (`products_stale`).
- Applied when the products are rebuilt (`published_rows`), after the
  classification of the ledger rows (hand, cloud, run_error and the
  refusals keep their reasons) and BEFORE the within-visit check, so a
  held-back measurement neither spoils nor vouches for the other frames of
  its visit; the detection threshold still comes last. Precedence: camera,
  field, aperture. Reasons `camera_excluded`, `field_excluded`,
  `aperture_too_large`; the measured values are kept, so the change is
  retroactive and fully reversible. A measurement measured with exactly the
  limit, or whose aperture was not recorded, passes the limit; the source
  page says how many published points could not be checked.
- Every AAVSO record a change withdraws or newly publishes is logged
  (`rebuild_and_report`, the comparison includes the band).
- A filters file that exists but cannot be read or parsed stops the rebuild
  of that source (logged, products left as they are; its central-page
  counts show `?`): publishing with the filters silently ignored would put
  the filtered points back in the AAVSO file.

### 6.8 Image inspection CGI (2026-12-10)

`monitoring_inspect.py?source=<source_id>&image=<ledger image name>` (the
pages link `/cgi-bin/unmw/monitoring_inspect.py`, absolute because the
pages are static files under `/unmw/uploads/` while the CGIs run under
`/cgi-bin/unmw/`; `MONITORING_INSPECT_URL` in `local_config.sh` overrides
it, `no` removes the links).

- Only a registry directory directly in the registry root and an image
  name present in its ledger are accepted; both are checked against the
  pipeline's character set first, so no request names a path.
- The frame is found the way the pages find it (`FrameLocator`): its name
  directly in `IMAGE_ARCHIVE_DIR` (plain copy before `.fz`), else the upload
  directory of each run of the frame named in `transient_search_verdicts.txt`
  (newest run first), wherever that directory has been sorted to
  (`nmw_results_download_lib.locate_frame`: uploads, the sorted and
  frame-quality trees, `IMAGE_QUARANTINE_DIR`), else an index of the whole
  archive (subdirectories). The verdict list and the archive index are read
  only when a lookup needs them, once per process (every 10 minutes in a
  long run); answers are memoized as long. Only a regular file whose real
  path lies inside one of these trees is accepted (mount-point symlinks
  such as `good_wcs_fd_images` are followed; a FITS symlink pointing
  elsewhere is not). A frame found nowhere is gone, and the page gets no
  link for it - links reflect the state of the last rebuild.
- The page shows a zoom-in (80 x 80 frame pixels, rendered on demand by
  VaST `make_finding_chart` with `--targetaperturecircle` into a private
  temporary directory and inlined - nothing is cached or written to the
  registry) with the aperture drawn at the recorded centre; a measurement
  made before the geometry was recorded is placed with sky2xy and the
  current list coordinates (not possible on an fpacked frame: such rows get
  no link), without a circle. Next to it: date, JD, magnitude, ledger
  status, the publication verdict computed by `published_rows` with the
  filters and the list of frames excluded by hand (or "unknown" when one of
  them cannot be read), camera, field, aperture against the limit, a FITS
  download link when the frame is web-served, the previous and next
  measurement whose image can be shown, and a link back to the row.
- All the work of a request - frame lookup, sky2xy, rendering, dates - runs
  inside one of the page's own concurrency slots
  (`uploads/.monitoring_locks/`); when they are busy the visitor gets a 503
  "reload in a few seconds" page. A HEAD request is answered after the
  input checks without any of that work. When the publication filters or
  the list of frames excluded by hand cannot be read, the verdict is shown
  as unknown and the reason goes to the server's error log, not to the
  visitor; before that list exists the CGI honours the `manual` rows of
  every ledger, as the products do.

## 7. Files changed / added

unmw:
1. `nmw_monitoring_lib.py` - NEW: list parsing/validation, id sanitizer,
   registry paths, ledger append/read, derived-file rebuild (ASCII, AAVSO,
   plot projections), page rendering, factory-parser for
   `AAVSO_COMMENT_STRING`, locks.
2. `monitoring_update.py` - NEW: `--reconcile`, `--rescan-recent`,
   `--rescan-archive` and `--ingest` entry points (refuses to run as CGI,
   like `archive_phot_worker.py`).
3. `autoprocess.sh` - the pre-factory positions-file prep (reads the list
   for coordinates of ACTIVATED sources only, logs loudly when the list has
   sources not activated on this machine) and the detached success-branch
   ingest kick (~15 lines total).
4. `move_to_htdocs/index.html` - link to the central monitoring page.
5. `local_config.sh_example` - `AAVSO_OBSCODE`.
6. `.htaccess` - deny web execution of `monitoring_update.py` and
   `nmw_monitoring_lib.py` (same list as the archive worker).
7. `archive_phot_prune.sh` - no change needed (it only touches
   `archive_phot_*`/`forced_phot_*` prefixes), but add a comment + assertion
   that `monitoring/` is out of scope.

VaST:
8. `util/transients/transient_factory_test31.sh` - the env-gated monitoring
   measurement block of section 6.2b (second-epoch per-image zero-point
   calibrations reusing the run's own `.wcscat` products, sky2xy, one
   `util/forced_photometry --list` call per image, airmass term, hand-off
   file). Unset `MONITORING_POSITIONS_FILE` = block skipped entirely.
9. `util/format_lightcurve_AAVSO.sh` - honor a preset `AAVSO_OBSCODE`
   environment variable over the header-file lookup and the built-in default.

2026-12-10 (sections 6.7, 6.8): `monitoring_inspect.py` (NEW CGI),
`nmw_monitoring_lib.py` (geometry, filters, `FrameLocator`, page links),
`monitoring_update.py` (`--set-filter`, `--clear-filter`, geometry in the
ingest and the manual modes), `custom_http_server.py` and
`start_unmw_here_with_sthttpd.sh` (local CGI route); VaST
`transient_factory_test31.sh` (geometry columns of the hand-off rows).
   (Everything else on the VaST side is reused as-is; monitoring measurements
   inherit the airmass-aware zero-point through the factory machinery.)

## 8. Implementation order

1. VaST `AAVSO_OBSCODE` override (tiny, independently testable).
2. `nmw_monitoring_lib.py` core: list parser, sanitizer, ledger, derived-file
   rebuild incl. the AAVSO writer (verify the fainter-than convention against
   the online AAVSO documentation at this step); unit-style checks with a
   synthetic ledger.
3. `monitoring_update.py --reconcile` + backfill against a test uploads tree
   (small archive dir + one `img_*` dir from an existing test dataset; a
   known variable such as V0615 Vul in the NMW-STL NovaVul24 test data is the
   natural end-to-end target). `--rescan-recent`/`--rescan-archive` fall out
   of the same code path.
4. Pages + central index + landing-page link.
5. The VaST factory measurement block (6.2b), verified standalone by
   exporting `MONITORING_POSITIONS_FILE` by hand for a factory run on a test
   dataset and checking `monitoring_raw_measurements.txt`; then the
   `autoprocess.sh` prep + detached `--ingest` kick; end-to-end test:
   process a test upload of a field hosting an activated source, verify the
   ledger gains exactly the new second-epoch rows and the derived
   files/pages update, and that a reprocessed upload appends nothing.
6. shellcheck / py_compile everything; document config knobs in README.

## 9. Compatibility and safety notes

- No change to any existing unmw flow when `monitoring_list.txt` is absent or
  empty: the hook exits immediately after the prefilter.
- The registry lives under `uploads/` (web-served): result pages and data
  files are directly linkable, same as archive photometry jobs; no secrets
  are stored (the list is admin-curated).
- All writes are temp+rename atomic; ledger appends under per-source flock;
  the backfill is serialized globally. A crash mid-update loses at most the
  in-flight append and self-heals on the next run (idempotent rebuilds,
  basename dedup).
- astrocam-go is unaffected; the only VaST change is the OBSCODE override,
  which is backward compatible (unset variable = current behavior).
