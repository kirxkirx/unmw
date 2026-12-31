#!/usr/bin/env bash
# Offline spacecraft administration. Always use this checkout's settings.
if [[ -v GATEWAY_INTERFACE || -v REQUEST_METHOD ]]; then
 echo "This command must run from a shell." >&2
 exit 1
fi

case "$1" in
 ""|-h|--help|help)
  cat <<'HELP'
Run from the UNMW checkout or use the full path to this script.
  ./spacecraft_admin.sh status       Show the active release and pending changes
  ./spacecraft_admin.sh fit          Fit current observations and show the results
  ./spacecraft_admin.sh review ID    Print the full diagnostics for one release
  ./spacecraft_admin.sh promote ID   Activate the reviewed fit and refresh recovery
  ./spacecraft_admin.sh rollback ID  Restore a previous release and refresh recovery
  ./spacecraft_admin.sh recover      Refresh only the private search table
For external observations and policy changes see spacecraft_service/OPERATIONS.md.
HELP
  exit 0 ;;
esac

cd "$(dirname "$0")" || exit 1
# shellcheck source=/dev/null
source ./local_config.sh || exit 1
base=${UNMW_SPACECRAFT_STATE:?Set UNMW_SPACECRAFT_STATE in local_config.sh}
py=${UNMW_SPACECRAFT_PYTHON:?Set UNMW_SPACECRAFT_PYTHON in local_config.sh}
export OPENBLAS_NUM_THREADS=1
umask 077
case "$1" in
 fit)
  if [[ $UNMW_SPACECRAFT_WEB == yes ]]; then set -- "$@" --web; fi ;;
 promote|rollback)
  set -- "$@" --recover ;;
esac
exec "$py" -m spacecraft_service.manage --state "$base" "$@"
