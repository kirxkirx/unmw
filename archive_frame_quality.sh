#!/usr/bin/env bash
#
# archive_frame_quality.sh - judge staged uploads and reconcile the existing approved archive.
#
#   KEEP    approved for good_wcs_fd_images/img_<S>/
#   REVIEW  borderline:   moved to <workdir>/frame_quality/review/<reason>/
#   REJECT  clearly poor: moved to <workdir>/frame_quality/rejected/<reason>/
#
# The review and rejected folders hold frames directly plus good/ and bad/.
# Use review_archive_frames.py for one-key review in pgfv, undo and relabeling.
# On --execute, a frame sorted into good/ returns to its original upload directory if it
# passes the elevation, Sun and Moon cuts. A frame in bad/ stays available for manual cleanup.
#
# Geometry failures need only WCS, ephemerides and a sky background sample. Eligible frames
# receive a full VaST measurement (SExtractor and Tycho-2). Measurements are cached in
# frame_quality/measurements.txt. The verdicts are worked out anew in every run from all the
# measurements, because they compare each frame with the other frames of its camera and field:
#
#  1. low_elevation, moon_separation, moon: field-centre elevation below 15 deg, angular
#               Moon separation below 30 deg, or predicted Moon brightening above 0.75 mag
#               (Krisciunas & Schaefer 1991)                                  -> REJECT
#  2. twilight: the Sun above TWILIGHT_SUN_ALT_DEG (-18 deg)                    -> REJECT
#  3. no_stars, obstructed, focus, trailed: no Tycho-2 zero point; a cell of the frame that
#               lost more than half of the Tycho-2 stars it normally shows (clouds, roof, dew);
#               star images twice the usual size of the camera; elongated star images -> REJECT
#  4. transparency: the Tycho-2 zero point of every cell, corrected for the airmass of the
#               cell with the extinction coefficient fitted for the camera (the clear-sky
#               upper envelope of the zero point against airmass), and the airmass-corrected
#               limiting magnitude, against the clear level of the same field (the
#               BASELINE_PERCENTILE of the field's dark-time frames, cell by cell, so fields
#               that are never high in the sky are judged by their own best frames):
#               localized losses can trigger REJECT. A transparency REVIEW can also become
#               patchy_extinction when dimmer stars coincide with brighter sky patches.
#               Uniform attenuation or a shallow limiting magnitude alone triggers REVIEW
#               when outside the KEEP limits. A mild uniform
#               loss can pass with confirming evidence from an adjacent exposure. Two frames
#               of an upload that disagree by more than
#               PAIR_MAX_ZP_DIFFERENCE_MAG: the worse one -> REVIEW (pair_mismatch)
#  5. a frame that would be kept but is more than FLOOR_BELOW_CAMERA_CLEAR_MAG (1 mag) below
#               the camera's airmass-corrected clear sky -> REVIEW (the best frames of a field
#               that is never clear are not kept unseen)
#  6. a frame that would be kept still needs enough field measurements and a smooth sky
#               background after accounting for patterns that persist in
#               the same field on other nights. A registered match on earlier dark nights
#               can identify repeated_sky_structure. Doubtful frames -> REVIEW.
#
# Built-in checks stop the run before anything is moved: for every camera, frames taken in
# twilight and in moonlight must have a brighter sky than dark-time frames (otherwise the
# site, the clock or the ephemeris is wrong), and the computed altitude of the frame centre
# must agree with the CENTALT header keyword where the camera writes it.
#
# Coordinated with VaST: util/archive_frame_quality (src/archive_frame_quality.c) measures,
# util/sun_moon and util/examples/test_sun_moon_ephemeris.sh check the ephemeris against astropy.
# The camera settings (SExtractor configuration, site, extinction) are in
# archive_frame_quality_cameras.txt next to this script.
#
# Forced photometry can use the frames in good/ as soon as they are sorted by eye.
# Fastplot checks review/ and rejected/ including their good/ and bad/ folders.
# TTU pairs are routed after individual checks. Any REJECT rejects both. A KEEP
# settles a REVIEW unless sky_structure or nearby_bad_uploads calls for review
# of both exposures. Once queued for visual review each decision is independent.
#
# DRY RUN BY DEFAULT: frames are measured (that is kept), but nothing is moved without
# --execute. Run it as the owner of the work directory (sudo -u apache); a lock file keeps two
# runs from overlapping. Never a CGI entry point.
#
# Usage:
#   ./archive_frame_quality.sh [options]
#     --execute               move the frames (default: measure and report only)
#     --finalize-ttu DIR      cron only, publish new TTU accepts flat and permanently delete rejects
#     --geometry-only         recheck visually good frames against the elevation, Sun and Moon cuts
#                             using saved measurements. Add --execute to move the rejects.
#     --measure-only          measure the new frames and stop (for the first pass over the archive)
#     --workdir DIR           work directory (default: IMAGE_DATA_ROOT from local_config.sh)
#     --vast DIR              VaST directory with util/archive_frame_quality
#                             (default: VAST_REFERENCE_COPY from local_config.sh)
#     --jobs N                frames measured in parallel (default 4)
#     --limit N               measure at most N new frames in this run
#     --make-label-sample DIR N
#                             prepare N blind KEEP and REVIEW targets. The reviewer runs
#                             python3 archive_quality_sample.py review --sample DIR
#     --read-labels DIR       import a completed blind sample or legacy DIR/good and DIR/bad
#     -h, --help
#
# Exit codes: 0 done, 1 usage or configuration error, 2 a measurement or a move failed,
# 3 a built-in check failed (nothing was moved).

# Not a CGI entry point.
if [ -n "${GATEWAY_INTERFACE:-}" ] || [ -n "${REQUEST_METHOD:-}" ]; then
 printf 'Content-Type: text/plain\n\nERROR: this script must not be run as CGI\n'
 exit 1
fi

set -o nounset
set -o pipefail
LC_ALL=C
export LC_ALL

SCRIPTDIR=$(dirname "$(readlink -f "$0")")

##### Thresholds #####
# These image quality cuts are optimized for the NMW-TexasTech cameras.
# Set by the shared geometry policy in review_archive_frames.py.
TWILIGHT_SUN_ALT_DEG=$(python3 "$SCRIPTDIR/review_archive_frames.py" --sun-limit) || exit 2
FLOOR_BELOW_CAMERA_CLEAR_MAG=1.0
# Limit predicted moonlight in the frames used to fit clear-sky baselines.
BASELINE_MAX_MOON_BRIGHTENING_MAG=0.5
# The zero-point deficits of the cells against the clear level of the field: the median cell
# (the transparency of the whole frame) and the third-worst cell (a patch of cloud; a single
# cell is too noisy: the worst of 24 cells of a clear frame was 0.27-0.34 mag in the test)
KEEP_MAX_MEDIAN_DEFICIT_MAG=0.10
REJECT_MIN_MEDIAN_DEFICIT_MAG=0.75
KEEP_MAX_PATCH_DEFICIT_MAG=0.20
REJECT_MIN_PATCH_DEFICIT_MAG=1.0
# KEEP requires a field baseline; a global depth loss alone prompts review.
KEEP_MAX_LIM_DEFICIT_MAG=0.5
REJECT_MIN_LIM_DEFICIT_MAG=1.0
KEEP_MIN_CELL_FRACTION=0.75
KEEP_MAX_SKY_RESIDUAL_PERCENT=2.2
MIN_SKY_REFERENCE_NIGHTS=3
# On a complete 6x4 grid, clouds can brighten the sky where they dim the stars.
CLOUD_MIN_SKY_SPAN_PERCENT=3.0
CLOUD_MIN_ZP_SPAN_MAG=0.12
CLOUD_MAX_SKY_ZP_CORRELATION=-0.80
CLOUD_MIN_RELATIVE_PATCH_MAG=0.10
# Recognize repeatable sky structure in otherwise photometric, registered fields.
MATCHED_SKY_MIN_NIGHTS=2
MATCHED_SKY_MAX_AIRMASS=2.0
MATCHED_SKY_MIN_TEMPLATE_PERCENT=1.0
MATCHED_SKY_MIN_SIMILARITY=0.75
MATCHED_SKY_MIN_NIGHT_SIMILARITY=0.50
MATCHED_SKY_MAX_EXCESS_PERCENT=2.0
# the fraction of the Tycho-2 stars found in a cell, below the usual fraction of that cell
KEEP_MAX_FOUND_DEFICIT=0.2
REJECT_MIN_FOUND_DEFICIT=0.5
PAIR_MAX_ZP_DIFFERENCE_MAG=0.3
# A mild, nearly uniform loss needs confirming evidence from an adjacent exposure.
UNIFORM_PAIR_MAX_MEDIAN_MAG=0.12
UNIFORM_PAIR_MAX_RELATIVE_PATCH_MAG=0.05
UNIFORM_PAIR_MAX_FOUND_DEFICIT=0.02
UNIFORM_PAIR_MAX_SKY_PERCENT=1.0
UNIFORM_PAIR_MAX_DELTA_SKY_PERCENT=0.30
UNIFORM_PAIR_MAX_DELTA_CELL_ZP_MAG=0.02
UNIFORM_PAIR_MAX_DELTA_ZP_MAG=0.03
MAX_REGISTERED_POINTING_DEG=0.25
UNIFORM_PAIR_MAX_SECONDS=180
UNIFORM_PAIR_MIN_CELLS=18
FOCUS_MAX_FWHM_FACTOR=2.0
TRAILED_MIN_ELONGATION=1.6
BASELINE_PERCENTILE=90
MIN_FIELD_FRAMES=5
# the extinction fit: airmass bins with enough cells, enough bins over enough airmass
KFIT_MIN_CELLS_PER_BIN=20
KFIT_MIN_BINS=3
KFIT_MIN_AIRMASS_SPAN=0.75
KFIT_MIN_K=0.02
KFIT_MAX_K=0.5
# the built-in checks
SANITY_MIN_FRAMES=10
# Compare substantially moonlit frames with dark frames for the sky sanity check.
SANITY_MOON_BRIGHTENING_MAG=1.0
SANITY_MIN_SKY_EXCESS_MAG=0.2
SANITY_MAX_ALT_DIFFERENCE_DEG=0.5
SANITY_MIN_GOOD_ALT_FRACTION=0.95

die() {
 echo "ERROR: $*" >&2
 exit 1
}
log() {
 echo "$(date '+%Y-%m-%d %H:%M:%S') $*"
}
usage() {
 sed -n '2,/^# Exit codes/p' "$0" | sed 's/^# \{0,1\}//'
}

EXECUTE=0
GEOMETRY_ONLY=0
MEASURE_ONLY=0
WORKDIR=""
VAST_DIR=""
JOBS=4
LIMIT=0
LABEL_SAMPLE_DIR=""
LABEL_SAMPLE_N=0
READ_LABELS_DIR=""
FINALIZE_TTU=""
while [ $# -gt 0 ]; do
 case "$1" in
  --execute) EXECUTE=1 ;;
  --finalize-ttu) shift; FINALIZE_TTU="${1:-}"; [ -n "$FINALIZE_TTU" ] || die "--finalize-ttu needs a directory" ;;
  --geometry-only) GEOMETRY_ONLY=1 ;;
  --measure-only) MEASURE_ONLY=1 ;;
  --workdir) shift; WORKDIR="${1:-}" ;;
  --vast) shift; VAST_DIR="${1:-}" ;;
  --jobs) shift; JOBS="${1:-}" ;;
  --limit) shift; LIMIT="${1:-}" ;;
  --make-label-sample) shift; LABEL_SAMPLE_DIR="${1:-}"; shift; LABEL_SAMPLE_N="${1:-}" ;;
  --read-labels) shift; READ_LABELS_DIR="${1:-}" ;;
  -h|--help) usage; exit 0 ;;
  *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
 esac
 shift
done
if [ -n "$FINALIZE_TTU" ]; then
 [ "$EXECUTE" -eq 1 ] && [ "$MEASURE_ONLY" -eq 0 ] && [ "$GEOMETRY_ONLY" -eq 0 ] || die "--finalize-ttu needs a full --execute run"
 [ -d "$FINALIZE_TTU" ] && [ -w "$FINALIZE_TTU" ] || die "archive unavailable: $FINALIZE_TTU"
fi
[[ "$JOBS" =~ ^[0-9]+$ ]] && [ "$JOBS" -ge 1 ] || die "--jobs wants a positive number"
[[ "$LIMIT" =~ ^[0-9]+$ ]] || die "--limit wants a number"
if [ -n "$LABEL_SAMPLE_DIR" ]; then
 [[ "$LABEL_SAMPLE_N" =~ ^[0-9]+$ ]] && [ "$LABEL_SAMPLE_N" -ge 3 ] || die "--make-label-sample wants DIR and a number of frames (3 or more)"
fi
for cmd in python3 awk sort flock readlink mv cp xargs; do
 command -v "$cmd" >/dev/null 2>&1 || die "required command '$cmd' is not installed"
done

##### Configuration #####
# Read single variables from local_config.sh in a subshell (sourcing it also activates the
# Python venv and exports notification settings)
read_config_var() {
 local cfg="$SCRIPTDIR/local_config.sh"
 [ -s "$cfg" ] || return 0
 # shellcheck disable=SC1090
 ( set +u; source "$cfg" >/dev/null 2>&1; printf '%s' "${!1:-}" ) 2>/dev/null
}
if [ -z "$WORKDIR" ]; then
 WORKDIR=$(read_config_var IMAGE_DATA_ROOT)
 if [ -z "$WORKDIR" ] && [ -d "$SCRIPTDIR/uploads" ]; then
  WORKDIR="$SCRIPTDIR/uploads"
 fi
fi
[ -n "$WORKDIR" ] || die "no work directory: set IMAGE_DATA_ROOT in local_config.sh or pass --workdir"
[ -d "$WORKDIR" ] || die "work directory $WORKDIR does not exist"
WORKDIR=$(readlink -f "$WORKDIR")
REVIEW_TOOL="$SCRIPTDIR/review_archive_frames.py"
EXECUTE_ARGS=()
if [ "$EXECUTE" -eq 1 ]; then
 EXECUTE_ARGS=(--execute)
fi
if [ "$GEOMETRY_ONLY" -eq 1 ]; then
 if [ "$MEASURE_ONLY" -eq 1 ] || [ -n "$READ_LABELS_DIR" ] || [ -n "$LABEL_SAMPLE_DIR" ]; then
  die "--geometry-only uses the saved measurements and labels"
 fi
 exec python3 "$REVIEW_TOOL" --workdir "$WORKDIR" geometry "${EXECUTE_ARGS[@]}"
fi
if [ -z "$VAST_DIR" ]; then
 VAST_DIR=$(read_config_var VAST_REFERENCE_COPY)
fi
[ -n "$VAST_DIR" ] || die "no VaST directory: set VAST_REFERENCE_COPY in local_config.sh or pass --vast"
VAST_DIR=$(readlink -f "$VAST_DIR")
[ -x "$VAST_DIR/util/archive_frame_quality" ] || die "$VAST_DIR/util/archive_frame_quality is missing - update and rebuild VaST there"
CAMERA_TABLE="$SCRIPTDIR/archive_frame_quality_cameras.txt"
[ -s "$CAMERA_TABLE" ] || die "the camera settings $CAMERA_TABLE are missing"

GOOD_DIR="$WORKDIR/good_wcs_fd_images"
QUALITY_DIR="$WORKDIR/frame_quality"
MEASUREMENTS="$QUALITY_DIR/measurements.txt"
LABELS="$QUALITY_DIR/labels.txt"
PENDING_DIR="$QUALITY_DIR/pending"
[ -d "$GOOD_DIR" ] || [ -d "$QUALITY_DIR/review" ] || die "run sort_workdir_images.sh first"
mkdir -p "$PENDING_DIR" || die "cannot create $PENDING_DIR"

exec 9>>"$QUALITY_DIR/.archive_frame_quality.lock" || die "cannot create the lock file"
flock -n 9 || die "another archive_frame_quality.sh is running"
touch "$MEASUREMENTS" "$LABELS" || die "cannot write in $QUALITY_DIR"

RUN_STAMP=$(date '+%Y%m%d_%H%M%S_%N')
WORK_TMP=$(mktemp -d "$QUALITY_DIR/.run_${RUN_STAMP}_XXXXXX") || die "cannot create a temporary directory"
trap 'rm -rf "$WORK_TMP"' EXIT

log "archive_frame_quality.sh $( [ $EXECUTE -eq 1 ] && echo EXECUTE || echo 'DRY RUN (nothing is moved; add --execute)')"
log "work directory $WORKDIR, VaST $VAST_DIR"

# Publish completed measurements from any interrupted run before discovering new work.
review_tool() { python3 "$REVIEW_TOOL" --workdir "$WORKDIR" "$@"; }
queue_tool() { python3 "$SCRIPTDIR/archive_quality_queue.py" "$1" --workdir "$WORKDIR" --lock-fd 9 "${@:2}"; }
review_tool merge-pending --lock-fd 9 || exit 2
if [ -n "$READ_LABELS_DIR" ]; then
 review_tool import-labels "$READ_LABELS_DIR" --lock-fd 9 || exit 2
fi
# Use staged visual decisions for the verdict even in preview, before applying any moves.
review_tool effective-labels > "$WORK_TMP/labels.tsv" || exit 2

##### Measure the new frames #####
queue_tool discover --with-upload > "$WORK_TMP/uploads.tsv" || exit 2
cut -f1 "$WORK_TMP/uploads.tsv" > "$WORK_TMP/to_measure.txt" || exit 2
if [ "$LIMIT" -gt 0 ]; then
 head -n "$LIMIT" "$WORK_TMP/to_measure.txt" > "$WORK_TMP/to_measure_limited.txt" || exit 2
 mv "$WORK_TMP/to_measure_limited.txt" "$WORK_TMP/to_measure.txt" || exit 2
fi
N_TO_MEASURE=$(wc -l < "$WORK_TMP/to_measure.txt" | tr -d ' ') || exit 2
log "$N_TO_MEASURE new or incomplete frames to measure ($JOBS at a time)"

# Measure one frame; the line goes to PENDING_DIR first, so an interrupted run loses nothing
# Called from exported xargs workers below.
# shellcheck disable=SC2329
measure_one_frame() {
 local frame="$1"
 local img
 local name
 local pattern
 local sex_config
 local site
 local extinction
 local dark_sky
 local site_option
 local matched
 img="$2"
 name=$(basename "$frame")
 matched=0
 # the first camera line whose glob matches the upload name
 while read -r pattern sex_config site extinction dark_sky; do
  case "$pattern" in
   ''|'#'*) continue ;;
  esac
  # shellcheck disable=SC2254
  case "$img" in
   $pattern) matched=1 ; break ;;
  esac
 done < "$CAMERA_TABLE"
 if [ "$matched" -eq 0 ] || [ -z "$sex_config" ]; then
  echo "WARNING: no camera line matches $img in $CAMERA_TABLE - $name not measured" >&2
  return 1
 fi
 site_option=()
 if [ "$site" != "header" ]; then
  site_option=(--site "$site")
 fi
 if ( cd "$VAST_DIR" && util/archive_frame_quality "$frame" --sex-config "$sex_config" --extinction "$extinction" --dark-sky "$dark_sky" "${site_option[@]}" ) > "$PENDING_DIR/$name.afq.tmp" 2> "$PENDING_DIR/$name.afq.err"; then
  if ! awk -v f="frame=$name" '$1 == f && $2 ~ /^status=(OK|NO_ZEROPOINT_STARS)$/ && $3 ~ /^camera=./ {ok=1} END {exit !ok}' "$PENDING_DIR/$name.afq.tmp"; then
   echo "Invalid measurement output for $name" > "$PENDING_DIR/$name.afq.err"
   return 1
  fi
  printf 'img_dir=%s %s\n' "$img" "$(tail -n 1 "$PENDING_DIR/$name.afq.tmp")" > "$PENDING_DIR/$name.afq.new" || return 1
  mv -f "$PENDING_DIR/$name.afq.new" "$PENDING_DIR/$name.afq" || return 1
  rm -f "$PENDING_DIR/$name.afq.tmp" "$PENDING_DIR/$name.afq.err"
 else
  echo "WARNING: util/archive_frame_quality failed on $frame: $(tail -n 2 "$PENDING_DIR/$name.afq.err" | tr '\n' ' ')" >&2
  rm -f "$PENDING_DIR/$name.afq.tmp"
  return 1
 fi
 return 0
}
export -f measure_one_frame
export VAST_DIR PENDING_DIR CAMERA_TABLE
MEASUREMENT_EXIT=0
if [ "$N_TO_MEASURE" -gt 0 ]; then
 GEOMETRY_PYTHON=${AFQ_GEOMETRY_PYTHON:-python3}
 if [ -z "${AFQ_GEOMETRY_PYTHON:-}" ]; then
  config_venv=$(read_config_var VIRTUAL_ENV)
  if [ -n "$config_venv" ] && [ -x "$config_venv/bin/python3" ]; then
   GEOMETRY_PYTHON="$config_venv/bin/python3"
  fi
 fi
 "$GEOMETRY_PYTHON" "$SCRIPTDIR/archive_geometry_precheck.py" --vast "$VAST_DIR" --cameras "$CAMERA_TABLE" \
  --input "$WORK_TMP/to_measure.txt" --uploads "$WORK_TMP/uploads.tsv" --pending "$PENDING_DIR" > "$WORK_TMP/stellar.txt" || exit 2
 # Recover the original upload even after a file has moved to a flat quarantine folder.
 awk -F'\t' 'FILENAME == ARGV[1] {img[$1]=$2; next} {printf "%s%c%s%c", $0, 0, img[$0], 0}' \
  "$WORK_TMP/uploads.tsv" "$WORK_TMP/stellar.txt" > "$WORK_TMP/stellar.args" || exit 2
 # Each worker expands its positional arguments.
 # shellcheck disable=SC2016
 xargs -0 -r -P "$JOBS" -n 2 bash -c 'measure_one_frame "$1" "$2"' _ < "$WORK_TMP/stellar.args" || MEASUREMENT_EXIT=2
 review_tool merge-pending --lock-fd 9 || exit 2
 review_tool verify-measurements "$WORK_TMP/to_measure.txt" || MEASUREMENT_EXIT=2
 log "$(wc -l < "$MEASUREMENTS") cached frames; failed measurements remain pending for retry"
fi
if [ "$MEASURE_ONLY" -eq 1 ]; then
 review_tool apply-labels --lock-fd 9 "${EXECUTE_ARGS[@]}" || exit 2
 exit "$MEASUREMENT_EXIT"
fi

##### Judge all measured frames #####
# Count, median and BASELINE_PERCENTILE of samples "type<TAB>key<TAB>value" (stdin), per type
# and key, as "type<TAB>key<TAB>n<TAB>median<TAB>percentile"
percentiles() {
 sort -t "$(printf '\t')" -k1,1 -k2,2 -k3,3n | awk -F'\t' -v pct="$BASELINE_PERCENTILE" '
 function flush() {
  if (n > 0) {
   im = int(0.5 * n + 0.999999) ; if (im < 1) im = 1
   ip = int(pct / 100.0 * n + 0.999999) ; if (ip < 1) ip = 1 ; if (ip > n) ip = n
   printf "%s\t%s\t%d\t%s\t%s\n", type, key, n, val[im], val[ip]
  }
  n = 0
 }
 { if ($1 != type || $2 != key) { flush() ; type = $1 ; key = $2 } ; n++ ; val[n] = $3 }
 END { flush() }'
}

# Pass 1: one tab-separated line per frame (frames_raw.tsv) with the cell zero points taken
# back to raw (the measuring tool corrected them with the camera table's extinction), and the
# samples for the extinction fit: the raw cell zero points of the dark-time frames per camera
# and airmass bin. The last label of a frame counts. (The labels are read with getline: the
# NR == FNR idiom fails when the first file is empty.)
review_tool geometry-index --measurements-output "$WORK_TMP/measured.txt" > "$WORK_TMP/geometry.tsv" || exit 2
awk -v twilight="$TWILIGHT_SUN_ALT_DEG" -v moon="$BASELINE_MAX_MOON_BRIGHTENING_MAG" \
 -v kfit_samples="$WORK_TMP/kfit_samples.tsv" -v labels_file="$WORK_TMP/labels.tsv" -v geometry_file="$WORK_TMP/geometry.tsv" '
function finite_number(s) {
 return s ~ /^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$/ && sprintf("%g", s + 0) ~ /^-?[0-9]/
}
BEGIN {
 FS = "\n" ; OFS = "\t" ; twilight += 0 ; moon += 0
 while ((getline line < labels_file) > 0) { split(line, l, "\t") ; label[l[1]] = l[2] }
 close(labels_file)
 while ((getline line < geometry_file) > 0) {
  split(line, g, "\t") ; geom_verdict[g[1]] = g[2] ; geom_reason[g[1]] = g[3] ; geom_details[g[1]] = g[4]
 }
 close(geometry_file)
 printf "" > kfit_samples
}
{
 split("", v)
 n = split($0, w, " ")
 for (i = 1; i <= n; i++) { p = index(w[i], "=") ; if (p > 1) v[substr(w[i], 1, p - 1)] = substr(w[i], p + 1) }
 frame = v["frame"]
 camera = v["camera"]
 # the field: the frame name without the wcs_ and fd_ prefixes, up to the date
 name = frame ; sub(/^wcs_/, "", name) ; sub(/^fd_/, "", name)
 if (match(name, /_[12][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]/)) field = substr(name, 1, RSTART - 1)
 else field = v["object"]
 lab = (frame in label) ? label[frame] : "none"
 sun = v["sun_alt"] + 0
 dm = v["moon_sky_brightening"] + 0
 dark = (sun <= twilight && dm <= moon && geom_verdict[frame] == "KEEP") ? 1 : 0
 ok = (v["status"] == "OK") ? 1 : 0
 k_tool = v["extinction"] + 0
 nc = split(v["cell_zp_corr"], c, ",")
 split(v["cell_airmass"], x, ",")
 raw = ""
 for (i = 1; i <= nc; i++) {
  if (!finite_number(c[i]) || !finite_number(x[i]) || x[i] + 0 <= 0) r = "NA"
  else {
   r = sprintf("%.4f", c[i] - k_tool * x[i])
   if (ok && dark && lab != "bad") {
    xi = x[i] + 0
    if (xi < 2) b = int(xi * 4) / 4
    else if (xi < 4) b = int(xi * 2) / 2
    else b = int(xi)
    print "KFIT\t" camera "|" b "\t" r > kfit_samples
    print "KFITX\t" camera "|" b "\t" xi > kfit_samples
   }
  }
  raw = raw (i > 1 ? "," : "") r
 }
 # Use the observing night and meridian side when matching the sky background. JD starts
 # at noon, and sidereal time plus site longitude gives the local meridian in RA.
 night = "NA" ; side = "NA"
 jd = v["jd"] ; lon = v["site_lon"] ; ra = v["center_ra"]
 if (jd + 0 > 0 && lon ~ /^-?[0-9]+(\.[0-9]+)?$/ && ra ~ /^[0-9]+(\.[0-9]+)?$/) {
  night = int(jd + lon / 360)
  ha = (280.46061837 + 360.98564736629 * (jd - 2451545.0) + lon - ra + 180) % 360
  if (ha < 0) ha += 360
  side = (ha < 180 ? "rising" : "setting")
 }
 print frame, v["img_dir"], camera, field, v["status"], v["sun_alt"], v["moon_sky_brightening"], v["lim_mag"], v["fwhm"], v["elongation"], v["sky_rate"], v["center_alt"], v["header_centalt"], lab, v["center_airmass"], raw, v["cell_airmass"], v["cell_found"], dark, ok, k_tool, v["cells"], v["cell_sky"], side, night, geom_verdict[frame], geom_reason[frame], geom_details[frame], jd, ra, v["center_dec"], v["exptime"]
}' "$WORK_TMP/measured.txt" > "$WORK_TMP/frames_raw.tsv" || die "could not parse frame measurements"

# The extinction coefficient of every camera: a straight line through the clear-sky upper
# envelope (the BASELINE_PERCENTILE of the raw cell zero points) of the airmass bins
percentiles < "$WORK_TMP/kfit_samples.tsv" > "$WORK_TMP/kfit_bins.tsv" || exit 2
awk -F'\t' -v min_cells="$KFIT_MIN_CELLS_PER_BIN" -v min_bins="$KFIT_MIN_BINS" -v min_span="$KFIT_MIN_AIRMASS_SPAN" -v kmin="$KFIT_MIN_K" -v kmax="$KFIT_MAX_K" '
$1 == "KFIT" && $3 >= min_cells + 0 { zp[$2] = $5 }
$1 == "KFITX" { xm[$2] = $4 }
END {
 for (key in zp) {
  if (!(key in xm)) continue
  split(key, p, "|") ; cam = p[1]
  nb[cam]++ ; sx[cam] += xm[key] ; sy[cam] += zp[key] ; sxx[cam] += xm[key] * xm[key] ; sxy[cam] += xm[key] * zp[key]
  if (!(cam in lo) || xm[key] < lo[cam]) lo[cam] = xm[key]
  if (!(cam in hi) || xm[key] > hi[cam]) hi[cam] = xm[key]
 }
 for (cam in nb) {
  if (nb[cam] < min_bins + 0 || hi[cam] - lo[cam] < min_span + 0) continue
  den = nb[cam] * sxx[cam] - sx[cam] * sx[cam]
  if (den <= 0) continue
  k = -1.0 * (nb[cam] * sxy[cam] - sx[cam] * sy[cam]) / den
  if (k < kmin + 0) k = kmin + 0
  if (k > kmax + 0) k = kmax + 0
  printf "%s\t%.4f\t%d\t%.2f\t%.2f\n", cam, k, nb[cam], lo[cam], hi[cam]
 }
}' "$WORK_TMP/kfit_bins.tsv" > "$WORK_TMP/kfit.tsv" || exit 2

# Pass 2: the zero points corrected with the fitted extinction coefficient (the median of the
# cells for the frame), the airmass-corrected limiting magnitude and the found fractions of
# the cells (frames.tsv), and the samples of the baselines (samples.tsv)
awk -F'\t' -v kfit_file="$WORK_TMP/kfit.tsv" -v samples="$WORK_TMP/samples.tsv" -v twilight="$TWILIGHT_SUN_ALT_DEG" -v moon="$SANITY_MOON_BRIGHTENING_MAG" '
function median_of_list(list,   n, a, i, j, t, cnt, s) {
 n = split(list, a, ",") ; cnt = 0 ; split("", s)
 for (i = 1; i <= n; i++) if (a[i] != "NA") { cnt++ ; s[cnt] = a[i] + 0 }
 if (cnt == 0) return "NA"
 for (i = 2; i <= cnt; i++) { t = s[i] ; j = i - 1 ; while (j >= 1 && s[j] > t) { s[j + 1] = s[j] ; j-- } ; s[j + 1] = t }
 if (cnt % 2 == 1) return s[(cnt + 1) / 2]
 return (s[cnt / 2] + s[cnt / 2 + 1]) / 2
}
BEGIN {
 OFS = "\t" ; twilight += 0 ; moon += 0
 while ((getline line < kfit_file) > 0) { split(line, q, "\t") ; kfit[q[1]] = q[2] + 0 }
 close(kfit_file)
 printf "" > samples
}
{
 frame = $1 ; camera = $3 ; field = $4 ; sun = $6 + 0 ; dm = $7 + 0 ; lab = $14 ; dark = $19 ; ok = $20
 k = (camera in kfit) ? kfit[camera] : $21 + 0
 nc = split($16, r, ",") ; split($17, x, ",") ; split($18, fnd, ",")
 cells = "" ; found = ""
 for (i = 1; i <= nc; i++) {
  if (r[i] == "NA") cz = "NA"
  else cz = sprintf("%.4f", r[i] + k * x[i])
  cells = cells (i > 1 ? "," : "") cz
  split(fnd[i], nn, "/")
  if (fnd[i] ~ /^[0-9]+\/[0-9]+$/ && nn[2] + 0 >= 5 && nn[1] + 0 <= nn[2] + 0) ff = sprintf("%.3f", nn[1] / nn[2])
  else ff = "NA"
  found = found (i > 1 ? "," : "") ff
  if (ok && dark && lab != "bad") {
   if (cz != "NA") print "CELL\t" camera "|" field "|" i "\t" cz > samples
   if (ff != "NA") print "FOUND\t" camera "|" field "|" i "\t" ff > samples
  }
 }
 zp = (ok ? median_of_list(cells) : "NA")
 lim = "NA"
 if ($8 != "NA" && $8 != "") lim = sprintf("%.3f", $8 + k * ($15 - 1.0))
 if (ok && dark && lab != "bad") {
  print "NFIELD\t" camera "|" field "\t1" > samples
  if (zp != "NA") print "CAMZP\t" camera "\t" zp > samples
  if ($9 != "NA") print "CAMFWHM\t" camera "\t" $9 > samples
  if (lim != "NA") print "LIM\t" camera "|" field "\t" lim > samples
 }
 # the sky of dark, twilight and moonlit frames for the built-in check
 if ($11 ~ /^[0-9]+([.][0-9]+)?$/ && $6 != "" && $6 != "NA" && $7 != "" && $7 != "NA") {
  if (sun > twilight) print "SKY\t" camera "|twilight\t" $11 > samples
  else if (dm > moon) print "SKY\t" camera "|moon\t" $11 > samples
  else if (dm < 0.05) print "SKY\t" camera "|dark\t" $11 > samples
 }
 print frame, $2, camera, field, $5, $6, $7, zp, lim, $9, $10, $11, $12, $13, lab, cells, found, sprintf("%.4f", k), $22, $23, $24, $25, $15, $26, $27, $28, $29, $30, $31, $32
}' "$WORK_TMP/frames_raw.tsv" > "$WORK_TMP/frames.tsv" || die "could not fit field measurements"
percentiles < "$WORK_TMP/samples.tsv" > "$WORK_TMP/baselines.tsv" || exit 2

# Pass 3: the verdicts. verdicts.tsv: frame, img_dir, verdict, reason, camera, field, details
# frames.tsv: 1 frame 2 img_dir 3 camera 4 field 5 status 6 sun_alt 7 moon_brightening 8 zp_corr
# 9 lim_corr 10 fwhm 11 elongation 12 sky_rate 13 center_alt 14 header_centalt 15 label
# 16 cell zp_corr 17 cell found fraction 18 extinction 19 cell grid 20 cell sky
# 21 meridian side 22 observing night 23 center airmass 24–26 geometry verdict, reason, details
# 27 JD 28 center RA 29 center Dec 30 exposure seconds
awk -F'\t' -v twilight="$TWILIGHT_SUN_ALT_DEG" \
 -v floor_mag="$FLOOR_BELOW_CAMERA_CLEAR_MAG" -v keep_median="$KEEP_MAX_MEDIAN_DEFICIT_MAG" -v reject_median="$REJECT_MIN_MEDIAN_DEFICIT_MAG" \
 -v keep_patch="$KEEP_MAX_PATCH_DEFICIT_MAG" -v reject_patch="$REJECT_MIN_PATCH_DEFICIT_MAG" \
 -v keep_lim="$KEEP_MAX_LIM_DEFICIT_MAG" -v reject_lim="$REJECT_MIN_LIM_DEFICIT_MAG" -v keep_found="$KEEP_MAX_FOUND_DEFICIT" \
 -v reject_found="$REJECT_MIN_FOUND_DEFICIT" -v pair_max="$PAIR_MAX_ZP_DIFFERENCE_MAG" -v fwhm_factor="$FOCUS_MAX_FWHM_FACTOR" \
 -v keep_cell_fraction="$KEEP_MIN_CELL_FRACTION" \
 -v keep_sky="$KEEP_MAX_SKY_RESIDUAL_PERCENT" -v min_sky_nights="$MIN_SKY_REFERENCE_NIGHTS" \
 -v cloud_sky="$CLOUD_MIN_SKY_SPAN_PERCENT" -v cloud_zp="$CLOUD_MIN_ZP_SPAN_MAG" -v cloud_corr="$CLOUD_MAX_SKY_ZP_CORRELATION" \
 -v cloud_patch="$CLOUD_MIN_RELATIVE_PATCH_MAG" \
 -v matched_nights="$MATCHED_SKY_MIN_NIGHTS" -v matched_airmass="$MATCHED_SKY_MAX_AIRMASS" \
 -v matched_span="$MATCHED_SKY_MIN_TEMPLATE_PERCENT" -v matched_similarity="$MATCHED_SKY_MIN_SIMILARITY" \
 -v night_similarity="$MATCHED_SKY_MIN_NIGHT_SIMILARITY" -v matched_excess="$MATCHED_SKY_MAX_EXCESS_PERCENT" \
 -v uniform_median="$UNIFORM_PAIR_MAX_MEDIAN_MAG" -v uniform_patch="$UNIFORM_PAIR_MAX_RELATIVE_PATCH_MAG" \
 -v uniform_found="$UNIFORM_PAIR_MAX_FOUND_DEFICIT" -v uniform_sky="$UNIFORM_PAIR_MAX_SKY_PERCENT" \
 -v uniform_delta_sky="$UNIFORM_PAIR_MAX_DELTA_SKY_PERCENT" -v uniform_delta_cell_zp="$UNIFORM_PAIR_MAX_DELTA_CELL_ZP_MAG" \
 -v uniform_delta_zp="$UNIFORM_PAIR_MAX_DELTA_ZP_MAG" -v registered_pointing="$MAX_REGISTERED_POINTING_DEG" \
 -v uniform_seconds="$UNIFORM_PAIR_MAX_SECONDS" -v uniform_cells="$UNIFORM_PAIR_MIN_CELLS" \
 -v trailed="$TRAILED_MIN_ELONGATION" -v min_field="$MIN_FIELD_FRAMES" -v baselines_file="$WORK_TMP/baselines.tsv" '
function sort_values(values, n,   i, j, v) {
 for (i = 2; i <= n; i++) {
  v = values[i] ; j = i - 1
  while (j >= 1 && values[j] > v) { values[j + 1] = values[j] ; j-- }
  values[j + 1] = v
 }
}
function quantile(values, n, fraction,   rank, i) {
 rank = 1 + fraction * (n - 1) ; i = int(rank)
 if (i == n) return values[i]
 return values[i] + (rank - i) * (values[i + 1] - values[i])
}
function sky_span(pattern, n,   i, sorted) {
 for (i = 1; i <= n; i++) sorted[i] = pattern[i]
 sort_values(sorted, n)
 return quantile(sorted, n, 0.95) - quantile(sorted, n, 0.05)
}
# The centred quadratic basis is orthogonal on a complete rectangular cell grid.
function sky_terms(i, nx, ny, terms,   x, y) {
 x = (i - 1) % nx - (nx - 1) / 2
 y = int((i - 1) / nx) - (ny - 1) / 2
 terms[1] = 1 ; terms[2] = x ; terms[3] = y ; terms[4] = x * y
 terms[5] = x * x - (nx * nx - 1) / 12
 terms[6] = y * y - (ny * ny - 1) / 12
}
# Remove a smooth quadratic surface. Use percent of the median for sky and native magnitudes for zero points.
function cell_residuals(layout, values, pattern, percent,   size, cells, nx, ny, n, i, k, terms, sums, norms, smooth, med) {
 if (layout !~ /^[0-9]+x[0-9]+$/) return 0
 split(layout, size, "x") ; nx = size[1] + 0 ; ny = size[2] + 0
 n = split(values, cells, ",")
 if (nx < 3 || ny < 3 || n != nx * ny) return 0
 for (i = 1; i <= n; i++) {
  if (cells[i] !~ /^-?[0-9]+(\.[0-9]+)?$/ || (percent && cells[i] + 0 <= 0)) return 0
  sky_terms(i, nx, ny, terms)
  for (k = 1; k <= 6; k++) { sums[k] += terms[k] * cells[i] ; norms[k] += terms[k] * terms[k] }
 }
 for (i = 1; i <= n; i++) {
  sky_terms(i, nx, ny, terms) ; smooth = 0
  for (k = 1; k <= 6; k++) smooth += terms[k] * sums[k] / norms[k]
  pattern[i] = cells[i] - smooth
 }
 if (percent) { sort_values(cells, n) ; med = quantile(cells, n, 0.5) }
 for (i = 1; i <= n; i++) {
  if (percent) pattern[i] *= 100 / med
  if (sprintf("%g", pattern[i]) !~ /^-?[0-9]/) return 0
 }
 return n
}
function pattern_similarity(a, b, n,   i, dot, aa, bb) {
 for (i = 1; i <= n; i++) { dot += a[i] * b[i] ; aa += a[i] ^ 2 ; bb += b[i] ^ 2 }
 return (aa > 0 && bb > 0 ? dot / sqrt(aa * bb) : 0)
}
function cloud_evidence(layout, zp_cells, sky, n,   zp_pattern, zspan, sspan, corr) {
 if (cell_residuals(layout, zp_cells, zp_pattern, 0) != n) return ""
 zspan = sky_span(zp_pattern, n) ; sspan = sky_span(sky, n)
 if (zspan < cloud_zp || sspan < cloud_sky) return ""
 corr = pattern_similarity(sky, zp_pattern, n)
 if (corr > cloud_corr) return ""
 return sprintf(" cloud_sky_zp_corr=%.4f cloud_sky_span_pct=%.3f cloud_zp_span_mag=%.4f", corr, sspan, zspan)
}
function median_sky_template(candidates, count, n, typical,   cell, j, values) {
 for (cell = 1; cell <= n; cell++) {
  for (j = 1; j <= count; j++) values[j] = f_sky[candidates[j], cell]
  sort_values(values, count)
  typical[cell] = quantile(values, count, 0.5)
 }
}
# Subtract strong sky structure if it recurs in the same camera/field and meridian side.
# The reference is the cellwise median, with one photometric frame per other dark night.
function subtract_sky_reference(i, pattern, n, visual,   group, j, ref, count, candidates, cell, typical, nearest, nearest_delta, delta) {
 group = f_sky_group[i]
 for (j = 1; j <= n_sky_refs[visual, group]; j++) {
  ref = sky_refs[visual, group, j]
  if (f_night[ref] == f_night[i]) continue
  candidates[++count] = ref
  delta = (f_night[ref] - f_night[i]) ^ 2
  if (!nearest || delta < nearest_delta || (delta == nearest_delta && f_frame[ref] < f_frame[nearest])) {
   nearest = ref ; nearest_delta = delta
  }
 }
 if (count < min_sky_nights) return 0
 if (visual) f_visual_ref[i] = f_frame[nearest]
 median_sky_template(candidates, count, n, typical)
 if (!visual && sky_span(typical, n) <= keep_sky) return 0
 for (cell = 1; cell <= n; cell++) pattern[cell] -= typical[cell]
 return count
}
function absolute(x) { return (x < 0 ? -x : x) }
function same_pointing(i, j,   dx, dy, dz) {
 dx = f_x[i] - f_x[j] ; dy = f_y[i] - f_y[j] ; dz = f_z[i] - f_z[j]
 return (dx * dx + dy * dy + dz * dz <= registered_chord_squared)
}
# Test a sky-only REVIEW against dark, photometric exposures at the same pointing.
# Select the highest zero point per earlier night after matching the exposure and pointing.
function matched_sky_evidence(i,   group, k, j, night, best, count, candidates, n, cell, target, typical, span, similarity, excess, single, supporting) {
 if (!f_exptime[i] || f_airmass[i] > matched_airmass || bad_upload[f_img[i]] || best_pair_zp[f_img[i]] - f_zp[i] > pair_max) return ""
 group = f_sky_group[i]
 for (k = 1; k <= n_registered_refs[group]; k++) {
  j = registered_refs[group, k] ; night = f_night[j]
  if (night >= f_night[i] || f_img[j] == f_img[i] || f_exptime[j] != f_exptime[i] || !same_pointing(i, j)) continue
  if (bad_upload[f_img[j]] || measured_cloud[f_img[j]] || best_pair_zp[f_img[j]] - f_zp[j] > pair_max) continue
  if (!(night in best) || f_zp[j] + 0 > f_zp[best[night]] + 0 ||
      (f_zp[j] == f_zp[best[night]] && f_frame[j] < f_frame[best[night]])) best[night] = j
 }
 for (night in best) candidates[++count] = best[night]
 if (count < matched_nights) return ""
 n = f_n_sky[i]
 median_sky_template(candidates, count, n, typical)
 span = sky_span(typical, n)
 if (span < matched_span) return ""
 for (cell = 1; cell <= n; cell++) target[cell] = f_sky[i, cell]
 similarity = pattern_similarity(target, typical, n)
 if (similarity < matched_similarity) return ""
 # A median of two nights can be dominated by one structured exposure.
 for (k = 1; k <= count; k++) {
  j = candidates[k]
  for (cell = 1; cell <= n; cell++) single[cell] = f_sky[j, cell]
  if (sky_span(single, n) >= matched_span && pattern_similarity(target, single, n) >= night_similarity) supporting++
 }
 if (supporting < matched_nights) return ""
 for (cell = 1; cell <= n; cell++) target[cell] -= typical[cell]
 excess = sky_span(target, n)
 if (excess > matched_excess) return ""
 return sprintf(" matched_sky_nights=%d matched_sky_supporting_nights=%d matched_sky_template_pct=%.3f matched_sky_similarity=%.4f matched_sky_excess_pct=%.3f", count, supporting, span, similarity, excess)
}
# Compare the nearest registered exposure. Use 10th to 90th percentile spans
# for the change in background and zero point across the field.
function uniform_pair_evidence(i,   img, k, j, mate, dt, seconds, n, cell, zcount, sky_delta, zp_delta, a, b, sky_span_pct, zp_span) {
 img = f_img[i]
 if (bad_upload[img]) return ""
 for (k = 1; k <= n_pair_members[img]; k++) {
  j = pair_members[img, k]
  if (j == i || f_sky_group[i] != f_sky_group[j] || f_night[i] != f_night[j]) continue
  if ((f_verdict[j] != "KEEP" && f_reason[j] != "transparency") || best_pair_zp[img] - f_zp[j] > pair_max) continue
  dt = 86400 * absolute(f_jd[i] - f_jd[j])
  if (dt <= 0 || dt > uniform_seconds) continue
  if (!same_pointing(i, j)) continue
  if (!mate || dt < seconds || (dt == seconds && f_frame[j] < f_frame[mate])) { mate = j ; seconds = dt }
 }
 if (!mate || absolute(f_zp[i] - f_zp[mate]) > uniform_delta_zp) return ""
 n = f_n_sky[i]
 split(f_pair_cells[i], a, ",") ; split(f_pair_cells[mate], b, ",")
 for (cell = 1; cell <= n; cell++) {
  sky_delta[cell] = f_sky[i, cell] - f_sky[mate, cell]
  if (a[cell] != "NA" && a[cell] != "" && b[cell] != "NA" && b[cell] != "") zp_delta[++zcount] = a[cell] - b[cell]
 }
 if (zcount < uniform_cells) return ""
 sort_values(sky_delta, n) ; sort_values(zp_delta, zcount)
 sky_span_pct = quantile(sky_delta, n, 0.9) - quantile(sky_delta, n, 0.1)
 zp_span = quantile(zp_delta, zcount, 0.9) - quantile(zp_delta, zcount, 0.1)
 if (sky_span_pct > uniform_delta_sky || zp_span > uniform_delta_cell_zp) return ""
 return " uniform_pair_mate=" f_frame[mate] " uniform_pair_sky_delta_pct=" sprintf("%.3f", sky_span_pct) " uniform_pair_zp_span_mag=" sprintf("%.3f", zp_span) " uniform_pair_seconds=" sprintf("%.1f", seconds)
}
BEGIN {
 twilight += 0 ; floor_mag += 0 ; keep_median += 0 ; reject_median += 0 ; keep_patch += 0 ; reject_patch += 0
 keep_lim += 0 ; reject_lim += 0
 keep_found += 0 ; reject_found += 0 ; pair_max += 0 ; fwhm_factor += 0 ; trailed += 0 ; min_field += 0
 keep_cell_fraction += 0 ; keep_sky += 0 ; min_sky_nights += 0
 radians = atan2(0, -1) / 180
 registered_chord_squared = (2 * sin(registered_pointing * radians / 2)) ^ 2
 while ((getline line < baselines_file) > 0) {
  split(line, b, "\t") ; key = b[1] "|" b[2]
  n_base[key] = b[3] ; median_base[key] = b[4] ; pct_base[key] = b[5]
 }
 close(baselines_file)
}
{
 frame = $1 ; img = $2 ; camera = $3 ; field = $4 ; status = $5 ; sun = $6 + 0 ; dm = $7 + 0
 zp = $8 ; lim = $9 ; fwhm = $10 ; elong = $11 ; lab = $15 ; cells = $16 ; found = $17
 if (lab == "bad") bad_upload[img] = 1
 verdict = "" ; reason = "" ; details = ""
 n_cmp = 0 ; lim_deficit = -99
 cam_clear = ("CAMZP|" camera in pct_base) ? pct_base["CAMZP|" camera] : "NA"
 cam_fwhm = ("CAMFWHM|" camera in median_base) ? median_base["CAMFWHM|" camera] : "NA"
 n_field = ("NFIELD|" camera "|" field in n_base) ? n_base["NFIELD|" camera "|" field] + 0 : 0
 # the largest loss of Tycho-2 stars in a cell against the usual fraction of that cell (1 for a
 # field with few frames)
 max_found_deficit = 0 ; local_found = 0 ; n_found = 0 ; split("", found_deficits)
 nfc = split(found, ff, ",")
 for (i = 1; i <= nfc; i++) {
  if (ff[i] == "NA" || ff[i] == "") continue
  n_found++
  key = "FOUND|" camera "|" field "|" i
  usual = 1.0
  if ((key in pct_base) && n_base[key] + 0 >= min_field) usual = pct_base[key] + 0
  d = usual - ff[i]
  found_deficits[n_found] = d
  if (d > max_found_deficit) max_found_deficit = d
 }
 if (n_found >= 3) {
  sort_values(found_deficits, n_found)
  local_found = max_found_deficit - quantile(found_deficits, n_found, 0.5)
 }
 if ($24 != "KEEP") { verdict = $24 ; reason = $25 ; details = $26 }
 else if (status != "OK" || zp == "NA") { verdict = "REJECT" ; reason = "no_stars" }
 else if (max_found_deficit >= reject_found && local_found > keep_found) { verdict = "REJECT" ; reason = "obstructed" ; details = "max_found_deficit=" sprintf("%.3f", max_found_deficit) " local_found_deficit=" sprintf("%.3f", local_found) }
 else if (fwhm != "NA" && cam_fwhm != "NA" && fwhm + 0 > fwhm_factor * cam_fwhm) { verdict = "REJECT" ; reason = "focus" ; details = "fwhm=" fwhm " camera_median=" cam_fwhm }
 else if (elong != "NA" && elong + 0 > trailed) { verdict = "REJECT" ; reason = "trailed" ; details = "elongation=" elong }
 else {
  # transparency against the clear level of the field, cell by cell (sorted deficits: the
  # median cell and the third-worst cell), and the limiting magnitude
  split("", deficit)
  nc = split(cells, c, ",")
  for (i = 1; i <= nc; i++) {
   key = "CELL|" camera "|" field "|" i
   if (c[i] == "NA" || c[i] == "" || !(key in pct_base) || n_base[key] + 0 < min_field) continue
   n_cmp++ ; deficit[n_cmp] = pct_base[key] - c[i]
  }
  sort_values(deficit, n_cmp)
  median_deficit = 0 ; patch_deficit = 0
  if (n_cmp > 0) {
   if (n_cmp % 2 == 1) median_deficit = deficit[(n_cmp + 1) / 2]
   else median_deficit = (deficit[n_cmp / 2] + deficit[n_cmp / 2 + 1]) / 2
   patch_deficit = deficit[n_cmp]
   if (n_cmp >= 3) patch_deficit = deficit[n_cmp - 2]
  }
  key = "LIM|" camera "|" field
  if (lim != "NA" && (key in pct_base) && n_base[key] + 0 >= min_field) lim_deficit = pct_base[key] - lim
  found_text = " max_found_deficit=" sprintf("%.3f", max_found_deficit)
  if (n_field < min_field || n_cmp == 0) {
   # a field with too few dark-time frames: the camera clear sky alone
   if (cam_clear == "NA") { verdict = "REVIEW" ; reason = "no_baseline" }
   else {
    d = cam_clear - zp
    details = "below_camera_clear=" sprintf("%.3f", d) " field_frames=" n_field found_text
    verdict = "REVIEW" ; reason = "few_field_frames"
   }
  } else {
   lim_text = "NA"
   if (lim_deficit != -99) lim_text = sprintf("%.3f", lim_deficit)
   patch_excess = patch_deficit - median_deficit
   details = "median_cell_deficit=" sprintf("%.3f", median_deficit) " patch_deficit=" sprintf("%.3f", patch_deficit) " relative_patch_mag=" sprintf("%.3f", patch_excess) " lim_deficit=" lim_text found_text
   # Uniform dust or a global loss of depth alone is ambiguous. Require localized
   # stellar losses as well before assigning an automatic photometric rejection.
   if ((median_deficit >= reject_median || patch_deficit >= reject_patch || lim_deficit >= reject_lim) &&
       (patch_excess > keep_patch || local_found > keep_found)) { verdict = "REJECT" ; reason = "clouds" }
   else if (median_deficit <= keep_median && patch_deficit <= keep_patch && lim_deficit <= keep_lim && max_found_deficit <= keep_found) { verdict = "KEEP" ; reason = "clear" }
   else { verdict = "REVIEW" ; reason = "transparency" }
  }
  # the floor: never keep unseen a frame far below the camera clear sky
  if (verdict == "KEEP" && cam_clear != "NA" && cam_clear - zp > floor_mag) { verdict = "REVIEW" ; reason = "below_camera_clear_sky" ; details = details " below_camera_clear=" sprintf("%.3f", cam_clear - zp) }
 }
 nf++
 if ($24 == "KEEP" && status == "OK" && (verdict == "KEEP" || verdict == "REVIEW" || lab == "good")) {
  n_sky = cell_residuals($19, $20, pattern, 1)
  airmass = $23 + 0
  full_grid = ($19 == "6x4" && n_sky == 24 && nc == 24 && nfc == 24 && n_cmp == 24 && n_found == 24 &&
               $23 ~ /^[0-9]+(\.[0-9]+)?$/ && airmass >= 1)
  # A stationary zero-point pattern plus uniform dimming is insufficient: the
  # stellar losses must also vary relative to the cell baselines of this field.
  if (full_grid && reason == "transparency" && patch_excess >= cloud_patch) {
   evidence = cloud_evidence($19, cells, pattern, n_sky)
   details = details evidence
   if (evidence != "" && lab == "none") measured_cloud[img] = 1
  }
  complete = (n_sky > 0 && n_sky == nc && n_sky == nfc && n_cmp >= keep_cell_fraction * n_sky && n_found >= keep_cell_fraction * n_sky && lim_deficit != -99 && airmass >= 1)
  if (verdict == "KEEP" && !complete) {
   verdict = "REVIEW" ; reason = "incomplete_measurements"
   details = details " sky_cells=" n_sky " compared_cells=" n_cmp " found_cells=" n_found " airmass=" $23
  }
  if (n_sky > 0) {
   group = camera "|" field "|" $19 "|" $21
   f_sky_group[nf] = group ; f_night[nf] = $22 ; f_n_sky[nf] = n_sky ; f_airmass[nf] = airmass
   for (i = 1; i <= n_sky; i++) f_sky[nf, i] = pattern[i]
   if (complete && (verdict == "KEEP" || reason == "transparency") && lab != "bad" &&
       $21 != "NA" && $22 != "NA" && $27 ~ /^[0-9]+(\.[0-9]+)?$/ && $27 + 0 > 0 &&
       $28 ~ /^[0-9]+(\.[0-9]+)?$/ && $28 <= 360 &&
       $29 ~ /^-?[0-9]+(\.[0-9]+)?$/ && $29 >= -90 && $29 <= 90) {
    ra = $28 * radians ; dec = $29 * radians
    f_x[nf] = cos(dec) * cos(ra) ; f_y[nf] = cos(dec) * sin(ra) ; f_z[nf] = sin(dec)
    f_jd[nf] = $27
    if (full_grid && field != "" && field != "NA" && $30 ~ /^[0-9]+(\.[0-9]+)?$/ && $30 + 0 > 0) f_exptime[nf] = $30 + 0
    if (n_sky >= uniform_cells) {
     f_pair_cells[nf] = cells ; pair_members[img, ++n_pair_members[img]] = nf
     if (lab == "none" && reason == "transparency" && median_deficit > keep_median && median_deficit <= uniform_median &&
         patch_excess <= uniform_patch && patch_deficit <= keep_patch && max_found_deficit <= uniform_found &&
         lim_deficit <= keep_lim && (cam_clear == "NA" || cam_clear - zp <= floor_mag)) f_uniform[nf] = 1
    }
   }
   if ($21 != "NA" && $22 != "NA" && sun <= twilight && dm <= 0.05 && zp != "NA" && lab != "bad") {
    ref_key = group SUBSEP $22
    if (verdict == "KEEP") {
     if (f_exptime[nf]) registered_refs[group, ++n_registered_refs[group]] = nf
     if (!(ref_key in best_ref) || zp + 0 > f_zp[best_ref[ref_key]] + 0) best_ref[ref_key] = nf
    }
    if (lab == "good" && (!(ref_key in visual_ref) || zp + 0 > f_zp[visual_ref[ref_key]] + 0)) visual_ref[ref_key] = nf
   }
  }
 }
 if ($24 == "KEEP" && zp != "NA" && (!(img in best_pair_zp) || zp + 0 > best_pair_zp[img])) best_pair_zp[img] = zp + 0
 f_frame[nf] = frame ; f_img[nf] = img ; f_verdict[nf] = verdict ; f_reason[nf] = reason ; f_camera[nf] = camera ; f_field[nf] = field ; f_details[nf] = details ; f_zp[nf] = zp
}
END {
 for (key in best_ref) {
  split(key, parts, SUBSEP) ; group = parts[1]
  sky_refs[0, group, ++n_sky_refs[0, group]] = best_ref[key]
 }
 for (key in visual_ref) {
  split(key, parts, SUBSEP) ; group = parts[1]
  sky_refs[1, group, ++n_sky_refs[1, group]] = visual_ref[key]
 }
 for (i = 1; i <= nf; i++) {
  if (f_verdict[i] != "KEEP" && !f_uniform[i]) continue
  n = f_n_sky[i]
  for (j = 1; j <= n; j++) pattern[j] = f_sky[i, j]
  raw_span = sky_span(pattern, n) ; excess = raw_span ; refs_used = 0
  if (raw_span > keep_sky) {
   refs_used = subtract_sky_reference(i, pattern, n, 0)
   if (refs_used) excess = sky_span(pattern, n)
  }
  if (f_uniform[i]) {
   if (excess <= uniform_sky && best_pair_zp[f_img[i]] - f_zp[i] <= pair_max) {
    f_uniform_sky_ok[i] = 1 ; f_uniform_sky[i] = excess
   }
   continue
  }
  f_details[i] = f_details[i] " sky_residual_pct=" sprintf("%.3f", raw_span) " sky_excess_pct=" sprintf("%.3f", excess) " sky_reference_nights=" refs_used " airmass=" f_airmass[i]
  if (excess > keep_sky) { f_verdict[i] = "REVIEW" ; f_reason[i] = "sky_structure" }
 }
 # the two (or more) frames of an upload: the worse one goes to review when they disagree
 for (i = 1; i <= nf; i++) {
  if (f_verdict[i] == "KEEP" && f_zp[i] != "NA") {
   delta = best_pair_zp[f_img[i]] - f_zp[i]
   if (delta > pair_max) { f_verdict[i] = "REVIEW" ; f_reason[i] = "pair_mismatch" ; f_details[i] = f_details[i] " pair_difference=" sprintf("%.3f", delta) }
  }
  if (f_uniform_sky_ok[i]) {
   evidence = uniform_pair_evidence(i)
   if (evidence != "") f_details[i] = f_details[i] " uniform_pair_sky_excess_pct=" sprintf("%.3f", f_uniform_sky[i]) evidence
  }
  if (f_reason[i] == "sky_structure") f_details[i] = f_details[i] matched_sky_evidence(i)
  # The independent visual template provides context only; it cannot promote a frame.
  n = f_n_sky[i]
  if (f_verdict[i] == "REVIEW" && n > 0) {
   for (j = 1; j <= n; j++) pattern[j] = f_sky[i, j]
   nref = subtract_sky_reference(i, pattern, n, 1)
   if (nref) f_details[i] = f_details[i] " visual_reference_nights=" nref " visual_sky_excess_pct=" sprintf("%.3f", sky_span(pattern,n)) " clear_reference=" f_visual_ref[i]
  }
 }
 for (i = 1; i <= nf; i++) printf "%s\t%s\t%s\t%s\t%s\t%s\t%s\n", f_frame[i], f_img[i], f_verdict[i], f_reason[i], f_camera[i], f_field[i], f_details[i]
}' "$WORK_TMP/frames.tsv" > "$WORK_TMP/primary.tsv" || die "could not determine frame quality verdicts"
python3 "$SCRIPTDIR/archive_quality_context.py" --quality "$QUALITY_DIR" --primary "$WORK_TMP/primary.tsv" \
 --labels "$WORK_TMP/labels.tsv" > "$WORK_TMP/verdicts.tsv" || exit 2
VERDICTS="$QUALITY_DIR/verdicts_${RUN_STAMP}.tsv"
mv "$WORK_TMP/verdicts.tsv" "$VERDICTS" || exit 2

##### Built-in checks #####
SANITY_FAILED=0
if [ -s "$WORK_TMP/kfit.tsv" ]; then
 awk -F'\t' '{ printf "extinction: %s k=%s mag/airmass from %d airmass bins, airmass %s to %s\n", $1, $2, $3, $4, $5 }' "$WORK_TMP/kfit.tsv"
else
 echo "extinction: not enough dark-time cells for a fit - the camera table values are used"
fi
# 1. Twilight and moonlit frames must have a brighter sky than dark-time frames, per camera
SKY_CHECK=$(awk -F'\t' -v min_n="$SANITY_MIN_FRAMES" -v excess="$SANITY_MIN_SKY_EXCESS_MAG" '
$1 == "SKY" { split($2, p, "|") ; n[p[1] "|" p[2]] = $3 ; med[p[1] "|" p[2]] = $4 ; cams[p[1]] = 1 }
END {
 factor = 10 ^ (0.4 * excess)
 for (c in cams) {
  if (!((c "|dark") in n) || n[c "|dark"] < min_n + 0) { print "SKIPPED " c " (fewer than " min_n " dark frames)" ; continue }
  for (k = 1; k <= 2; k++) {
   cl = "twilight"
   if (k == 2) cl = "moon"
   if (!((c "|" cl) in n) || n[c "|" cl] < min_n + 0) { print "SKIPPED " c " " cl " (fewer than " min_n " frames)" ; continue }
   status = "OK"
   if (med[c "|" cl] + 0 < factor * med[c "|dark"]) status = "FAILED"
   print status " " c " " cl " sky " med[c "|" cl] " ADU/s vs dark " med[c "|dark"] " ADU/s"
  }
 }
}' "$WORK_TMP/baselines.tsv") || exit 2
echo "$SKY_CHECK" | grep -v '^$' | sed 's/^/check: sky: /'
if echo "$SKY_CHECK" | grep -q '^FAILED'; then
 SANITY_FAILED=1
fi
# 2. The computed altitude of the frame centre against the CENTALT header keyword
ALT_CHECK=$(awk -F'\t' -v maxdiff="$SANITY_MAX_ALT_DIFFERENCE_DEG" -v min_frac="$SANITY_MIN_GOOD_ALT_FRACTION" -v min_n="$SANITY_MIN_FRAMES" '
$14 != "NA" && $14 != "" { n[$3]++ ; d = $13 - $14 ; if (d < 0) d = -d ; if (d <= maxdiff + 0) good[$3]++ }
END {
 for (c in n) {
  if (n[c] < min_n + 0) { print "SKIPPED " c " (" n[c] " frames with CENTALT)" ; continue }
  frac = good[c] / n[c]
  status = "OK"
  if (frac < min_frac + 0) status = "FAILED"
  printf "%s %s %d of %d frames within %s deg of CENTALT\n", status, c, good[c], n[c], maxdiff
 }
}' "$WORK_TMP/frames.tsv") || exit 2
echo "$ALT_CHECK" | grep -v '^$' | sed 's/^/check: altitude: /'
if echo "$ALT_CHECK" | grep -q '^FAILED'; then
 SANITY_FAILED=1
fi

##### Report #####
log "verdicts of $(wc -l < "$VERDICTS" | tr -d ' ') measured frames (in $VERDICTS):"
awk -F'\t' '{ n[$5 " " $3 " " $4]++ } END { for (k in n) printf "  %-60s %d\n", k, n[k] }' "$VERDICTS" | sort

if [ "$SANITY_FAILED" -ne 0 ]; then
 log "A built-in check failed. Inspect the camera sky and altitude checks above before moving frames."
 exit 3
fi
if [ "$EXECUTE" -eq 1 ]; then
 if [ -n "$FINALIZE_TTU" ]; then
  EXECUTE_ARGS+=(--finalize-ttu "$FINALIZE_TTU")
 else
  EXECUTE_ARGS+=(--apply-visual)
 fi
 PLAN="$QUALITY_DIR/moves_${RUN_STAMP}.tsv"
else
 PLAN="$QUALITY_DIR/plan_${RUN_STAMP}.tsv"
fi
queue_tool reconcile --verdicts "$VERDICTS" --plan "$PLAN" "${EXECUTE_ARGS[@]}" || exit 2
if [ -n "$LABEL_SAMPLE_DIR" ]; then
 python3 "$SCRIPTDIR/archive_quality_sample.py" make --workdir "$WORKDIR" --verdicts "$VERDICTS" \
  --output "$LABEL_SAMPLE_DIR" --count "$LABEL_SAMPLE_N" --remember --lock-fd 9 || exit 2
fi
exit "$MEASUREMENT_EXIT"
