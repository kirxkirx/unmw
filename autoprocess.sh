#!/usr/bin/env bash

# Uploads enter through upload.py -> wrapper.sh, which already strips the
# CGI markers. Direct CGI execution must never source deployment settings
# or process a request-supplied filesystem path.
if [ -n "${GATEWAY_INTERFACE:-}" ] || [ -n "${REQUEST_METHOD:-}" ]; then
    printf 'Content-Type: text/plain\n\nERROR: this script must not be run as CGI\n'
    exit 1
fi

# shellcheck disable=SC2086,SC2181,SC2002,SC2162,SC2012,SC2009,SC2126,SC1091

#################################
# Set the safe locale that should be available on any POSIX system
LC_ALL=C
LANGUAGE=C
export LANGUAGE LC_ALL
#################################

# Check the flag that local_config.sh was already sourced
if [ -z "$UNMW_LOCAL_CONFIG_SOURCED" ];then
 # if not - source it
 LOCAL_CONFIG_FILE="$(dirname $(readlink -f "$0"))/local_config.sh"
 if [ -f "$LOCAL_CONFIG_FILE" ];then
  echo source "$LOCAL_CONFIG_FILE"
  source "$LOCAL_CONFIG_FILE"
 fi
fi

# Absolute directory holding this script and its companion tools
# (monitoring_update.py and friends). This must be resolved BEFORE any 'cd'
# below: wrapper.sh invokes this script as './autoprocess.sh', and such a
# relative $0 can only be resolved against the initial working directory.
# Resolving it later (after cd to the image directory) silently pointed
# UNMW_SCRIPT_DIR_FOR_MONITORING at the image directory, so the source
# monitoring pre-factory prep hook never ran on production.
UNMW_SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"

# Clear any remaining request metadata before launching batch helpers.
unset GATEWAY_INTERFACE REQUEST_METHOD QUERY_STRING CONTENT_LENGTH CONTENT_TYPE

# The closed observatory roof Slack alert: roof_closed_alert and
# roof_closed_alert_rearm, called after the transient search below
if [ -f "$UNMW_SCRIPT_DIR/roof_closed_alert.sh" ];then
 # shellcheck source=roof_closed_alert.sh disable=SC1091
 source "$UNMW_SCRIPT_DIR/roof_closed_alert.sh"
fi


# Normally $IMAGE_DATA_ROOT $DATA_PROCESSING_ROOT $URL_OF_DATA_PROCESSING_ROOT are
# exported in local_config.sh that is sourced by wrapper.sh
if [ -z "$IMAGE_DATA_ROOT" ] || [ -z "$DATA_PROCESSING_ROOT" ] || [ -z "$URL_OF_DATA_PROCESSING_ROOT" ];then
 # Manual setup at vast.sai.msu.ru: 
 # mount --bind /dataX/kirx/NMW_NG_rt3_autumn2019/web_upload /usr/lib/cgi-bin/unmw/uploads
 # mount --bind /dataX/kirx/NMW_NG_rt3_autumn2019/web_upload /var/www/unmw/uploads
 IMAGE_DATA_ROOT="/dataX/kirx/NMW_NG_rt3_autumn2019/web_upload"
 DATA_PROCESSING_ROOT="$IMAGE_DATA_ROOT"
 URL_OF_DATA_PROCESSING_ROOT="http://vast.sai.msu.ru/unmw/uploads"

 # Normally, all this should be sourced from local_config.sh
 if [ "$(hostname)" = "scan" ];then
  IMAGE_DATA_ROOT="/home/NMW_web_upload"
  DATA_PROCESSING_ROOT="/home/NMW_web_upload"
  URL_OF_DATA_PROCESSING_ROOT="http://scan.sai.msu.ru/unmw/uploads"
  # rar is in /opt/bin/
  PATH=$PATH:/opt/bin/
 fi
fi

if [ -z "$VAST_REFERENCE_COPY" ];then
 VAST_REFERENCE_COPY="$DATA_PROCESSING_ROOT"/vast
fi

if [ -z "$1" ];then
 echo "
Usage: 
 $0 path_to_archive_or_directory_containing_new_images

Examples:
 $0 /path/to/images.zip
or
 $0 /path/to/images.rar
or
 $0 /path/to/images/

Input-data deletion:
 When invoked by the web pipeline the input lives in a disposable
 web_upload_* directory, which this script removes when done. On a MANUAL
 run (a directory whose name does not start with web_upload_) the input data
 is NEVER deleted - the directory and the archive are left untouched.
 A DO_NOT_DELETE_THIS_DIR file inside the directory also suppresses deletion."
 exit 1
fi

INPUT_ZIP_ARCHIVE="$1"

if [ -z "$AUTOPROCESS_LOG" ];then
 AUTOPROCESS_LOG="/dev/null"
 if [ -f "$(dirname $INPUT_ZIP_ARCHIVE)/upload.log" ];then
  AUTOPROCESS_LOG="$(dirname $INPUT_ZIP_ARCHIVE)/upload.log"
 elif [ -f "$INPUT_ZIP_ARCHIVE/upload.log" ];then
  AUTOPROCESS_LOG="$INPUT_ZIP_ARCHIVE/upload.log"
 fi
fi
echo "=== $0 ===" >> "$AUTOPROCESS_LOG"

UNIXSEC_START_TOTAL=$(date +%s)

## This function will set the random session key in attempt to avoid 
## file collisions if other instances of the script are running at the same time.
function set_session_key {
 local RANDOMFILE
 if [ -r /dev/urandom ];then
  RANDOMFILE=/dev/urandom
 elif [ -r /dev/random ];then
  RANDOMFILE=/dev/random
 else
  echo "ERROR: cannot find /dev/random" 
  RANDOMFILE=""
 fi
 local SESSION_KEY
 if [ "$RANDOMFILE" != "" ];then
  SESSION_KEY="$$"_$(tr -cd a-zA-Z0-9 < $RANDOMFILE | head -c 8)
 else
  SESSION_KEY="$$"
 fi
 echo "$SESSION_KEY"
}

function is_system_load_low {
 if [ ! -f /proc/loadavg ];then
  # test failed - assume things are fine
  return 0
 fi
 awk -v target=$MAX_SYSTEM_LOAD '{
         if ($1 < target) {
          exit 0
         } else {
          exit 1
         }
        }' /proc/loadavg
 return $?
}

# Return one integer: best-guess CPU temp in degrees C.
# Prints nothing and returns non-zero if it cannot determine.
get_cpu_temp_c() {
  local t="" best="" best_prio=999999
  local hwmon name dir f label input prio

  # 1) sysfs: /sys/class/hwmon (preferred)
  for dir in /sys/class/hwmon/hwmon*; do
    [ -d "$dir" ] || continue

    name=""
    [ -r "$dir/name" ] && name=$(cat "$dir/name" 2>/dev/null)

    # Prioritize likely CPU-related hwmon drivers
    # coretemp (Intel), k10temp (AMD), zenpower (AMD), acpitz (ACPI zones)
    case "$name" in
      coretemp) prio_base=10 ;;
      k10temp|zenpower|zenpower3) prio_base=20 ;;
      acpitz) prio_base=80 ;;
      *) prio_base=200 ;;
    esac

    for input in "$dir"/temp*_input; do
      [ -r "$input" ] || continue
      f="${input%_input}"
      label=""
      [ -r "${f}_label" ] && label=$(cat "${f}_label" 2>/dev/null)

      # Choose the most CPU-ish label when available
      # Package id / Tctl / Tdie are common CPU package controls
      case "$label" in
        *"Package id"*|*"Tctl"*|*"Tdie"*|*"CPU"*|*"Core 0"*) prio=0 ;;
        *"Core "*|*"CCD"*|*"CCX"*) prio=5 ;;
        *"temp1"*) prio=30 ;;
        *) prio=50 ;;
      esac

      # Combine driver-based and label-based priority
      prio=$((prio + prio_base))

      t=$(cat "$input" 2>/dev/null)
      # Expect millidegrees
      case "$t" in
        ''|*[!0-9]*)
          continue
          ;;
      esac
      t=$((t / 1000))

      # Sanity range (ignore bogus 0, or absurd values)
      [ "$t" -ge 5 ] && [ "$t" -le 120 ] || continue

      if [ -z "$best" ] || [ "$prio" -lt "$best_prio" ]; then
        best="$t"
        best_prio="$prio"
      fi
    done
  done

  if [ -n "$best" ]; then
    printf '%s\n' "$best"
    return 0
  fi

  # 2) fallback: sensors -u (less pretty than default output, less fragile)
  if command -v sensors >/dev/null 2>&1; then
    # Try common CPU fields: Package id 0, Tctl, Tdie.
    # sensors -u prints temp*_input: 30.000
    t=$(
      sensors -u 2>/dev/null |
        awk '
          BEGIN { best=""; }
          /^[^[:space:]]/ { chip=$0 }
          /^[[:space:]]+temp[0-9]+_input:/ {
            v=$2+0
            # Heuristic: prefer chips that look CPU-ish
            prio=1000
            if (chip ~ /^coretemp/) prio=10
            if (chip ~ /^k10temp|^zenpower/) prio=20
            if (chip ~ /acpitz/) prio=80
            # Keep the first best-priority value we see
            key=prio ":" v
            if (best=="" || key < best) best=key
          }
          END {
            if (best!="") {
              split(best,a,":")
              printf("%.0f\n", a[2])
            }
          }'
    )
    if [ -n "$t" ] && printf '%s' "$t" | grep -Eq '^[0-9]+$'; then
      [ "$t" -ge 5 ] && [ "$t" -le 120 ] || return 1
      printf '%s\n' "$t"
      return 0
    fi
  fi

  return 1
}

# Your policy wrapper: return 0 if temperature < MAX_CPU_TEMP_C, else 1.
# If temp is unavailable, currently you "fail open" (return 0). Keep that behavior.
is_temperature_low() {
  local t
  t=$(get_cpu_temp_c) || t=""

  if [ -z "$t" ]; then
    # no data: assume OK (fail open)
    return 0
  fi
  
  if ! [[ $t =~ ^[0-9]+$ ]]; then
   echo "WARNING: cannot parse CPU temperature information ($t)"
   return 0
  fi
  
  MAX_CPU_TEMP_C=$(echo "$MAX_CPU_TEMP_C" | awk '{printf "%.0f", $1}')

  if [ "$1" = "log" ]; then
    if [ "$t" -lt "$MAX_CPU_TEMP_C" ]; then
      printf "CPU temperature: %s C\n" "$t"
    else
      printf "CPU temperature: %s C - WARNING\n" "$t"
    fi
  fi

  if [ "$t" -lt "$MAX_CPU_TEMP_C" ]; then
   return 0
  else
   return 1
  fi
  
  # get here if something is wrong with the above if
  return 0
}

function is_cpu_io_wait_low {
 # check if iostat is available
 command -v iostat &> /dev/null 
 if [ $? -ne 0 ];then
  return 0
 fi
 # check that the output format looks like what we expect
 iostat -c | grep 'avg-cpu' | awk '{print $5}' | grep --quiet 'iowait'
 if [ $? -ne 0 ];then
  return 0
 fi
 CPU_IOWAIT_PERCENT=$(iostat -c | grep -A1 'avg-cpu' | grep -v 'avg-cpu' | awk '{print $4}')
 if [ -z "$CPU_IOWAIT_PERCENT" ];then
  return 0
 fi
 if [[ $CPU_IOWAIT_PERCENT =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  # The string is a floating point number 
  echo "$CPU_IOWAIT_PERCENT" |  awk -v max_iowait=$MAX_IOWAIT_PERCENT '{
         if ($1 < max_iowait) {
          exit 0
         } else {
          exit 1
         }
        }'
  return $?
 fi
 # The test didn't work after all - assume everything is fine
 return 0
}

function check_sysrem_processes_are_not_too_many {
 # Get a list of all processes, filter by "util/sysrem", then count the lines.
 # The "-a" option to ps lists all processes. 
 # The "-x" option includes those without a controlling terminal, which could be relevant for some system processes.
 # The grep command filters this list to only include lines that contain "util/sysrem".
 # The -v option to grep excludes lines that contain "grep" itself to prevent counting the grep command as a process.
 # The wc command counts the number of lines.
 #
 # one util/sysrem process my get suck in a wating state (not sure why) and stop the whole system
 # so let's allow more than one util/sysrem process
 num_processes=$(ps ax | grep "util/sysrem" | grep -v grep | wc -l)
 if [ -z "$num_processes" ];then
  return 0
 fi
 if [[ $num_processes =~ ^[0-9]+$ ]];then
  # The string is an integer number
  echo "$num_processes" |  awk -v target=2 '{
         if ($1 < target) {
          exit 0
         } else {
          exit 1
         }
        }'
  return $?
 fi
 # The test didn't work after all - assume everything is fine
 return 0
}

function check_unrar_processes_are_not_too_many {
 # A running unrar process indicates that another processing instance has just started.
 # In this case we proabably don't want to start yet another one
 #
 # Get a list of all processes, filter by "util/sysrem", then count the lines.
 # The "-a" option to ps lists all processes. 
 # The "-x" option includes those without a controlling terminal, which could be relevant for some system processes.
 # The grep command filters this list to only include lines that contain "util/sysrem".
 # The -v option to grep excludes lines that contain "grep" itself to prevent counting the grep command as a process.
 # The wc command counts the number of lines.
 num_processes=$(ps ax | grep -e " unrar " -e " rar " | grep -v grep | wc -l)
 if [ -z "$num_processes" ];then
  return 0
 fi
 if [[ $num_processes =~ ^[0-9]+$ ]];then
  # The string is an integer number
  echo "$num_processes" |  awk -v target=3 '{
         if ($1 < target) {
          exit 0
         } else {
          exit 1
         }
        }'
  return $?
 fi
 # The test didn't work after all - assume everything is fine
 return 0
}

function wait_for_our_turn_to_start_processing {
 if [ -n "$AUTOPROCESS_NO_WAIT" ] && [ "$AUTOPROCESS_NO_WAIT" = "yes" ];then
  return 0
 fi

 # Set base delay
 DELAY=1
 MAX_WAIT_ITERATIONS=30
 #MAX_WAIT_ITERATIONS=12
 # The original idea was that DELAY^MAX_WAIT_ITERATIONS will be approximatelky the duration of the imaging session,
 # so by that time the new images will surely stop coming.

 # exponential backoff
 for WAIT_ITERATION in $(seq 1 $MAX_WAIT_ITERATIONS) ; do
  is_system_load_low && is_temperature_low && check_sysrem_processes_are_not_too_many && check_unrar_processes_are_not_too_many && is_cpu_io_wait_low
  if [ $? -eq 0 ]; then
   return 0
  else
   # Calculate current delay
   # system load changes on 1min timescale, so don't re-check too often as it may take time for the load to rise
   DELAY=$((DELAY * 2))
   DELAY_PLUS_RANDOM=$((DELAY + (RANDOM % 120 + 1)))
   if [ $DELAY_PLUS_RANDOM -gt 2000 ];then
    DELAY=$((RANDOM % 100 + 1))
    DELAY_PLUS_RANDOM=$DELAY
   fi
   echo "Sleeping for $DELAY_PLUS_RANDOM seconds (WAIT_ITERATION=$WAIT_ITERATION)"
   sleep $DELAY_PLUS_RANDOM
  fi 
 done
 
 # if exponential backoff didn't work - wait impatiently
 # NOTE: the leading "1" is INTENTIONAL (not a typo): it prefixes the value,
 # so with MAX_WAIT_ITERATIONS=30 this loops "1" .. "130", i.e. ~10x longer
 # than the exponential-backoff loop above, to keep waiting on a busy server
 # before the final go-anyway fallback. Do NOT "fix" it to $MAX_WAIT_ITERATIONS.
 for WAIT_ITERATION in $(seq 1 1$MAX_WAIT_ITERATIONS) ; do
  is_system_load_low && is_temperature_low && check_sysrem_processes_are_not_too_many && check_unrar_processes_are_not_too_many && is_cpu_io_wait_low
  if [ $? -eq 0 ]; then
   return 0
  else
   # system load changes on 1min timescale, so don't re-check too often as it may take time for the load to rise
   DELAY=$(( RANDOM % 300 + 1 ))
   echo "Sleeping for $DELAY seconds (impatiently)"
   sleep $DELAY
  fi 
 done

 # If we are still here - wait for a random number of seconds then go
 RANDOM_NUMBER_OF_SECONDS=$(( RANDOM % 3600 + 1 ))
 echo "Sleeping for $RANDOM_NUMBER_OF_SECONDS seconds then going no matter what"
 sleep $RANDOM_NUMBER_OF_SECONDS

 return 0
}

# btrfs can refuse writes (ENOSPC) while df still reports hundreds of GB free:
# once the whole device is handed out to block groups and the metadata block
# groups are nearly full, nothing can be created or renamed. The kernel
# publishes the real figures under /sys/fs/btrfs (world-readable, so this
# works as the web server user without root and without the btrfs command).
# Prints a WARNING/ERROR line in the check_free_space() style and returns
# 0 = OK, 1 = WARNING, 2 = ERROR. Anything that is not btrfs, or that cannot
# be read (non-Linux, old kernel), passes silently - the classic df check
# still applies. Same thresholds and messages as nmw_fs_check.py (used by
# upload.py3); UNMW_BTRFS_SYSFS_ROOT overrides the sysfs root for tests.
function check_btrfs_metadata_space() {
    local dir_to_check="$1"
    local sysfs_root="${UNMW_BTRFS_SYSFS_ROOT:-/sys/fs/btrfs}"
    local fstype source devname fs_dir uuid_dir dev_dir kind n mountpoint
    local device_bytes=0 allocated=0 meta_total meta_used global_rsv
    local unallocated headroom unallocated_gb headroom_gb
    # a DUP metadata block group needs up to 2 x 1 GiB of unallocated space
    local min_unallocated=$((2 * 1024 * 1024 * 1024))
    # below this much reservable metadata space the next busy night fails
    local min_headroom=$((1024 * 1024 * 1024))

    if [ ! -d "$sysfs_root" ];then
     return 0
    fi
    fstype=$(stat -f -c %T "$dir_to_check" 2>/dev/null) || return 0
    if [ "$fstype" != "btrfs" ];then
     return 0
    fi
    source=$(df -P "$dir_to_check" 2>/dev/null | awk 'NR==2 {print $1}')
    mountpoint=$(df -P "$dir_to_check" 2>/dev/null | awk 'NR==2 {print $6}')
    if [ -z "$source" ];then
     return 0
    fi
    devname=$(basename "$(readlink -f "$source" 2>/dev/null || echo "$source")")
    fs_dir=""
    for uuid_dir in "$sysfs_root"/*/ ;do
     if [ -d "$uuid_dir/devices/$devname" ];then
      fs_dir="${uuid_dir%/}"
      break
     fi
    done
    if [ -z "$fs_dir" ];then
     return 0
    fi
    # unallocated = size of all member devices - everything handed out to
    # data, metadata and system block groups (DUP already counted twice)
    for dev_dir in "$fs_dir"/devices/*/ ;do
     n=$(cat "$dev_dir/size" 2>/dev/null) || return 0
     case "$n" in ''|*[!0-9]*) return 0 ;; esac
     device_bytes=$((device_bytes + n * 512))
    done
    for kind in data metadata system ;do
     n=$(cat "$fs_dir/allocation/$kind/disk_total" 2>/dev/null) || return 0
     case "$n" in ''|*[!0-9]*) return 0 ;; esac
     allocated=$((allocated + n))
    done
    meta_total=$(cat "$fs_dir/allocation/metadata/total_bytes" 2>/dev/null) || return 0
    meta_used=$(cat "$fs_dir/allocation/metadata/bytes_used" 2>/dev/null) || return 0
    global_rsv=$(cat "$fs_dir/allocation/global_rsv_size" 2>/dev/null) || return 0
    case "$meta_total$meta_used$global_rsv" in ''|*[!0-9]*) return 0 ;; esac
    if [ "$device_bytes" -le 0 ];then
     return 0
    fi
    unallocated=$((device_bytes - allocated))
    if [ "$unallocated" -lt 0 ];then
     unallocated=0
    fi
    headroom=$((meta_total - meta_used - global_rsv))
    if [ "$headroom" -lt 0 ];then
     headroom=0
    fi
    if [ "$unallocated" -ge "$min_unallocated" ];then
     return 0
    fi
    # Keep small amounts of metadata headroom visible in GB.
    unallocated_gb=$(awk -v bytes="$unallocated" 'BEGIN {printf "%.3f", bytes / (1024 * 1024 * 1024)}')
    headroom_gb=$(awk -v bytes="$headroom" 'BEGIN {printf "%.3f", bytes / (1024 * 1024 * 1024)}')
    if [ "$headroom" -lt "$min_headroom" ];then
     echo "ERROR: server $HOSTNAME is out of disk space at $dir_to_check: btrfs metadata is exhausted ($unallocated_gb GB unallocated, $headroom_gb GB metadata headroom) although df reports free space - run 'btrfs balance start -dusage=50 $mountpoint' as root"
     return 2
    fi
    echo "WARNING: server $HOSTNAME is low on disk space at $dir_to_check: btrfs has only $unallocated_gb GB unallocated, metadata cannot grow beyond its $headroom_gb GB headroom - run 'btrfs balance start -dusage=50 $mountpoint' as root"
    return 1
}

# Note that the same function is found in util/transients/transient_factory_test31.sh
function check_free_space() {
    # Check every directory passed as an argument (default: the current
    # directory). Fails (returns 1) if ANY of them is below the hard limit,
    # after reporting all of them - so a caller can verify all the disks the
    # run will actually use (uploads, processing, working copy) in one call,
    # even before it has cd'd into any of them.
    local dirs_to_check
    if [ $# -gt 0 ];then
     dirs_to_check="$*"
    else
     dirs_to_check="."
    fi

    local free_space_kb free_space_gb
    local overall_status=0
    local btrfs_status
    local already_checked=""
    local dir_to_check

    # Hard limit for minimum required space in KB (5 GB = 5 * 1024 * 1024 KB)
    local required_space_kb_hardlimit=5242880

    # Soft limit for minimum required space in KB (100 GB = 100 * 1024 * 1024 KB)
    local required_space_kb_softlimit=104857600
    # Or change it to an externally set value if $WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB is set
    if [ -n "$WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB" ];then
     if [[ "$WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB" =~ ^[0-9]+$ ]] && [ "$WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB" -gt "$required_space_kb_hardlimit" ]; then
      required_space_kb_softlimit="$WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB"
     fi
    fi
    # Or change it to an externally set value if $WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB is set
    if [ -n "$WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB" ];then
     if [[ "$WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB" =~ ^[0-9]+$ ]] && [ "$WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB" -gt 0 ]; then
      required_space_kb_hardlimit="$WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB"
     fi
    fi
    # Ensure softlimit >= hardlimit
    if [ "$required_space_kb_softlimit" -lt "$required_space_kb_hardlimit" ]; then
     required_space_kb_softlimit="$required_space_kb_hardlimit"
    fi

    for dir_to_check in $dirs_to_check ;do
        if [ ! -d "$dir_to_check" ];then
         echo "WARNING from check_free_space(): $dir_to_check is not a directory"
         continue
        fi
        # Skip a directory we already reported (IMAGE_DATA_ROOT and
        # DATA_PROCESSING_ROOT are frequently the same path)
        case " $already_checked " in
         *" $dir_to_check "*) continue ;;
        esac
        already_checked="$already_checked $dir_to_check"

        # Use 'df -k' for portability across Linux, macOS, and FreeBSD
        free_space_kb=$(df -k "$dir_to_check" | awk 'NR==2 {print $4}')
        free_space_gb=$(awk -v kb="$free_space_kb" 'BEGIN {printf "%.1f", kb / (1024 * 1024)}')

        if [ "$free_space_kb" -ge "$required_space_kb_softlimit" ]; then
            echo "server $HOSTNAME has sufficient free disk space available: $free_space_gb GB at $dir_to_check"
        elif [ "$free_space_kb" -ge "$required_space_kb_hardlimit" ]; then
            echo "WARNING: server $HOSTNAME is low on disk space, only $free_space_gb GB free at $dir_to_check"
        else
            echo "ERROR: server $HOSTNAME is out of disk space, only $free_space_gb GB free at $dir_to_check"
            overall_status=1
        fi

        # btrfs metadata exhaustion is invisible to df (see the function above)
        check_btrfs_metadata_space "$dir_to_check"
        btrfs_status=$?
        if [ "$btrfs_status" -eq 2 ];then
            overall_status=1
        fi
    done

    return $overall_status
}

# Record the verdict of the transient search on this upload in the list that
# monitoring_update.py reads: transient_search_verdicts.txt in IMAGE_DATA_ROOT
# (see the comment above RUN_VERDICTS_BASENAME in nmw_monitoring_lib.py), one
# line per image of the upload:
#  <unix time> <verdict> <results_* directory> <image name> [<reason>]
# The image name drops the wcs_/fd_/d_ prefixes and the .fz suffix of the
# copies the pipeline makes, so every copy of the frame (uploads, quarantine,
# archive) finds its line; the newest line of an image wins. The verdicts are
# pending (written right before the transient search starts), ok, error (the
# report holds a line containing ERROR) and failed (no complete report, or a
# nonzero exit code). The manual monitoring modes measure only the images of
# runs that were not rejected, and record the images of rejected runs as
# processed and rejected in the monitoring ledgers. The lines of one call go
# out in a single short append, so concurrent runs do not interleave them.
# The file belongs to the user that creates it - on a server, the web server
# user that runs the uploads; run manual reprocessing as that user as well
# (sudo -u apache), or its appends fail with a WARNING.
# Arguments: verdict reason
function record_transient_search_verdict {
 local VERDICT="$1"
 local REASON="$2"
 local VERDICT_LIST="$IMAGE_DATA_ROOT/transient_search_verdicts.txt"
 local UNIXTIME
 local IMAGE_FILE
 local CORE_NAME
 local CORE_NAMES=""
 local LINES=""
 local N_IMAGES=0
 UNIXTIME=$(date +%s)
 # one line without tabs, at most 300 characters
 REASON=$(printf '%s' "$REASON" | tr '\t\r\n' '   ' | cut -c1-300)
 for IMAGE_FILE in "$ABSOLUTE_PATH_TO_IMAGES"/*.fts "$ABSOLUTE_PATH_TO_IMAGES"/*.fits "$ABSOLUTE_PATH_TO_IMAGES"/*.fit "$ABSOLUTE_PATH_TO_IMAGES"/*.fts.fz "$ABSOLUTE_PATH_TO_IMAGES"/*.fits.fz "$ABSOLUTE_PATH_TO_IMAGES"/*.fit.fz ;do
  if [ ! -f "$IMAGE_FILE" ];then
   continue
  fi
  CORE_NAME=$(basename "$IMAGE_FILE")
  CORE_NAME="${CORE_NAME%.fz}"
  CORE_NAME="${CORE_NAME#wcs_}"
  CORE_NAME="${CORE_NAME#fd_}"
  CORE_NAME="${CORE_NAME#d_}"
  # the list is whitespace-separated
  case "$CORE_NAME" in
   *[[:space:]]*) continue ;;
  esac
  CORE_NAMES="$CORE_NAMES$CORE_NAME
"
 done
 while read -r CORE_NAME ;do
  if [ -z "$CORE_NAME" ];then
   continue
  fi
  if [ -n "$REASON" ];then
   LINES="$LINES$UNIXTIME $VERDICT $VAST_RESULTS_DIR_FILENAME $CORE_NAME $REASON
"
  else
   LINES="$LINES$UNIXTIME $VERDICT $VAST_RESULTS_DIR_FILENAME $CORE_NAME
"
  fi
  N_IMAGES=$((N_IMAGES + 1))
 done < <(printf '%s' "$CORE_NAMES" | sort -u)
 if [ $N_IMAGES -eq 0 ];then
  echo "WARNING: no images found in $ABSOLUTE_PATH_TO_IMAGES - the transient search verdict ($VERDICT) is not recorded" | tee -a "$AUTOPROCESS_LOG"
  return 1
 fi
 if ! printf '%s' "$LINES" >> "$VERDICT_LIST" ;then
  echo "WARNING: cannot append the transient search verdict ($VERDICT) to $VERDICT_LIST" | tee -a "$AUTOPROCESS_LOG"
  return 1
 fi
 # The manual monitoring modes run as another user and must be able to read it
 if [ -O "$VERDICT_LIST" ];then
  chmod 644 "$VERDICT_LIST" 2>/dev/null
 fi
 echo "Transient search verdict: $VERDICT for $N_IMAGES image(s) recorded in $VERDICT_LIST" | tee -a "$AUTOPROCESS_LOG"
 return 0
}


# Check input
if [ -z "$INPUT_ZIP_ARCHIVE" ];then
 echo "ERROR: no input ZIP archive $INPUT_ZIP_ARCHIVE" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi

INPUT_DIR_NOT_ZIP_ARCHIVE=0
if [ -d "$INPUT_ZIP_ARCHIVE" ];then
 echo "The input is a directory $INPUT_ZIP_ARCHIVE" | tee -a "$AUTOPROCESS_LOG"

 #
 # Figure out fits file extension for this dataset
 FITS_FILE_EXT=$(for POSSIBLE_FITS_FILE_EXT in fts fits fit ;do for IMGFILE in "$INPUT_ZIP_ARCHIVE"/*."$POSSIBLE_FITS_FILE_EXT" ;do if [ -f "$IMGFILE" ];then echo "$POSSIBLE_FITS_FILE_EXT"; break; fi ;done ;done)
 if [ -z "$FITS_FILE_EXT" ];then
  FITS_FILE_EXT="fts"
 fi
 export FITS_FILE_EXT
 echo "FITS_FILE_EXT=$FITS_FILE_EXT" | tee -a "$AUTOPROCESS_LOG"
 #


 N_FITS_FILES=$(ls "$INPUT_ZIP_ARCHIVE"/*."$FITS_FILE_EXT" | wc -l)
 if [ $N_FITS_FILES -ge 2 ];then
  INPUT_DIR_NOT_ZIP_ARCHIVE=1
  echo "The input directory contains at lest 2 FITS files "
  ls "$INPUT_ZIP_ARCHIVE"/*."$FITS_FILE_EXT"
  INPUT_IMAGE_DIR_PATH_INSTEAD_OF_ZIP_ARCHIVE="$INPUT_ZIP_ARCHIVE"
 fi
fi

if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
 if [ ! -f "$INPUT_ZIP_ARCHIVE" ];then
  echo "ERROR: input ZIP archive $INPUT_ZIP_ARCHIVE does not exist"  | tee -a "$AUTOPROCESS_LOG"
  exit 1
 fi
 if [ ! -s "$INPUT_ZIP_ARCHIVE" ];then
  echo "ERROR: input ZIP archive $INPUT_ZIP_ARCHIVE is empty"  | tee -a "$AUTOPROCESS_LOG"
  exit 1
 fi
 if [ -d "$INPUT_ZIP_ARCHIVE" ];then
  echo "ERROR: input $INPUT_ZIP_ARCHIVE is a directory, not a ZIP archive"  | tee -a "$AUTOPROCESS_LOG"
  exit 1
 fi
 ABSOLUTE_INPUT_ARCHIVE=$(readlink -f -- "$INPUT_ZIP_ARCHIVE")
fi

if [ ! -d "$IMAGE_DATA_ROOT" ];then
 echo "ERROR: there is no image data directory $IMAGE_DATA_ROOT" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi

if [ ! -d "$DATA_PROCESSING_ROOT" ];then
 echo "ERROR: there is no data processing directory $DATA_PROCESSING_ROOT" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi

if [ ! -d "$VAST_REFERENCE_COPY" ];then
 echo "ERROR: cannot find VaST installation in directory $VAST_REFERENCE_COPY"  | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi



# Make up file names
SESSION_KEY=$(set_session_key) # or SESSION_KEY=`set_session_key`
ZIP_ARCHIVE_FILENAME=$(basename "$INPUT_ZIP_ARCHIVE")
DATASET_NAME=$(basename "$ZIP_ARCHIVE_FILENAME" .zip)
DATASET_NAME=$(basename "$DATASET_NAME" .rar)
if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 1 ];then
 DATASET_NAME="reprocess_$DATASET_NAME"
fi
# set the TEST_RUN flag in order not to send emails etc
TEST_RUN=0
echo "$DATASET_NAME" | grep --quiet -e 'vast_test' -e 'saturn_test' -e 'test' -e 'Test' -e 'TEST'
if [ $? -eq 0 ];then
 TEST_RUN=1
fi
#
# Set variables containg important directlry names readonly as we'll be deleting them and don't want to delete soemthing else
VAST_WORKING_DIR_FILENAME="vast_${DATASET_NAME}_${SESSION_KEY}"
readonly VAST_WORKING_DIR_FILENAME
VAST_RESULTS_DIR_FILENAME="results_$(date +'%Y%m%d_%H%M%S')_${DATASET_NAME}_${SESSION_KEY}"
readonly VAST_RESULTS_DIR_FILENAME
LOCAL_PATH_TO_IMAGES="img_${DATASET_NAME}_${SESSION_KEY}"
readonly LOCAL_PATH_TO_IMAGES


if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
 # First copy ZIP archive with second-epoch images to the $IMAGE_DATA_ROOT
 PATH_TO_ZIP_ARCHIVE=$(dirname "$INPUT_ZIP_ARCHIVE")
 # Moved down as we want to do it after sleep
 #if [ "$PATH_TO_ZIP_ARCHIVE" != "$IMAGE_DATA_ROOT" ];then
 # cp -vf "$INPUT_ZIP_ARCHIVE" "$IMAGE_DATA_ROOT"
 #fi
 # We'll need ABSOLUTE_PATH_TO_ZIP_ARCHIVE to write out the results URL
 ABSOLUTE_PATH_TO_ZIP_ARCHIVE=$(readlink -f "$PATH_TO_ZIP_ARCHIVE")
 #
 # We need to create results_url.txt ASAP as upload.py is waiting for it
 # Place the redirect link
 echo "$URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME/" > "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE/results_url.txt"
 #
else
 ABSOLUTE_PATH_TO_ZIP_ARCHIVE=""
fi
readonly ABSOLUTE_PATH_TO_ZIP_ARCHIVE

# we want this to be after results_url.txt is created
###########################################################################
# this check is slow an unlikely to fail, OK to put after creating results_url.txt that we want ASASP
##### Check if $VAST_REFERENCE_COPY seems to contain a working copy of VaST #####
if [ ! -x "$VAST_REFERENCE_COPY/vast" ];then
 echo "ERROR: cannot find the main VaST executable at $VAST_REFERENCE_COPY/vast" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
# Check if vast actually runs
"$VAST_REFERENCE_COPY"/vast --help 2>&1 | grep --quiet 'VaST'
if [ $? -ne 0 ];then
 echo "ERROR: VaST does not seem to run $VAST_REFERENCE_COPY/vast --help" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
if [ ! -x "$VAST_REFERENCE_COPY/util/transients/transient_factory_test31.sh" ];then 
 echo "ERROR: cannot find the main VaST data processing script at $VAST_REFERENCE_COPY/util/transients/transient_factory_test31.sh" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
##########
###########################################################################
# Set max system stress parameters
# (normally they should be set in local_config.sh)
#
if [ -z "$MAX_IOWAIT_PERCENT" ];then
 MAX_IOWAIT_PERCENT=3.0
fi
#
if [ -z "$MAX_CPU_TEMP_C" ];then
 MAX_CPU_TEMP_C=70.0
fi
#
if [ -z "$MAX_SYSTEM_LOAD" ];then
 if [ -f /proc/cpuinfo ];then
  # Try to guess an appropriate MAX_SYSTEM_LOAD for starting a new process
  # We have "sysrem pile-up" problem on kadar2 server when MAX_SYSTEM_LOAD is threads/2
  MAX_SYSTEM_LOAD=$(cat /proc/cpuinfo | grep -c 'processor' | awk '{threads=$1; print (threads/3 > 3 ? int(threads/3) : 3)}')
  # and since we are at it, set OMP_NUM_THREADS that will be used by vast and sysrem tools
  if [ -z "$OMP_NUM_THREADS" ];then
   OMP_NUM_THREADS=$(cat /proc/cpuinfo | grep -c 'processor' | awk '{threads=$1; print (threads == 1 ? 1 : (threads == 2 ? 2 : (threads/2 > 1 ? int(threads/2) : 1)))}')
   export OMP_NUM_THREADS
  fi
 fi
 # fallback
 if [ -z "$MAX_SYSTEM_LOAD" ];then
  MAX_SYSTEM_LOAD=3.0
 fi
fi
# disable load limit if we are testing in GitHub Actions
if [ -n "$GITHUB_ACTIONS" ] && [ "$GITHUB_ACTIONS" = "true" ];then
 AUTOPROCESS_NO_WAIT="yes"
 # actually this is redundant as we set AUTOPROCESS_NO_WAIT="yes" above
 MAX_IOWAIT_PERCENT=99.0
 MAX_CPU_TEMP_C=99.0
 MAX_SYSTEM_LOAD=99.0
fi
#
###########################################################################
############ Do not start the wait if we are out of disk space ############
# Runs before any cd, so name the disks the run will actually use rather than
# the CGI's cwd (typically a different, smaller filesystem)
if ! check_free_space "$IMAGE_DATA_ROOT" "$DATA_PROCESSING_ROOT" ;then
 echo "ERROR free disk space check faield before starting to wait for our turn" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
############### Delay processing if the server load is high ###############
UNIXSEC_START_WAITLOAD=$(date +%s)

wait_for_our_turn_to_start_processing | tee -a "$AUTOPROCESS_LOG"

echo "Done sleeping" | tee -a "$AUTOPROCESS_LOG"
UNIXSEC_STOP_WAITLOAD=$(date +%s)
###########################################################################

echo "Changing directory to $IMAGE_DATA_ROOT"  | tee -a "$AUTOPROCESS_LOG"
cd "$IMAGE_DATA_ROOT" || exit 1
#
echo -n "Checking write permissions for the current directory ( $PWD ) ... " | tee -a "$AUTOPROCESS_LOG"
touch testfile$$.tmp
if [ $? -eq 0 ];then
 rm -f testfile$$.tmp
 echo "OK" | tee -a "$AUTOPROCESS_LOG"
else
 echo "ERROR: please make sure you have write permissions for the current directory.

Maybe you need something like:
sudo chown -R $USER $PWD" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
#

if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
 # Remove image directory with the same name if exist
 if [ -d "$LOCAL_PATH_TO_IMAGES" ];then
  rm -rf "$LOCAL_PATH_TO_IMAGES"
 fi
 mkdir "$LOCAL_PATH_TO_IMAGES"
 ABSOLUTE_PATH_TO_IMAGES="$IMAGE_DATA_ROOT/$LOCAL_PATH_TO_IMAGES"
 echo "Setting archive directory path ABSOLUTE_PATH_TO_IMAGES= $ABSOLUTE_PATH_TO_IMAGES" | tee -a "$AUTOPROCESS_LOG"
else
 #INPUT_IMAGE_DIR_PATH_INSTEAD_OF_ZIP_ARCHIVE=$(basename $INPUT_IMAGE_DIR_PATH_INSTEAD_OF_ZIP_ARCHIVE)
 ABSOLUTE_PATH_TO_IMAGES=$(readlink -f "$INPUT_IMAGE_DIR_PATH_INSTEAD_OF_ZIP_ARCHIVE")
 #### Not sure how the above line worked befor
 if [ -z "$ABSOLUTE_PATH_TO_IMAGES" ];then
  ABSOLUTE_PATH_TO_IMAGES=$(readlink -f $(basename "$INPUT_IMAGE_DIR_PATH_INSTEAD_OF_ZIP_ARCHIVE"))
 fi
 ####
 echo "Setting input directory path ABSOLUTE_PATH_TO_IMAGES= $ABSOLUTE_PATH_TO_IMAGES" | tee -a "$AUTOPROCESS_LOG"
fi # if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
if [ ! -d "$ABSOLUTE_PATH_TO_IMAGES" ];then
 echo "ERROR: cannot find directory containing the absolute path to images $ABSOLUTE_PATH_TO_IMAGES "  | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
# Remove results directory with the same name if exist
if [ -d "$VAST_RESULTS_DIR_FILENAME" ];then
 rm -rf "$VAST_RESULTS_DIR_FILENAME"
fi
mkdir "$VAST_RESULTS_DIR_FILENAME"

if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
 # Stage directly in this run's unique image directory. Copying first to
 # IMAGE_DATA_ROOT/<client basename> let concurrent same-named uploads
 # overwrite one another before mv, and could overwrite an existing file.
 if ! cp -v -- "$ABSOLUTE_INPUT_ARCHIVE" "$ABSOLUTE_PATH_TO_IMAGES/$ZIP_ARCHIVE_FILENAME"; then
  echo "ERROR: cannot stage the uploaded archive" | tee -a "$AUTOPROCESS_LOG"
  exit 1
 fi

 echo "Changing directory to $ABSOLUTE_PATH_TO_IMAGES"  | tee -a "$AUTOPROCESS_LOG"
 cd "$ABSOLUTE_PATH_TO_IMAGES" || exit 1
 if [ ! -f "$ZIP_ARCHIVE_FILENAME" ];then
  echo "ERROR: cannot find $ABSOLUTE_PATH_TO_IMAGES/$ZIP_ARCHIVE_FILENAME" x
  exit 1
 fi

 # Check if this is a RAR archive
 if file "$ZIP_ARCHIVE_FILENAME" | grep --quiet 'RAR archive' ;then
  command -v rar &> /dev/null
  if [ $? -eq 0 ];then
   rar e "$ZIP_ARCHIVE_FILENAME"
   if [ $? -ne 0 ];then
    echo "ERROR: cannot extradct the RAR archive $ZIP_ARCHIVE_FILENAME"  | tee -a "$AUTOPROCESS_LOG"
    exit 1
   fi
  else
   command -v unrar &> /dev/null
   if [ $? -ne 0 ];then
    echo "ERROR: cannot extradct the RAR archive $ZIP_ARCHIVE_FILENAME"  | tee -a "$AUTOPROCESS_LOG"
    exit 1
   else
    unrar e "$ZIP_ARCHIVE_FILENAME"
    if [ $? -ne 0 ];then
     echo "ERROR: cannot extradct the RAR archive - please install rar or unrar"  | tee -a "$AUTOPROCESS_LOG"
     exit 1
    fi
   fi
  fi
 elif file "$ZIP_ARCHIVE_FILENAME" | grep --quiet 'Zip archive' ;then
  # -n Never overwrite existing files. If a file with the same name exists, it skips extraction of that file without asking for user input.
  # -j Junk the paths (extract all files into the current directory without directory structure).
  unzip -n -j "$ZIP_ARCHIVE_FILENAME"
  if [ $? -ne 0 ];then
   echo "ERROR: cannot extradct the ZIP archive $ZIP_ARCHIVE_FILENAME"  | tee -a "$AUTOPROCESS_LOG"
   exit 1
  fi
 else
  echo "ERROR: unrecognized archive type $ZIP_ARCHIVE_FILENAME"  | tee -a "$AUTOPROCESS_LOG"
  exit 1
 fi
 # remove the archive file
 rm -f "$ZIP_ARCHIVE_FILENAME"
 # Drop any symlink the archive may have created before touching permissions.
 # upload.py3 rejects symlink members, but this is the last line of defence and
 # covers the paths that do not go through it (a directly staged archive, or a
 # zipfile/rarfile module that could not inspect the member). Info-ZIP recreates
 # a symlink member even under "unzip -j".
 find . -type l -exec rm -f {} + 2>/dev/null
 # Set restrictive permissions on the extracted files, just in case.
 # NOTE: "chmod -R 0644 *" must not be used here. The glob puts each extracted
 # name on the command line, where chmod FOLLOWS a symlink, so a crafted archive
 # could chmod a file or directory outside this directory - including the VaST
 # reference copy, which would break every subsequent upload. "find -type f"
 # never follows a symlink and never passes one to chmod.
 find . -type f -exec chmod 0644 {} + 2>/dev/null
fi # if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then

##### At this point we have input directory with images at $ABSOLUTE_PATH_TO_IMAGES #####


# If not done above
if [ -z "$FITS_FILE_EXT" ];then
 # Figure out fits file extension for this dataset
 FITS_FILE_EXT=$(for POSSIBLE_FITS_FILE_EXT in fts fits fit ;do for IMGFILE in *."$POSSIBLE_FITS_FILE_EXT" ;do if [ -f "$IMGFILE" ];then echo "$POSSIBLE_FITS_FILE_EXT"; break; fi ;done ;done)
 if [ -z "$FITS_FILE_EXT" ];then
  FITS_FILE_EXT="fts"
 fi
 export FITS_FILE_EXT
 echo "FITS_FILE_EXT=$FITS_FILE_EXT"
fi
#

# Rename SF files
echo "Changing directory to $ABSOLUTE_PATH_TO_IMAGES"  | tee -a "$AUTOPROCESS_LOG"
cd "$ABSOLUTE_PATH_TO_IMAGES" || exit 1
#
echo -n "Checking write permissions for the current directory ( $PWD ) ... " | tee -a "$AUTOPROCESS_LOG"
touch testfile$$.tmp
if [ $? -eq 0 ];then
 rm -f testfile$$.tmp
 echo "OK" | tee -a "$AUTOPROCESS_LOG"
else
 echo "ERROR: please make sure you have write permissions for the current directory.

Maybe you need something like:
sudo chown -R $USER $PWD" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
#
echo "Renaming the SF files"  | tee -a "$AUTOPROCESS_LOG"
for i in *-SF*."$FITS_FILE_EXT" ;do 
 if [ -f "$i" ];then
  mv "$i" "${i/-SF/}"
 fi 
done
#
echo "Renaming the 2021_ field name files (should be 2021-)" | tee -a "$AUTOPROCESS_LOG"
for i in *"2021_"*."$FITS_FILE_EXT" ;do 
 if [ -f "$i" ];then
  mv "$i" "${i/2021_/2021-}" 
 fi
done
echo "Removing fd_*.* (old calibrated files)" | tee -a "$AUTOPROCESS_LOG"
for i in fd_*."$FITS_FILE_EXT" ;do
 if [ -f "$i" ];then
  rm -f "$i"
 fi
done




# make a VaST Copy
echo "Changing directory to $DATA_PROCESSING_ROOT"  | tee -a "$AUTOPROCESS_LOG"
cd "$DATA_PROCESSING_ROOT" || exit 1
#
echo -n "Checking write permissions for the current directory ( $PWD ) ... " | tee -a "$AUTOPROCESS_LOG"
touch testfile$$.tmp
if [ $? -eq 0 ];then
 rm -f testfile$$.tmp
 echo "OK" | tee -a "$AUTOPROCESS_LOG"
else
 echo "ERROR: please make sure you have write permissions for the current directory.
Maybe you need something like:
sudo chown -R $USER $PWD" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
#

# Make sure we have enough disk space before doing this (we are cd'd into
# DATA_PROCESSING_ROOT here, which is where the VaST working copy is rsynced)
if ! check_free_space "$DATA_PROCESSING_ROOT" ;then
 echo "ERROR free disk space check faield before rsync" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi

echo "Making a copy of $(readlink -f "$VAST_REFERENCE_COPY") to $VAST_WORKING_DIR_FILENAME" | tee -a "$AUTOPROCESS_LOG"
# use rsync instead of cp to ignore large and unneeded files
# '/' tells rsync we want the content of the directory, not the directory itself
#rsync -avz --exclude 'astorb.dat' --exclude 'lib/catalogs' --exclude 'src' --exclude '.git' --exclude '.github' $(readlink -f "$VAST_REFERENCE_COPY")/ "$VAST_WORKING_DIR_FILENAME"
# -z is not needed, it's compression
# --whole-file skips file comparison and increases speed for local transfers
# --omit-dir-times skipping directory timestamp updates can reduce metadata write
# --no-times avoid copying file modification times
rsync -av --whole-file --no-times --omit-dir-times --exclude 'astorb.dat' --exclude 'lib/catalogs' --exclude 'src' --exclude '.git' --exclude '.github' "$(readlink -f "$VAST_REFERENCE_COPY")/" "$VAST_WORKING_DIR_FILENAME"
if [ $? -ne 0 ];then
 echo "ERROR running rsync" | tee -a "$AUTOPROCESS_LOG"
 exit 1
fi
cd "$VAST_WORKING_DIR_FILENAME" || exit 1
# create symlinks
ln -s "$(readlink -f "$VAST_REFERENCE_COPY")/astorb.dat" astorb.dat
cd lib/ || exit 1
ln -s "$(readlink -f "$VAST_REFERENCE_COPY")/lib/catalogs" catalogs
cd .. || exit 1
#

# We should be at $VAST_WORKING_DIR_FILENAME
echo "We are currently at $PWD" | tee -a "$AUTOPROCESS_LOG"

#
if [ -d transient_report ];then
 echo "Removing transient_report" | tee -a "$AUTOPROCESS_LOG"
 rm -rf transient_report
fi
ln -s "../$VAST_RESULTS_DIR_FILENAME" transient_report

# Report that we are ready to go
echo "Reporting the start of work"  | tee -a "$AUTOPROCESS_LOG"
HOST=$(hostname)
HOST="@$HOST"
NAME="$USER$HOST"
DATETIME=$(LANG=C date --utc)
SCRIPTNAME=$(basename $0)
MSG="The script $0 has started on $DATETIME at $PWD with the following parameters:
IMAGE_DATA_ROOT=$IMAGE_DATA_ROOT
DATA_PROCESSING_ROOT=$DATA_PROCESSING_ROOT
VAST_REFERENCE_COPY=$VAST_REFERENCE_COPY
INPUT_ZIP_ARCHIVE=$INPUT_ZIP_ARCHIVE
VAST_WORKING_DIR_FILENAME=$VAST_WORKING_DIR_FILENAME
PATH_TO_ZIP_ARCHIVE=$PATH_TO_ZIP_ARCHIVE
ABSOLUTE_PATH_TO_ZIP_ARCHIVE=$ABSOLUTE_PATH_TO_ZIP_ARCHIVE

Full path to VaST: $DATA_PROCESSING_ROOT/$VAST_WORKING_DIR_FILENAME

The results should appear at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME/
"
echo "
$MSG

"  | tee -a "$AUTOPROCESS_LOG"
############################################################################
# Source monitoring: pre-factory prep (see source_monitoring_design.md).
# Writes the positions file of activated monitored sources that fall on this
# field and exports MONITORING_POSITIONS_FILE for the factory's monitoring
# block. Completely inert when uploads/monitoring/ does not exist on this
# machine (the registry root is created only by a manual --reconcile run).
UNMW_SCRIPT_DIR_FOR_MONITORING="$UNMW_SCRIPT_DIR"
unset MONITORING_POSITIONS_FILE
if [ -s "$UNMW_SCRIPT_DIR_FOR_MONITORING/monitoring_update.py" ] && [ -d "$IMAGE_DATA_ROOT/monitoring" ];then
 MONITORING_POSITIONS_FILE=$(python3 "$UNMW_SCRIPT_DIR_FOR_MONITORING/monitoring_update.py" --prepare "$ABSOLUTE_PATH_TO_IMAGES" 2>> "$IMAGE_DATA_ROOT/monitoring_update.log")
 if [ -n "$MONITORING_POSITIONS_FILE" ] && [ -s "$MONITORING_POSITIONS_FILE" ];then
  export MONITORING_POSITIONS_FILE
  echo "Source monitoring: positions file $MONITORING_POSITIONS_FILE" | tee -a "$AUTOPROCESS_LOG"
 else
  unset MONITORING_POSITIONS_FILE
 fi
fi
############################################################################
# The VaST factory may process several fields in one run. Save the inputs
# from the normal faint pass, but defer all measurements until the verdict.
unset UNMW_SPACECRAFT_HOOK UNMW_SPACECRAFT_RUN UNMW_SPACECRAFT_LOG
if [ "${UNMW_SPACECRAFT_MEASURE:-}" = "yes" ];then
 UNMW_SPACECRAFT_LOG="$UNMW_SPACECRAFT_STATE/measure.log"
 if [[ "$UNMW_SPACECRAFT_STATE" = /* && -d "$UNMW_SPACECRAFT_STATE" &&
       "$UNMW_SPACECRAFT_RELEASE" = /* && -L "$UNMW_SPACECRAFT_RELEASE" && -d "$UNMW_SPACECRAFT_RELEASE" &&
       "$UNMW_SPACECRAFT_PYTHON" = /* && -f "$UNMW_SPACECRAFT_PYTHON" && -x "$UNMW_SPACECRAFT_PYTHON" &&
       -r "$UNMW_SCRIPT_DIR_FOR_MONITORING/spacecraft_service/worker.py" ]] &&
    (umask 077; : >> "$UNMW_SPACECRAFT_LOG") &&
    UNMW_SPACECRAFT_RUN=$(mktemp -d "$UNMW_SPACECRAFT_STATE/run.XXXXXXXX" 2>> "$UNMW_SPACECRAFT_LOG");then
  export UNMW_SPACECRAFT_RUN UNMW_SPACECRAFT_LOG
  export UNMW_SPACECRAFT_HOOK="$UNMW_SCRIPT_DIR_FOR_MONITORING/spacecraft_service/worker.py"
 else
  unset UNMW_SPACECRAFT_RUN UNMW_SPACECRAFT_LOG
  echo "Warning: skipping spacecraft measurements, check worker, state and release settings" | tee -a "$AUTOPROCESS_LOG"
 fi
fi
############################################################################
# Until the transient search has finished, its verdict is pending: the
# plate-solved wcs_* images appear in the image directory while the run is
# still going, and a manual monitoring rescan must not measure them yet
record_transient_search_verdict "pending" ""
echo "Starting work"  | tee -a "$AUTOPROCESS_LOG"
UNIXSEC_START=$(date +%s)
########################## ACTUAL WORK ##########################
util/transients/transient_factory_test31.sh "$ABSOLUTE_PATH_TO_IMAGES"
SCRIPT_EXIT_CODE=$?
echo "SCRIPT_EXIT_CODE=$SCRIPT_EXIT_CODE" | tee -a "$AUTOPROCESS_LOG"
# The verdict of the transient search on this upload: any line containing
# ERROR in the report rejects the run - the rule of the nightly summary page
# and of the monitoring ingest below, with no distinction between fatal and
# non-fatal conditions - and so does a missing or incomplete report or a
# nonzero exit code. A rejection is recorded at once (a write at the end of
# the script is lost when the script is killed). A successful run stays
# 'pending' until its own monitoring measurements are in the ledgers (see
# below), so that a manual rescan cannot measure its images first and bypass
# the frame-quality check of the ingest; if the script is killed before
# that, the stale 'pending' verdict counts as failed.
if [ ! -s transient_report/index.html ];then
 RUN_VERDICT="failed"
 RUN_VERDICT_REASON="the transient search left no report (transient_report/index.html is missing or empty)"
elif grep --quiet 'ERROR' transient_report/index.html ;then
 RUN_VERDICT="error"
 RUN_VERDICT_REASON=$(grep --max-count=1 'ERROR' transient_report/index.html | sed 's/<[^>]*>//g')
elif ! grep --quiet 'Processing complete!' transient_report/index.html ;then
 RUN_VERDICT="failed"
 RUN_VERDICT_REASON="the transient search did not complete (no 'Processing complete!' in its report)"
elif [ $SCRIPT_EXIT_CODE -ne 0 ];then
 RUN_VERDICT="failed"
 RUN_VERDICT_REASON="the transient search exited with code $SCRIPT_EXIT_CODE"
else
 RUN_VERDICT="ok"
 RUN_VERDICT_REASON=""
fi
if [ "$RUN_VERDICT" != "ok" ];then
 record_transient_search_verdict "$RUN_VERDICT" "$RUN_VERDICT_REASON"
fi
CPU_TEMERATURE_AT_THE_END_OF_THE_RUN_STRING=$(is_temperature_low log)
# What happened to the closed-roof Slack alert, for the autoprocess.txt record
ROOF_CLOSED_ALERT_DECISION=""
#################################################################
if [ ! -f transient_report/index.html ];then
 ERROR_MSG="no transient_report/index.html"
 echo "ERROR: $ERROR_MSG" | tee -a "$AUTOPROCESS_LOG"
 MSG="A VaST error occured: $ERROR_MSG
Please check it at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME"
elif [ ! -s transient_report/index.html ];then
 ERROR_MSG="empty transient_report/index.html"
 echo "ERROR: $ERROR_MSG" | tee -a "$AUTOPROCESS_LOG"
 MSG="A VaST error occured: $ERROR_MSG
Please check it at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME"
else
 # nonempty 'transient_report/index.html' is found
 echo "$CPU_TEMERATURE_AT_THE_END_OF_THE_RUN_STRING" | tee -a transient_report/index.html
 ## Check for extra bright transients and send a special e-mail message
 cat "transient_report/index.html" | grep -v -e 'This object is listed in planets.txt' -e 'This object is listed in comets.txt' -e 'This object is listed in moons.txt' | grep -B1 'galactic' | grep -v -e 'galactic' -e '--' | while read A ;do   
  echo $A | awk '{if ( $5<9.5 && $5>-5.0 ) print "FOUND"}' | grep --quiet "FOUND" 
  if [ $? -eq 0 ];then
   N_NOT_FOUND_IN_CATALOGS=$(grep -A4 "$A" "transient_report/index.html" | grep -c 'not found')
   if [ $N_NOT_FOUND_IN_CATALOGS -ge 3 ];then
    # Allow only for new sources, not flares produce the 'bright candidate' alert
    # (as "flares" are often triggered by misidentification of stars on the reference and new images)
    grep -B6 "$A" "transient_report/index.html" | grep --quiet 'Discovery image 3'
    if [ $? -eq 0 ];then
     continue
    fi
    # If we are still here - we want to raise the 'bright candidate' alert
    BRIGHT_TRANSIENT_NAME=$(grep -B17 "$A" "transient_report/index.html" | grep 'a name=' | awk -F"'" '{print $2}')
    MSG="A bright candidate transient is found

$A

Please check it at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME/#$BRIGHT_TRANSIENT_NAME"
    # Just send this to kirx
    if [ -n "$CURL_USERNAME_URL_TO_EMAIL_KIRX" ] && [ $TEST_RUN -eq 0 ];then
     curl --silent $CURL_USERNAME_URL_TO_EMAIL_KIRX --data-urlencode "name=[NMW bright candidate] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
    fi
   fi
  fi  
 done # Check for extra bright transients
 #############
 # Check for errors
 ### Check for the stuck camera
 grep 'ERROR' "transient_report/index.html" | grep 'camera is stuck'
 if [ $? -eq 0 ];then
  FIELD=$(grep 'Processing fields' transient_report/index.html | sed 's:Processing:processing:g' | sed 's:<br>::g')
  MSG="A camera error occured while $FIELD
The cmaera seems to be repeatedly writing the same image!!!
The detailed log output is at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME"
  if [ -n "$CURL_USERNAME_URL_TO_EMAIL_TEAM" ] && [ $TEST_RUN -eq 0 ];then
   curl --silent $CURL_USERNAME_URL_TO_EMAIL_TEAM --data-urlencode "name=[NMW ERROR] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
  fi
  # Slack notification to the team channel (subject folded into the text).
  if [ -n "$SLACK_WEBHOOK_URL_TEAM" ] && [ $TEST_RUN -eq 0 ];then
   SLACK_TEXT="[NMW ERROR] $NAME running $SCRIPTNAME
$MSG"
   curl --silent -X POST -H 'Content-type: application/json' \
        --data "$(printf '%s' "$SLACK_TEXT" | python3 -c 'import json,sys; print(json.dumps({"text": sys.stdin.read()}))')" \
        "$SLACK_WEBHOOK_URL_TEAM"
  fi
 else
  ### Check for all other errors
  grep --quiet 'ERROR' "transient_report/index.html"
  if [ $? -eq 0 ] || [ $SCRIPT_EXIT_CODE -ne 0 ] ;then
   ERROR_MSG=$(grep --max-count=1 'ERROR' "transient_report/index.html")
   FIELD=$(grep 'Processing fields' transient_report/index.html | sed 's:Processing:processing:g' | sed 's:<br>::g')
   MSG="An error occured while $FIELD
Please check it at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME"
  fi
 fi # grep 'ERROR' "transient_report/index.html" | grep 'camera is stuck'
 ### Check for the closed observatory roof: VaST writes a line with both ERROR and
 ### OBSERVATORY ROOF CLOSED when the latest new image shows no stars and no sky
 ### light while the camera keeps imaging (cross-repo contract, see README.md).
 ### A successful run may re-arm the rate-limited alert (roof_closed_alert.sh).
 if grep 'ERROR' "transient_report/index.html" | grep --quiet 'OBSERVATORY ROOF CLOSED' ;then
  if declare -F roof_closed_alert > /dev/null ;then
   ROOF_CLOSED_ALERT_DECISION=$(roof_closed_alert transient_report/index.html "$URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME/")
  else
   ROOF_CLOSED_ALERT_DECISION="Closed-roof Slack alert: not sent - roof_closed_alert.sh is missing from $UNMW_SCRIPT_DIR"
  fi
 elif [ "$RUN_VERDICT" = "ok" ] && declare -F roof_closed_alert_rearm > /dev/null ;then
  ROOF_CLOSED_ALERT_DECISION=$(roof_closed_alert_rearm transient_report/index.html)
 fi
 if [ -n "$ROOF_CLOSED_ALERT_DECISION" ];then
  echo "$ROOF_CLOSED_ALERT_DECISION" | tee -a "$AUTOPROCESS_LOG"
 fi
fi # if [ ! -f transient_report/index.html ];then
# Source monitoring: quality-check and ingest the factory's monitoring
# measurements. The frame-quality (cloud) check needs the frame and
# reference-frame star catalogs that live in the VaST working copy, and the
# ingest reads the raw measurements file from the same copy, so BOTH run
# synchronously here, before the working copy is deleted further down (the
# previous detached ingest raced that deletion). The transient alerts above
# are already sent at this point, so the only cost is a slightly later
# script completion.
# Run-status guard: the measurements of a run whose verdict is not 'ok' (see
# above) are never published. They are recorded in the ledgers as
# processed-and-rejected instead (--ingest-rejected: status run_error, the
# measured values kept), so that no manual rescan measures these images
# later. The guard also covers ERRORs raised after the factory's own
# monitoring block, which applies the same rule to its field before
# measuring and writes run_error rows itself when it refuses.
if [ -n "$MONITORING_POSITIONS_FILE" ] && [ -s transient_report/monitoring_raw_measurements.txt ];then
 MONITORING_RAW_ABS=$(readlink -f transient_report/monitoring_raw_measurements.txt)
 if [ "$RUN_VERDICT" = "ok" ];then
  # The cloud check rewrites the status of measurements from
  # cloud-affected frames to 'cloudy'; it always exits 0 and leaves the
  # raw file untouched on any trouble, so it can never block the ingest
  python3 "$UNMW_SCRIPT_DIR_FOR_MONITORING/monitoring_update.py" --frame-quality "$MONITORING_RAW_ABS" "$PWD" >> "$IMAGE_DATA_ROOT/monitoring_update.log" 2>&1
  # A nonzero exit: the measurements could not be recorded, or a source's
  # published files could not be rebuilt (e.g. an unreadable
  # publication_filters.txt) - the details are in monitoring_update.log
  if python3 "$UNMW_SCRIPT_DIR_FOR_MONITORING/monitoring_update.py" --ingest "$MONITORING_RAW_ABS" >> "$IMAGE_DATA_ROOT/monitoring_update.log" 2>&1 ;then
   echo "Source monitoring: ingest completed for $MONITORING_RAW_ABS" | tee -a "$AUTOPROCESS_LOG"
  else
   echo "Source monitoring: ingest of $MONITORING_RAW_ABS finished with problems - see $IMAGE_DATA_ROOT/monitoring_update.log" | tee -a "$AUTOPROCESS_LOG"
  fi
 else
  echo "Source monitoring: recording $MONITORING_RAW_ABS as rejected (run_error), NOT publishing it - the transient search run was rejected ($RUN_VERDICT): $RUN_VERDICT_REASON" | tee -a "$AUTOPROCESS_LOG"
  echo "monitoring: $(date '+%Y-%m-%d %H:%M:%S') --ingest-rejected: $MONITORING_RAW_ABS - the transient search run was rejected ($RUN_VERDICT): $RUN_VERDICT_REASON" >> "$IMAGE_DATA_ROOT/monitoring_update.log"
  if ! python3 "$UNMW_SCRIPT_DIR_FOR_MONITORING/monitoring_update.py" --ingest-rejected "$MONITORING_RAW_ABS" >> "$IMAGE_DATA_ROOT/monitoring_update.log" 2>&1 ;then
   echo "Source monitoring: recording $MONITORING_RAW_ABS as rejected finished with problems - see $IMAGE_DATA_ROOT/monitoring_update.log" | tee -a "$AUTOPROCESS_LOG"
  fi
 fi
fi
# The verdict of a successful run, now that its monitoring measurements are in
# the ledgers (a rejected run's verdict was recorded right after the factory)
if [ "$RUN_VERDICT" = "ok" ];then
 record_transient_search_verdict "$RUN_VERDICT" "$RUN_VERDICT_REASON"
fi
# Only now is the final report available, including errors raised after
# the faint pass. Apply the same additional checks as combine_reports.sh
# before allowing a spacecraft search. This is separate from the verdict
# used by source monitoring. --finish also cleans up on rejected uploads.
if [ -n "${UNMW_SPACECRAFT_RUN:-}" ];then
 SPACECRAFT_VERDICT="$RUN_VERDICT"
 if [ "$RUN_VERDICT" = "ok" ] && ! (
  source "$UNMW_SCRIPT_DIR/report_helpers.sh" || exit 1
  report=transient_report/index.html
  [ -s "$report" ] && [ -r "$report" ] || exit 1
  if nmw_report_too_large "$report" ;then exit 1; fi
  grep --quiet 'Processing fields' "$report" && grep --quiet 'Processing complete!' "$report" &&
   ! grep --quiet 'ERROR' "$report" && nmw_summary_candidates_allowed "$report"
 ) >> "$UNMW_SPACECRAFT_LOG" 2>&1 ;then
  SPACECRAFT_VERDICT=error
  echo "$VAST_RESULTS_DIR_FILENAME spacecraft search skipped (report failed summary checks)" >> "$UNMW_SPACECRAFT_LOG"
 fi
 if ! "$UNMW_SPACECRAFT_PYTHON" "$UNMW_SPACECRAFT_HOOK" --finish "$SPACECRAFT_VERDICT" >> "$UNMW_SPACECRAFT_LOG" 2>&1 ;then
  echo "Warning: spacecraft measurement or ingest failed, see the private measurement log" | tee -a "$AUTOPROCESS_LOG"
 fi
 unset UNMW_SPACECRAFT_HOOK UNMW_SPACECRAFT_RUN UNMW_SPACECRAFT_LOG
fi
##
UNIXSEC_STOP=$(date +%s)
############################################################################
#
cd ..
# Delete the input archive for security reasons, no matter $SCRIPT_EXIT_CODE
if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
 if [ -n "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE" ];then
  if [ -d "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE" ];then
   if [ ! -f "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE/DO_NOT_DELETE_THIS_DIR" ];then
    # NOTE that results_url.txt should not be deleted with the folder containing it by autoprocess.sh
    # before upload.py gets a chance to read it!
    sleep 3
    #
    # $ABSOLUTE_PATH_TO_ZIP_ARCHIVE is the DIRECTORY containing the archive
    # (dirname of the input). rm -rf of it is only safe for the disposable
    # per-upload web_upload_* dir that upload.py creates and relies on
    # disappearing. For a manual run (e.g. ./autoprocess.sh ~/Downloads/x.zip)
    # that directory is the user's own - NEVER delete anything: leave both the
    # directory and the input archive file untouched.
    case "$(basename "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE")" in
     web_upload_*)
      rm -rf "$ABSOLUTE_PATH_TO_ZIP_ARCHIVE" 2>&1 | tee -a "$AUTOPROCESS_LOG"
      ;;
     *)
      echo "Not a web_upload_* directory (manual run) - keeping the input data untouched at $ABSOLUTE_PATH_TO_ZIP_ARCHIVE" | tee -a "$AUTOPROCESS_LOG"
      ;;
    esac
   fi
  fi
 fi
fi # if [ $INPUT_DIR_NOT_ZIP_ARCHIVE -eq 0 ];then
#
# We want to remove the VaST working directory no matter the exit code
echo "Cleaning up" | tee -a "$AUTOPROCESS_LOG"
if [ -n "$VAST_WORKING_DIR_FILENAME" ];then
 if [ -d "$VAST_WORKING_DIR_FILENAME" ];then
  if [ ! -f "$VAST_WORKING_DIR_FILENAME/DO_NOT_DELETE_THIS_DIR" ];then
   rm -rf "$VAST_WORKING_DIR_FILENAME" 2>&1 | tee -a "$AUTOPROCESS_LOG"
  fi
 fi
fi
############################################################################

PROCESSING_TIME=$(echo "$UNIXSEC_STOP $UNIXSEC_START" | awk '{printf "%6.2f", ($1-$2)/60 }')
PROCESSING_TIME_WAITLOAD=$(echo "$UNIXSEC_STOP_WAITLOAD $UNIXSEC_START_WAITLOAD" | awk '{printf "%6.2f", ($1-$2)/60 }')
PROCESSING_TIME_UNPACK=$(echo "$UNIXSEC_START $UNIXSEC_STOP_WAITLOAD" | awk '{printf "%6.2f", ($1-$2)/60 }')
PROCESSING_TIME_TOTAL=$(echo "$UNIXSEC_STOP $UNIXSEC_START_TOTAL" | awk '{printf "%6.2f", ($1-$2)/60 }')
DATETIME=$(LANG=C date --utc)
# The closed-roof alert decision gets its own paragraph; without one the record is unchanged
ROOF_CLOSED_ALERT_MSG_PARAGRAPH=""
if [ -n "$ROOF_CLOSED_ALERT_DECISION" ];then
 ROOF_CLOSED_ALERT_MSG_PARAGRAPH="
$ROOF_CLOSED_ALERT_DECISION
"
fi

# report end of work
echo "Reporting the end of work"  | tee -a "$AUTOPROCESS_LOG"
MSG="The script $0 has finished work on $DATETIME at $PWD with the following parameters:
IMAGE_DATA_ROOT=$IMAGE_DATA_ROOT
DATA_PROCESSING_ROOT=$DATA_PROCESSING_ROOT
VAST_REFERENCE_COPY=$VAST_REFERENCE_COPY
INPUT_ZIP_ARCHIVE=$INPUT_ZIP_ARCHIVE
VAST_WORKING_DIR_FILENAME=$VAST_WORKING_DIR_FILENAME
PATH_TO_ZIP_ARCHIVE=$PATH_TO_ZIP_ARCHIVE
ABSOLUTE_PATH_TO_ZIP_ARCHIVE=$ABSOLUTE_PATH_TO_ZIP_ARCHIVE

Full path to VaST: $DATA_PROCESSING_ROOT/$VAST_WORKING_DIR_FILENAME

The processing time was:
$PROCESSING_TIME_TOTAL min  -- Total
$PROCESSING_TIME min  -- VaST
$PROCESSING_TIME_WAITLOAD min  -- wait due to high server load
$PROCESSING_TIME_UNPACK min  -- unpack data and prepare VaST

The script exit code is $SCRIPT_EXIT_CODE
$ROOF_CLOSED_ALERT_MSG_PARAGRAPH
$CPU_TEMERATURE_AT_THE_END_OF_THE_RUN_STRING

The results should appear at $URL_OF_DATA_PROCESSING_ROOT/$VAST_RESULTS_DIR_FILENAME/
"
echo "
$MSG

" | tee -a "$AUTOPROCESS_LOG"

echo "########################### $(date +'%Y-%m-%d %H:%M:%S %Z') ###########################
$MSG" >> autoprocess.txt

