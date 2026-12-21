#!/usr/bin/env bash
# Daily TTU cron entry. Running without arguments permanently deletes rejects.
set -euo pipefail
umask 0002
die() { echo "ERROR: $*" >&2; exit 1; }
[[ -z ${GATEWAY_INTERFACE:-}${REQUEST_METHOD:-} ]] || die "Cannot run as CGI"
[[ $# -le 1 ]] || die "Usage: archive_images.sh [--check]"
here=$(dirname "$(readlink -f "$0")")
config=${UNMW_ARCHIVE_CONFIG:-/etc/unmw-archive.conf}
[[ -r $config ]] || die "Install archive_images.conf.example as $config first"
# shellcheck disable=SC1090
source "$config"
[[ ${#MOUNTS[@]} -gt 0 ]] || die "No required mounts listed in $config"
for disk in "${MOUNTS[@]}"; do
 mountpoint -q -- "$disk" || die "$disk is not mounted"
done
for dir in "$WORKDIR" "$WORKDIR/frame_quality" "$ARCHIVE"; do
 [[ $dir = /* && -d $dir && -x $dir ]] || die "Directory unavailable: $dir"
done
[[ -w $ARCHIVE && -w $WORKDIR/frame_quality ]] || die "Cannot write to archive or frame_quality"
[[ $(readlink -f "$ARCHIVE") != / && $(readlink -f "$ARCHIVE") != "$(readlink -f "$WORKDIR")" ]] || die "Invalid archive path"
case "${1:-}" in
 review)
  [[ -x $VAST_DIR/pgfv ]] || die "Cannot execute $VAST_DIR/pgfv"
  exec python3 "$here/review_archive_frames.py" --workdir "$WORKDIR" session --archive "$ARCHIVE" --viewer "$VAST_DIR/pgfv"
  ;;
 --check|'') ;;
 *) die "Usage: archive_images.sh [--check]" ;;
esac
[[ -x $VAST_DIR/util/archive_frame_quality ]] || die "Missing VaST quality tool"
[[ -w $WORKDIR ]] || die "Run the daily job as the work directory owner"
sort_args=(--workdir "$WORKDIR" --ttu-cleanup)
if [[ -n ${SUMMARY_DIR:-} ]]; then sort_args+=(--summary-dir "$SUMMARY_DIR"); fi
if [[ ${1:-} = --check ]]; then
 echo "Checking storage and previewing TTU sorting. No files will be moved or deleted."
 exec bash "$here/sort_workdir_images.sh" "${sort_args[@]}"
fi
exec 7>>"$WORKDIR/.archive_images.lock"
flock -n 7 || die "Another daily archive job is running"
bash "$here/sort_workdir_images.sh" "${sort_args[@]}" --execute
exec bash "$here/archive_frame_quality.sh" --workdir "$WORKDIR" --vast "$VAST_DIR" --execute --finalize-ttu "$ARCHIVE"
