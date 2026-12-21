#!/usr/bin/env bash
#
# sort_workdir_images.sh - sort the processed image directories (img_*) of the
# upload work directory (IMAGE_DATA_ROOT, the uploads/ tree) into three
# directories, by the outcome of their transient-search run.
#
# autoprocess.sh leaves the images of every upload in IMAGE_DATA_ROOT/img_<S>
# (raw frames, fd_* dark/flat-calibrated frames, wcs_fd_* plate-solved frames,
# fd_*.cat SExtractor sidecars) and the report in results_<timestamp>_<S>.
# combine_reports.sh writes one row per report into the nightly
# <date>_<evening|morning>_summary.html. Every img_<S> whose run finished at
# least --min-age-hours ago (default 48) is sorted by its summary row:
#
#  GOOD   status OK           -> the wcs_fd_* FITS files (fully calibrated
#          images) go to <staging>/img_<S>/ for archive quality checks;
#          every other file of the directory
#          (raw frames, fd_* frames, catalogs) goes to <other>/img_<S>/
#  NOREF  not OK, error "ERROR: too few refereence images for the field ..."
#          (no reference images for this field - the frames cannot be
#          calibrated yet)    -> the whole directory to <noref>/img_<S>/
#  OTHER  everything else (any other ERROR, CAMERA STUCK, ROOF CLOSED, field
#          excluded from the combined report) -> the whole directory to
#          <other>/img_<S>/
#
# The default destinations are frame_quality/review/, no_reference_image/,
# and other_images_to_delete/ under the work directory. Keep the img_<S>
# names for measurement, restoration to good_wcs_fd_images/, and Fastplot.
# A destination can be a symlink to another drive.
#
# A directory that cannot be judged safely is left in place and reported: a
# file in it is younger than --min-age-hours, a vast_* working copy of its run
# still exists (run in progress or crashed), it has no results_* directory, a
# results directory of it has no summary row (the run never completed), it
# contains subdirectories or symlinks, or its name is not autoprocess-style.
#
# The per-field report's original FITS download links still point into
# uploads/img_<S>/. Forced photometry links the sorted frames at their new
# URLs. Fastplot resolves the report's frame names against the archive trees.
#
# The run ends by listing the destination directories that received files,
# with the number of files and GiB placed in each - also when a failed move
# stops it; a dry run lists where --execute would place them.
# sort_workdir_images_logs/manifest_*.tsv records the source, destination
# and outcome of each attempted move.
#
# DRY RUN BY DEFAULT. Nothing is moved without --execute. Run as the owner of
# the work directory (sudo -u apache) or as root, by hand or from cron. The
# execute lock also excludes archive quality moves. Cron example (daily at noon):
#   0 12 * * * apache cd /var/www/tau.kirx.net/cgi-bin/unmw && ./sort_workdir_images.sh --execute > uploads/sort_workdir_images_cron.txt 2>&1
# Never a CGI entry point: it refuses to run in a CGI environment and
# .htaccess denies web access to every .sh file.
#
# Usage:
#   ./sort_workdir_images.sh [options]
#     --execute                 move the files (default: report only)
#     --ttu-cleanup             cron mode, TTU only. With --execute, permanently
#                               delete OTHER files and staged uploads' intermediates
#     --workdir DIR             work directory holding the img_* directories (default: IMAGE_DATA_ROOT from local_config.sh)
#     --summary-dir DIR         directory holding the *_summary.html files and the results_*/vast_* directories
#                               when it differs from the work directory (default: DATA_PROCESSING_ROOT
#                               from local_config.sh, else the work directory)
#     --good DIR                staging destination for wcs_fd_ images (default: <workdir>/frame_quality/review)
#     --noref DIR               destination of the no-reference-image directories (default: <workdir>/no_reference_image)
#     --other DIR               destination of everything else (default: <workdir>/other_images_to_delete)
#     --min-age-hours N         leave directories with files younger than N hours (default 48)
#     --limit N                 move at most N directories in this run
#     --only GOOD|NOREF|OTHER   move only the directories of this category
#     --keep-catalogs           stage the fd_*.cat/.cat.aperture sidecars with the solved images
#     --too-many-candidates-as-good
#                               treat ERROR rows caused only by the combined-report candidate
#                               limit ("too many candidates ...") as GOOD
#     -h, --help
#
# Exit codes: 0 done (or dry run), 1 usage/configuration error, 2 a move
# failed (the run stops there; rerun to finish - a partly moved directory is
# recognised and completed, existing files are never overwritten).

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

EXECUTE=0
WORKDIR=""
SUMMARY_DIR=""
DEST_GOOD=""
DEST_NOREF=""
DEST_OTHER=""
MIN_AGE_HOURS=48
LIMIT=0
ONLY=""
KEEP_CATALOGS=0
TOO_MANY_AS_GOOD=0
TTU_CLEANUP=0

# The exact message transient_factory_test31.sh writes when a field has fewer
# than two reference images (historical "refereence" spelling; the pattern also
# accepts the corrected spelling).
NOREF_REGEX='ERROR: too few refere+nce images for the field'
# combine_reports.sh writes this comment when a completed run is left out of
# the combined report because of the candidate-number limits.
TOO_MANY_REGEX='^too many candidates \('

usage() {
 sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
 sed -n '/^# Usage:/,/^# Exit codes/p' "$0" | sed 's/^# \{0,1\}//'
}

die() {
 echo "ERROR: $*" >&2
 exit 1
}

while [ $# -gt 0 ]; do
 case "$1" in
  --execute) EXECUTE=1 ;;
  --ttu-cleanup) TTU_CLEANUP=1 ;;
  --workdir) shift; WORKDIR="${1:-}" ;;
  --summary-dir) shift; SUMMARY_DIR="${1:-}" ;;
  --good) shift; DEST_GOOD="${1:-}" ;;
  --noref) shift; DEST_NOREF="${1:-}" ;;
  --other) shift; DEST_OTHER="${1:-}" ;;
  --min-age-hours) shift; MIN_AGE_HOURS="${1:-}" ;;
  --limit) shift; LIMIT="${1:-}" ;;
  --only) shift; ONLY="${1:-}" ;;
  --keep-catalogs) KEEP_CATALOGS=1 ;;
  --too-many-candidates-as-good) TOO_MANY_AS_GOOD=1 ;;
  -h|--help) usage; exit 0 ;;
  *) die "unknown option $1 (see --help)" ;;
 esac
 shift
done

if [ "$TTU_CLEANUP" -eq 1 ] && [ "$KEEP_CATALOGS" -eq 1 ]; then
 die "--ttu-cleanup cannot be combined with --keep-catalogs"
fi
case "$MIN_AGE_HOURS" in ''|*[!0-9]*) die "--min-age-hours needs a whole number of hours" ;; esac
case "$LIMIT" in ''|*[!0-9]*) die "--limit needs a whole number" ;; esac
if [ -n "$ONLY" ]; then
 case "$ONLY" in GOOD|NOREF|OTHER) ;; *) die "--only takes GOOD, NOREF or OTHER" ;; esac
fi
for cmd in find stat awk sort flock readlink mktemp mv cp python3; do
 command -v "$cmd" >/dev/null 2>&1 || die "required command '$cmd' is not installed"
done

##### Configuration #####
# Only IMAGE_DATA_ROOT is needed from local_config.sh; read it in a subshell
# (sourcing the file also activates the Python venv and exports notification
# settings).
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
# The summaries are written where combine_reports.sh runs (DATA_PROCESSING_ROOT),
# the results_* directories where autoprocess.sh creates them; both are the work
# directory itself on a standard installation. Both places are searched.
[ -n "$SUMMARY_DIR" ] || SUMMARY_DIR=$(read_config_var DATA_PROCESSING_ROOT)
[ -n "$SUMMARY_DIR" ] || SUMMARY_DIR="$WORKDIR"
[ -d "$SUMMARY_DIR" ] || die "summary directory $SUMMARY_DIR does not exist"
SUMMARY_DIR=$(readlink -f "$SUMMARY_DIR")
SEARCH_DIRS=( "$WORKDIR" )
[ "$SUMMARY_DIR" = "$WORKDIR" ] || SEARCH_DIRS+=( "$SUMMARY_DIR" )
QUALITY_DIR="$WORKDIR/frame_quality"
[ -n "$DEST_GOOD" ] || DEST_GOOD="$QUALITY_DIR/review"
[ -n "$DEST_NOREF" ] || DEST_NOREF="$WORKDIR/no_reference_image"
[ -n "$DEST_OTHER" ] || DEST_OTHER="$WORKDIR/other_images_to_delete"
if [ "$TTU_CLEANUP" -eq 1 ]; then
 [ "$DEST_GOOD" = "$QUALITY_DIR/review" ] || die "TTU cleanup requires the standard staging folder"
 DEST_OTHER="PERMANENT DELETION"
fi
LOG_DIR="$WORKDIR/sort_workdir_images_logs"

# A destination may not be the work directory itself, and a destination inside
# the work directory may not carry a name the pipeline scans for.
check_destination() {
 local label="$1" dir="$2" base
 base=$(basename "$dir")
 case "$base" in
  img_*|results_*|vast_*|web_upload_*|monitoring|bad|.*) die "$label: the name $base clashes with the directories the pipeline uses" ;;
 esac
 if [ -e "$dir" ]; then
  [ -d "$dir" ] || die "$label $dir exists and is not a directory"
  [ "$(readlink -f "$dir")" != "$WORKDIR" ] || die "$label must not be the work directory itself"
 fi
}
check_destination "--good" "$DEST_GOOD"
check_destination "--noref" "$DEST_NOREF"
if [ "$TTU_CLEANUP" -eq 0 ]; then check_destination "--other" "$DEST_OTHER"; fi
[ "$DEST_GOOD" != "$DEST_NOREF" ] && [ "$DEST_GOOD" != "$DEST_OTHER" ] && [ "$DEST_NOREF" != "$DEST_OTHER" ] || die "the three destinations must be different directories"

MIN_AGE_SEC=$((MIN_AGE_HOURS * 3600))
NOW=$(date +%s)
RUN_STAMP=$(date '+%Y%m%d_%H%M%S_%N')

echo "sort_workdir_images.sh $(date '+%Y-%m-%d %H:%M:%S %Z') $( [ $EXECUTE -eq 1 ] && echo EXECUTE || echo 'DRY RUN (nothing is moved; add --execute)')"
echo "work directory: $WORKDIR"
[ "$SUMMARY_DIR" = "$WORKDIR" ] || echo "summaries, results_* and vast_* also searched in: $SUMMARY_DIR"
echo "stage solved wcs_fd_ images -> $DEST_GOOD"
echo "no reference image  -> $DEST_NOREF"
echo "everything else     -> $DEST_OTHER"
echo "minimum age ${MIN_AGE_HOURS} h; keep catalogs with good images: $KEEP_CATALOGS; too-many-candidates rows as good: $TOO_MANY_AS_GOOD"

##### Summary index: results directory -> status, comment #####
# One summary row per line; the status cell (new markup <span class='status-ok'>,
# legacy <font color='green'>) is immediately followed by the log link cell
# naming the results directory; the last cell is the comment.
shopt -s nullglob
SUMMARY_FILES=( "$WORKDIR"/*_summary.html )
[ "$SUMMARY_DIR" = "$WORKDIR" ] || SUMMARY_FILES+=( "$SUMMARY_DIR"/*_summary.html )
shopt -u nullglob
[ ${#SUMMARY_FILES[@]} -gt 0 ] || die "no *_summary.html files in ${SEARCH_DIRS[*]} (pass --summary-dir)"
RUN_TMP=$(mktemp -d) || die "cannot create a temporary directory"
trap 'rm -rf -- "$RUN_TMP"' EXIT
INDEX="$RUN_TMP/index"
PLAN="$RUN_TMP/plan"
LIST_GOOD="$RUN_TMP/good"
LIST_OTHER="$RUN_TMP/other"
: > "$PLAN" || die "cannot create $PLAN"
awk '
/<tr>/ && /results_/ {
 line = $0
 if (match(line, /<td>(<span class=.status-[a-z]+.>|<font color=.[^>]+.>)[^<]*<\/(span|font)><\/td><td><a href=.\.\/results_[^\/]*\/. target=._blank.>log<\/a>/)) {
  cell = substr(line, RSTART, RLENGTH)
  st = cell; sub(/^<td>(<span class=.status-[a-z]+.>|<font color=.[^>]+.>)/, "", st); sub(/<\/(span|font)>.*/, "", st)
  r = cell; sub(/.*href=.\.\//, "", r); sub(/\/. target.*/, "", r)
  c = line; sub(/.*<td>/, "", c); sub(/<\/td><\/tr>.*/, "", c); gsub(/\t/, " ", c)
  print r "\t" st "\t" c
 }
}' "${SUMMARY_FILES[@]}" > "$INDEX" || die "cannot build $INDEX"
declare -A ROW_STATUS ROW_COMMENT
while IFS=$'\t' read -r r st cm; do
 ROW_STATUS["$r"]="$st"
 ROW_COMMENT["$r"]="$cm"
done < "$INDEX"
echo "summary rows indexed: ${#ROW_STATUS[@]} from ${#SUMMARY_FILES[@]} summary files"

##### Classification #####
is_good_file() {
 case "$1" in
  wcs_fd_*.fits|wcs_fd_*.fit|wcs_fd_*.fts|wcs_fd_*.fits.fz|wcs_fd_*.fit.fz|wcs_fd_*.fts.fz) return 0 ;;
 esac
 if [ $KEEP_CATALOGS -eq 1 ]; then
  case "$1" in
   fd_*.cat|fd_*.cat.aperture|wcs_fd_*.cat|wcs_fd_*.cat.aperture) return 0 ;;
  esac
 fi
 return 1
}

# classify <img dir>: sets CAT (GOOD, NOREF, OTHER or SKIP), REASON, N_GOOD,
# N_OTHER, B_GOOD, B_OTHER and fills LIST_GOOD / LIST_OTHER with the
# NUL-separated file names to move to <good> and to the other destination.
classify() {
 local d="$1" name S newest bad_entry results st cm any_ok=0 any_noref=0 all_toomany=1 n_results=0 f size
 CAT=SKIP; REASON=""; N_GOOD=0; N_OTHER=0; B_GOOD=0; B_OTHER=0
 : > "$LIST_GOOD" && : > "$LIST_OTHER" || die "cannot create the file lists in $RUN_TMP"
 name=$(basename "$d")
 S="${name#img_}"
 if [ "$TTU_CLEANUP" -eq 1 ] && [[ "$S" != *_TTUQ[12]b1x1_* ]]; then
  REASON="outside TTU cleanup policy"; return
 fi
 if [ -z "$S" ] || [ "$S" = "$name" ]; then REASON="unexpected name"; return; fi
 case "$S" in *[[:space:]]*|*/*) REASON="unexpected characters in the name"; return ;; esac
 # a working copy of a run on this directory: vast_<S> or vast_reprocess_img_<S>_<key>
 local sd
 for sd in "${SEARCH_DIRS[@]}"; do
  if compgen -G "$sd/vast_*${S}*" >/dev/null; then REASON="vast_ working directory present (run in progress or crashed)"; return; fi
 done
 bad_entry=$(find "$d" -mindepth 1 ! -type f -print -quit) || die "cannot inspect $d"
 if [ -n "$bad_entry" ]; then REASON="contains a subdirectory or a symlink ($(basename "$bad_entry"))"; return; fi
 # no file may be younger than the minimum age (the plate-solved files appear
 # while the run is still going)
 newest=$(find "$d" -mindepth 1 -type f -printf '%T@\n' | sort -n | tail -n1) || die "cannot determine the age of $d"
 newest="${newest%.*}"
 if [ -z "$newest" ]; then REASON="empty directory"; return; fi
 if [ $((NOW - newest)) -lt $MIN_AGE_SEC ]; then REASON="modified less than $MIN_AGE_HOURS h ago"; return; fi
 # the summary rows of every run on this directory
 for results in $(for sd in "${SEARCH_DIRS[@]}"; do printf '%s\n' "$sd"/results_[0-9]*_"$S" "$sd"/results_[0-9]*_reprocess_img_"$S"_*; done); do
  [ -d "$results" ] || continue
  n_results=$((n_results + 1))
  st="${ROW_STATUS[$(basename "$results")]:-}"
  if [ -z "$st" ]; then REASON="results directory $(basename "$results") has no summary row (run not completed)"; return; fi
  if [ "$TTU_CLEANUP" -eq 1 ]; then
   case "$st" in OK|ERROR|"CAMERA STUCK"|"ROOF CLOSED") ;; *) REASON="unrecognized status $st"; return ;; esac
  fi
  cm="${ROW_COMMENT[$(basename "$results")]:-}"
  if [ "$st" = "OK" ]; then
   any_ok=1
  else
   if [[ "$cm" =~ $NOREF_REGEX ]]; then any_noref=1; fi
   if ! [[ "$cm" =~ $TOO_MANY_REGEX ]]; then all_toomany=0; fi
  fi
  if [ -z "$REASON" ]; then REASON="${cm:-$st}"; REASON="${REASON:0:120}"; fi
 done
 if [ $n_results -eq 0 ]; then REASON="no results directory"; return; fi
 if [ $any_ok -eq 1 ]; then
  CAT=GOOD
 elif [ $any_noref -eq 1 ]; then
  CAT=NOREF
 elif [ $TOO_MANY_AS_GOOD -eq 1 ] && [ $all_toomany -eq 1 ]; then
  CAT=GOOD; REASON="too many candidates (treated as good): $REASON"
 else
  CAT=OTHER
 fi
 # file routing
 (cd "$d" && find . -mindepth 1 -maxdepth 1 -type f -print0 | sort -z) > "$RUN_TMP/files" || die "cannot list files in $d"
 while IFS= read -r -d '' f; do
  f="${f#./}"
  size=$(stat -c %s -- "$d/$f") || { CAT=SKIP; REASON="cannot stat $f"; return; }
  if [ "$CAT" = GOOD ] && is_good_file "$f"; then
   printf '%s\0' "$f" >> "$LIST_GOOD" || die "cannot write $LIST_GOOD"
   N_GOOD=$((N_GOOD + 1)); B_GOOD=$((B_GOOD + size))
  else
   printf '%s\0' "$f" >> "$LIST_OTHER" || die "cannot write $LIST_OTHER"
   N_OTHER=$((N_OTHER + 1)); B_OTHER=$((B_OTHER + size))
  fi
 done < "$RUN_TMP/files"
 if [ "$TTU_CLEANUP" -eq 1 ] && [ "$CAT" = GOOD ]; then
  if [ -L "$DEST_GOOD/$name" ]; then CAT=SKIP; REASON="linked TTU staging directory"; return; fi
  local staged=0
  for f in "$DEST_GOOD/$name"/wcs_fd_*; do
   if [ -f "$f" ] && [ ! -L "$f" ] && is_good_file "${f##*/}"; then staged=$((staged+1)); fi
  done
  if [ $((N_GOOD + staged)) -ne 2 ]; then
   CAT=SKIP; REASON="expected two solved TTU exposures, found $N_GOOD here and $staged staged"; return
  fi
 fi
 # An interrupted GOOD upload can have only raw files left after staging.
 if [ "$CAT" = GOOD ] && [ $N_GOOD -eq 0 ] && [ ! -d "$DEST_GOOD/$name" ]; then
  CAT=OTHER; REASON="status OK but no wcs_fd_ images in the directory! $REASON"
 fi
}

##### Plan #####
# plan rows: name \t CAT \t N_GOOD \t B_GOOD \t N_OTHER \t B_OTHER \t REASON
declare -A CNT BYTES SKIP_REASONS
for k in GOOD NOREF OTHER SKIP; do CNT[$k]=0; done
BYTES[GOOD_good]=0; BYTES[GOOD_other]=0; BYTES[NOREF]=0; BYTES[OTHER]=0
# Files and bytes per destination directory, for the list that ends the run:
# what --execute placed there, or - in a dry run - what the directories the
# move loop would take (same --only and --limit selection) would place there.
declare -A PLACED_FILES PLACED_BYTES
# count_placed <dest root> <files> <bytes>
count_placed() {
 PLACED_FILES[$1]=$(( ${PLACED_FILES[$1]:-0} + $2 ))
 PLACED_BYTES[$1]=$(( ${PLACED_BYTES[$1]:-0} + $3 ))
}
N_IMG=0
N_SEL=0
find "$WORKDIR" -mindepth 1 -maxdepth 1 -type d -name 'img_*' -print0 | sort -z > "$RUN_TMP/uploads" || die "cannot list uploads in $WORKDIR"
while IFS= read -r -d '' d; do
 N_IMG=$((N_IMG + 1))
 classify "$d"
 printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(basename "$d")" "$CAT" "$N_GOOD" "$B_GOOD" "$N_OTHER" "$B_OTHER" "$REASON" >> "$PLAN" || die "cannot write $PLAN"
 CNT[$CAT]=$(( ${CNT[$CAT]} + 1 ))
 case "$CAT" in
  GOOD) BYTES[GOOD_good]=$(( ${BYTES[GOOD_good]} + B_GOOD )); BYTES[GOOD_other]=$(( ${BYTES[GOOD_other]} + B_OTHER )) ;;
  NOREF) BYTES[NOREF]=$(( ${BYTES[NOREF]} + B_OTHER )) ;;
  OTHER) BYTES[OTHER]=$(( ${BYTES[OTHER]} + B_OTHER )) ;;
  SKIP) key="${REASON%%:*}"; key="${key%% (*}"; SKIP_REASONS["$key"]=$(( ${SKIP_REASONS["$key"]:-0} + 1 )) ;;
 esac
 # dry run: count the files toward their destinations if the move loop would
 # take this directory
 if [ $EXECUTE -eq 0 ] && [ "$CAT" != SKIP ] && [ "${ONLY:-$CAT}" = "$CAT" ] && { [ "$LIMIT" -eq 0 ] || [ $N_SEL -lt "$LIMIT" ]; }; then
  N_SEL=$((N_SEL + 1))
  case "$CAT" in
   GOOD) count_placed "$DEST_GOOD" "$N_GOOD" "$B_GOOD"; count_placed "$DEST_OTHER" "$N_OTHER" "$B_OTHER" ;;
   NOREF) count_placed "$DEST_NOREF" "$N_OTHER" "$B_OTHER" ;;
   OTHER) count_placed "$DEST_OTHER" "$N_OTHER" "$B_OTHER" ;;
  esac
 fi
done < "$RUN_TMP/uploads"

gib() { awk -v b="$1" 'BEGIN { printf "%.1f GiB", b / 1073741824 }'; }

# list_destinations: the end of the run - the destination directories that
# received files (a dry run: would receive them), one per line; a relative
# destination is shown with the directory it is relative to
list_destinations() {
 local say=echo heading="DRY RUN - nothing was moved. With --execute the sorted images would be placed in:" dest shown n=0
 local none="DRY RUN - nothing was moved, and --execute with these options would move nothing."
 if [ $EXECUTE -eq 1 ]; then say=log; heading="sorted images placed in:"; none="no files were moved"; fi
 for dest in "$DEST_GOOD" "$DEST_NOREF" "$DEST_OTHER"; do
  [ "${PLACED_FILES[$dest]:-0}" -gt 0 ] || continue
  [ $n -gt 0 ] || "$say" "$heading"
  n=$((n + 1))
  case "$dest" in /*|"PERMANENT DELETION") shown="$dest" ;; *) shown="${PWD:-.}/$dest" ;; esac
  "$say" "   $shown (${PLACED_FILES[$dest]} files, $(gib "${PLACED_BYTES[$dest]}"))"
 done
 [ $n -gt 0 ] || "$say" "$none"
}

echo
echo "img_* directories: $N_IMG"
echo "GOOD  ${CNT[GOOD]} dirs: $(gib ${BYTES[GOOD_good]}) of solved files -> staging; $(gib ${BYTES[GOOD_other]}) of other files -> other"
echo "NOREF ${CNT[NOREF]} dirs: $(gib ${BYTES[NOREF]}) -> no reference image"
echo "OTHER ${CNT[OTHER]} dirs: $(gib ${BYTES[OTHER]}) -> other"
echo "left in place: ${CNT[SKIP]} dirs"
for key in "${!SKIP_REASONS[@]}"; do
 printf '   %6d  %s\n' "${SKIP_REASONS[$key]}" "$key"
done | sort -rn
N_ODD=$(awk -F'\t' '$2=="SKIP" && $7 !~ /^modified less than/' "$PLAN" | wc -l)
if [ "$N_ODD" -gt 0 ]; then
 echo "left in place for a reason other than age:"
 awk -F'\t' '$2=="SKIP" && $7 !~ /^modified less than/ {printf "   %s  %s\n", $1, $7}' "$PLAN" | head -n 40
 [ "$N_ODD" -gt 40 ] && echo "   ... ($N_ODD in total, see the plan file)"
fi
if [ $(( ${CNT[NOREF]} + ${CNT[OTHER]} )) -gt 0 ]; then
 echo "error messages of the NOREF and OTHER directories:"
 awk -F'\t' '$2=="NOREF" || $2=="OTHER" {c=$7; sub(/ \(SD ratio=.*/, "", c); sub(/The distance between.*/, "", c); printf "%s\t%s\n", $2, substr(c, 1, 100)}' "$PLAN" | sort | uniq -c | sort -rn | head -n 25 | sed 's/^/   /'
fi

if [ $EXECUTE -eq 0 ]; then
 if [ -d "$LOG_DIR" ] && [ -w "$LOG_DIR" ]; then
  PLAN_COPY="$LOG_DIR/plan_${RUN_STAMP}_dryrun.tsv"
 else
  PLAN_COPY="${TMPDIR:-/tmp}/sort_workdir_images_plan_${RUN_STAMP}.tsv"
 fi
 cp "$PLAN" "$PLAN_COPY" || die "cannot save the plan to $PLAN_COPY"
 echo "plan written to $PLAN_COPY (name, category, n_good, bytes_good, n_other, bytes_other, reason)"
 list_destinations
 exit 0
fi

##### Execute #####
[ -w "$WORKDIR" ] || die "the work directory is not writable by $(id -un) - run as its owner (sudo -u apache) or as root"
exec 9>"$WORKDIR/.sort_workdir_images.lock" || die "cannot create the lock file"
flock -n 9 || die "another sort_workdir_images.sh is running"
mkdir -p "$QUALITY_DIR" || die "cannot create $QUALITY_DIR"
exec 8>>"$QUALITY_DIR/.archive_frame_quality.lock" || die "cannot open the archive quality lock file"
flock -n 8 || die "archive frame quality operation in progress"
for dir in "$DEST_GOOD" "$DEST_NOREF" "$DEST_OTHER" "$LOG_DIR"; do
 if [ "$TTU_CLEANUP" -eq 1 ] && [ "$dir" = "$DEST_OTHER" ]; then continue; fi
 if [ ! -d "$dir" ]; then
  mkdir -p "$dir" || die "cannot create $dir"
  chown --reference="$WORKDIR" "$dir" 2>/dev/null || true
 fi
 [ -w "$dir" ] || die "$dir is not writable by $(id -un)"
done
LOG="$LOG_DIR/sort_workdir_images.log"
MANIFEST="$LOG_DIR/manifest_${RUN_STAMP}.tsv"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOG"; }
# stop <reason>: a move failed - end the run with exit code 2, listing where
# the files moved until then went
stop() { log "STOP: $*"; list_destinations; exit 2; }
printf 'time\tcategory\timg_dir\tfile\tbytes\tdestination\tsource\tstatus\n' > "$MANIFEST" || die "cannot create $MANIFEST"
cp "$PLAN" "$LOG_DIR/plan_${RUN_STAMP}.tsv" || stop "cannot save the plan in $LOG_DIR"
log "start: workdir=$WORKDIR good=$DEST_GOOD noref=$DEST_NOREF other=$DEST_OTHER min_age=${MIN_AGE_HOURS}h limit=$LIMIT only=${ONLY:-all} keep_catalogs=$KEEP_CATALOGS user=$(id -un)" || stop "cannot write $LOG"

# move_files <category> <img name> <src dir> <dest root> <NUL list of names>
# Moves the listed files of <src dir> into <dest root>/<img name>/, never
# overwriting an existing file; a name that already exists at the destination
# stays in place and stops the run.
move_files() {
 local cat="$1" name="$2" src="$3" list="$5" dest="$4/$2" f size status
 [ -s "$list" ] || return 0
 if [ "$TTU_CLEANUP" -eq 1 ] && [ "$4" = "$DEST_OTHER" ]; then
  dest="PERMANENT DELETION"
 elif [ ! -d "$dest" ]; then
  mkdir -p "$dest" || stop "cannot create $dest"
  if [ "$TTU_CLEANUP" -eq 0 ]; then chown --reference="$src" "$dest" 2>/dev/null || true; fi
  # Keep frame_quality's inherited ACL on staged uploads.
  if [ "$4" != "$QUALITY_DIR/review" ]; then
   chmod --reference="$src" "$dest" 2>/dev/null || true
  fi
 fi
 while IFS= read -r -d '' f; do
  size=$(stat -c %s -- "$src/$f" 2>/dev/null) || size='?'
  status=moved
  if [ ! -f "$src/$f" ] || [ -L "$src/$f" ]; then
   status=error
  elif [ "$TTU_CLEANUP" -eq 1 ] && [ "$4" = "$DEST_OTHER" ]; then
   if rm -- "$src/$f"; then status=deleted; else status=error; fi
  elif [ -e "$dest/$f" ] || [ -L "$dest/$f" ]; then
   status=conflict
  elif ! python3 "$SCRIPTDIR/archive_move_file.py" "$src/$f" "$dest/$f"; then
   status=error
  fi
  if [ "$status" = moved ] || [ "$status" = deleted ]; then
   case "$size" in ''|*[!0-9]*) size=0 ;; esac
   count_placed "$4" 1 "$size"
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$cat" "$name" "$f" "$size" "$dest" "$src" "$status" >> "$MANIFEST" || stop "cannot update $MANIFEST"
  [ "$status" = moved ] || [ "$status" = deleted ] || stop "$status: $src/$f -> $dest/$f - inspect and rerun"
 done < "$list"
}

N_DONE=0
while IFS=$'\t' read -r name cat _rest; do
 case "$cat" in GOOD|NOREF|OTHER) ;; *) continue ;; esac
 [ -n "$ONLY" ] && [ "$ONLY" != "$cat" ] && continue
 if [ $LIMIT -gt 0 ] && [ $N_DONE -ge $LIMIT ]; then break; fi
 d="$WORKDIR/$name"
 [ -d "$d" ] || continue
 # judge the directory again right before touching it
 classify "$d"
 if [ "$CAT" != "$cat" ]; then
  log "skip $name: changed since the plan was made ($cat -> $CAT: $REASON)" || stop "cannot write $LOG"
  continue
 fi
 log "$CAT $name: $N_GOOD good file(s) $(gib $B_GOOD), $N_OTHER other file(s) $(gib $B_OTHER) - $REASON" || stop "cannot write $LOG"
 case "$CAT" in
  GOOD)
   move_files GOOD "$name" "$d" "$DEST_GOOD" "$LIST_GOOD"
   if [ "$TTU_CLEANUP" -eq 1 ]; then
    # Renames and cp --preserve can bypass the directory's default ACL.
    for solved in "$DEST_GOOD/$name"/wcs_fd_*; do
     if [ -f "$solved" ] && [ ! -L "$solved" ] && is_good_file "${solved##*/}"; then
      chgrp --reference="$DEST_GOOD" -- "$solved" || stop "cannot set reviewer group for $solved"
      chmod g+r -- "$solved" || stop "cannot share $solved with reviewers"
     fi
    done
   fi
   move_files GOOD "$name" "$d" "$DEST_OTHER" "$LIST_OTHER"
   ;;
  NOREF) move_files NOREF "$name" "$d" "$DEST_NOREF" "$LIST_OTHER" ;;
  OTHER) move_files OTHER "$name" "$d" "$DEST_OTHER" "$LIST_OTHER" ;;
 esac
 if [ -n "$(find "$d" -mindepth 1 -print -quit 2>/dev/null)" ]; then
  stop "$d is not empty after the move - please inspect"
 fi
 rmdir "$d" || stop "cannot remove the emptied directory $d"
 N_DONE=$((N_DONE + 1))
done < "$PLAN"
log "done: $N_DONE directories moved; manifest $MANIFEST" || stop "cannot write $LOG"
list_destinations
exit 0
