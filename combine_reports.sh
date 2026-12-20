#!/usr/bin/env bash

# You probably want to add this script to /etc/crontab
#*/8     *       *       *       *       www-data        /dataX/cgi-bin/unmw/combine_reports.sh &> /dev/null

# shellcheck disable=SC2086,SC2181,SC2002,SC2162,SC2012,SC2009,SC2126,SC1091

# Not a CGI entry point: this runs from cron (see the crontab line above).
# The .htaccess deny rules are ignored unless the vhost sets AllowOverride,
# so this guard is the authoritative protection.
if [ -n "${GATEWAY_INTERFACE:-}" ] || [ -n "${REQUEST_METHOD:-}" ]; then
    printf 'Content-Type: text/plain\n\nERROR: this script must not be run as CGI\n'
    exit 1
fi

##################################################################
# Debug mode: enable with --debug, -d flag or DEBUG=1 environment variable
# Example: ./combine_reports.sh --debug
# Example: DEBUG=1 ./combine_reports.sh
COMBINE_REPORTS_DEBUG="${DEBUG:-0}"
for arg in "$@"; do
 case "$arg" in
  --debug|-d)
   COMBINE_REPORTS_DEBUG=1
   ;;
 esac
done

##################################################################
# helper functions

# Debug logging function - only prints when debug mode is enabled
debug_log() {
 if [ "$COMBINE_REPORTS_DEBUG" = "1" ]; then
  echo "[DEBUG] $*"
 fi
}

##################################################################

## The old way to check if multiple copies of this script are running
##### This does not work for all systems! On some N_RUN is 3 #####
# Check that no other instances of the script are running
N_RUN=$(ps ax | grep combine_reports.sh | grep -v grep | grep bash | grep -c combine_reports.sh)
# This is conter-intuitive but the use of the construct N_RUN=`` will create a second copy of "bash ./combine_reports.sh" in the ps output
# So one running copy of the script corresponds to N_RUN=2
#if [ $N_RUN -gt 2 ];then
if [ $N_RUN -gt 3 ];then
 debug_log "Another instance is running (N_RUN=$N_RUN), exiting"
 exit 0
fi

##################################################################
# change to the work directory
SCRIPTDIR=$(dirname "$(readlink -f "$0")")
cd "$SCRIPTDIR" || exit 1
source "$SCRIPTDIR/report_helpers.sh" || exit 1
# Check the flag that local_config.sh was already sourced
if [ -z "$UNMW_LOCAL_CONFIG_SOURCED" ];then
 # source the local settings file if it exist
 # it may countain curl e-mail and data processing directory settings
 if [ -s local_config.sh ];then
  source local_config.sh
 fi
fi
#####
# Silly fix for one local problem
if [ "$HOSTNAME" == "ariel.astro.illinois.edu" ] && [ "$USER" = "kirill" ] ;then
 source /home/kirill/.bashrc
fi
#####
# uploads/ is the default location for the processing data (both images and results)
if [ -d "uploads" ];then
 cd "uploads" || exit 1
fi
# DATA_PROCESSING_ROOT may be exported in local_config.sh
# if it is set properly - go there
if [ -n "$DATA_PROCESSING_ROOT" ];then
 if [ -d "$DATA_PROCESSING_ROOT" ];then
  cd "$DATA_PROCESSING_ROOT" || exit 1
 fi
fi
#
# URL_OF_DATA_PROCESSING_ROOT specifies where the data processing root is accessible online
# URL_OF_DATA_PROCESSING_ROOT may be exported in local_config.sh
if [ -z "$URL_OF_DATA_PROCESSING_ROOT" ];then
 # if it is not set, go with the default value
 URL_OF_DATA_PROCESSING_ROOT="http://vast.sai.msu.ru/unmw/uploads"
fi

# How many candidates a single-field report may contain and still be included in
# the combined report. A field over the limit is dropped from the combined report
# COMPLETELY - it is not truncated - so these limits should be set generously.
# All four may be exported in local_config.sh to tune a particular host.
#
# Raised from 20/100/60/9 in 2026-09 together with the more sensitive
# NMW-TexasTech detection settings (SExtractor DETECT_THRESH 2.0 and
# MIN_SNR_TRANSIENT_DETECTION 4.5) that roughly double the number of candidates
# on a crowded field. Measured on 600 production fields (2026-09-08..10): five
# fields were dropped with the old limits, twelve would be with doubled counts,
# five again with these values.
#
# The number of candidates with no identification allowed in one field.
# This is the strictest of the three gates - it applies no matter how few
# candidates the field has in total.
if [ -z "$MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST" ];then
 MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST=40
fi
# The total number of candidates allowed in one field when most of them are
# already identified (known variable stars, asteroids etc.)
# Raised from 200 to 400 in 2026-11, together with the same limit in VaST's
# transient_factory_test31.sh. On the night of 2026-11-03 CDS VizieR was down and
# the ESA Gaia archive failed intermittently, so the Gaia known-star check found
# nothing in many runs: crowded Milky Way fields reported up to 222 candidates,
# almost all of them known variable stars, which the filtered list hides anyway
# (Vul-01 8 unidentified of 222, Cyg-08 5 of 217), and these two were dropped
# from the combined list. In the 338 NMW-TexasTech summary pages of
# 2025-12..2026-11 (58969 field reports) no other field with at most 19
# unidentified candidates had more than 200 candidates; the fields with more
# candidates and more unidentified ones are still caught by the limits on
# unidentified candidates. The outage raised the unidentified counts only to
# 13 at most, so those limits stay.
if [ -z "$MAX_CANDIDATES_FOR_COMBINED_LIST_IF_MOST_ARE_KNOWN" ];then
 MAX_CANDIDATES_FOR_COMBINED_LIST_IF_MOST_ARE_KNOWN=400
fi
# The total number of candidates allowed in one field otherwise
if [ -z "$MAX_CANDIDATES_FOR_COMBINED_LIST_DEFAULT" ];then
 MAX_CANDIDATES_FOR_COMBINED_LIST_DEFAULT=120
fi
# Number of unidentified candidates up to which the higher total limit applies.
# Keep this in step with MAX_UNIDENTIFIED_CANDIDATES_FOR_RELAXED_LIMIT in VaST's
# util/transients/transient_factory_test31.sh
if [ -z "$MAX_UNIDENTIFIED_CANDIDATES_FOR_RELAXED_LIMIT" ];then
 MAX_UNIDENTIFIED_CANDIDATES_FOR_RELAXED_LIMIT=19
fi

# The high-priority fields: crowded Galactic Center region fields where a real
# transient is most likely to hide among the many known variable stars. They are
# always included in the combined report, however many candidates they have.
# The same list drives two things on the VaST side (HIGH_PRIORITY_FIELDS in
# util/transients/transient_factory_test31.sh): the same lifting of the
# candidate-number limits, and an extra, more sensitive SExtractor pass.
# Exporting HIGH_PRIORITY_FIELDS from local_config.sh sets it for both scripts -
# autoprocess.sh sources local_config.sh before running the VaST factory, and
# this script sources it above. The built-in default below must stay in step
# with the one in the VaST script for standalone runs.
# Field names are matched EXACTLY - no patterns, no substrings.
if [ -z "$HIGH_PRIORITY_FIELDS" ];then
 HIGH_PRIORITY_FIELDS="Sco6 Oph-08-Q1b1x1 Oph-08-Q2b1x1 Sco-04-Q1b1x1 Sco-04-Q2b1x1 Sgr-04-Q1b1x1 Sgr-04-Q2b1x1 242"
fi

function is_high_priority_field {
 # Check if the field name provided as the first argument is one of the
 # high-priority fields listed in HIGH_PRIORITY_FIELDS above.
 # Returns 0 (true) if it is, 1 (false) otherwise.
 local field_to_check
 local known_high_priority_field

 field_to_check="$1"

 if [ -z "$field_to_check" ];then
  return 1
 fi

 for known_high_priority_field in $HIGH_PRIORITY_FIELDS ;do
  if [ "$field_to_check" = "$known_high_priority_field" ];then
   return 0
  fi
 done

 return 1
}

# Low disk space alerts. All the cameras share the disk, so they are about the
# whole server, not about one camera.
#  - The warning: when the free space is below its soft limit
#    (WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB), VaST writes a line like
#     WARNING: server tau is low on disk space, only 79.3 GB free at .
#    into the processing log of the field. The summary page shows it in the
#    Comments column, and post_disk_space_warning_to_slack posts it to
#    SLACK_WEBHOOK_URL_TEAM at most once per hour.
#  - Processing stopped - disk full: below the hard limit
#    (WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB, or when btrfs metadata is exhausted)
#    upload.py3 refuses every new upload, so no run starts and nothing reaches
#    the processing logs. Each run of this script asks upload.py3 itself
#    ('upload.py3 --check-disk-space': the same check, limits and message)
#    whether it would refuse an upload now, and report_disk_full reports the
#    changes on the summary page (a row that describes no field) and on Slack:
#    DISK FULL when uploads start being refused, and RESOLVED only when the
#    check finds no problem at all (exit status 0: the free space at or above
#    the soft limit and no btrfs warning or error). Uploads are accepted again
#    as soon as the free space is at or above the hard limit (and btrfs has no
#    error), but a disk just above the hard limit is full again within minutes
#    (a night of uploads takes about 200 GB; on 2026-12-20 the disk went from
#    4.9 to 5.4 GB free in 3 minutes and that used to be announced as
#    resolved), so that is only recorded, silently, as 'reopened'. A disk that
#    is full again after the check had said 'accepted' for an hour or more gets
#    a new DISK FULL; within the hour it is the same episode, the free space
#    wobbling around the hard limit. The summary page and Slack each keep, in
#    their own state file, whether a disk full episode is open: 'full' or
#    'reopened' (with the time it was recorded), or 'resolved'. RESOLVED is
#    reported once per episode.
# The state files below, in DATA_PROCESSING_ROOT, keep the time of the last
# warning post and the disk full state of each channel. They are replaced
# through a temporary file, so a write that fails on a full disk leaves the
# previous state in place. A report is recorded before it is made and not
# made when it cannot be recorded, so a full disk cannot turn it into a report
# every run; a report that fails is taken back, so the next run tries again
# if the condition is still there.
DISK_SPACE_SLACK_ALERT_STATE_FILE="disk_space_slack_alert.state"
DISK_FULL_SLACK_ALERT_STATE_FILE="disk_full_slack_alert.state"
DISK_FULL_SUMMARY_ROW_STATE_FILE="disk_full_summary_row.state"
DISK_SPACE_SLACK_ALERT_TRIED=""

function valid_unix_time {
 # Prints $1 if it is a unix time (1 to 12 decimal digits, no leading zero),
 # nothing otherwise: a malformed time counts as none
 case "$1" in
  ""|0*|*[!0-9]*|?????????????*)
   ;;
  *)
   printf '%s' "$1"
   ;;
 esac
}

function hourly_slot_is_due {
 # Succeeds if the unix time in the state file $1 is an hour or more ago, or if
 # there is none; a time in the future (the clock was wrong) does not count
 local now
 local last
 now=$(date +%s)
 last=$(valid_unix_time "$(head -n1 "$1" 2>/dev/null | awk '{print $1}')")
 if [ -n "$last" ] && [ "$last" -le "$now" ] && [ $((now - last)) -lt 3600 ];then
  return 1
 fi
 return 0
}

function write_state_line {
 # Replace the state file $1 with the line $2, through a temporary file next
 # to it: a write that fails (on a full disk) leaves the previous state in
 # place. Fails, and says so in the cron log, if the state was not replaced.
 local state_file="$1"
 local new_file="$1.new"
 # A directory in place of the state file would swallow the new file
 if [ ! -d "$state_file" ] && printf '%s\n' "$2" 2>/dev/null > "$new_file" && mv -f "$new_file" "$state_file" 2>/dev/null ;then
  return 0
 fi
 rm -f "$new_file" 2>/dev/null
 echo "Low disk space alerts: cannot record '$2' in $state_file"
 return 1
}

function plain_text {
 # $1 without HTML tags and with & < > escaped, for HTML and for Slack mrkdwn
 printf '%s' "$1" | sed -e 's/<[^>]*>//g' -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

function record_then_report {
 # Write the line $2 into the state file $1, then make the report: run the
 # command $3 and its arguments. If the report fails, the state file gets its
 # previous line back (or is removed), so the next run tries again. Nothing is
 # reported if the state cannot be recorded.
 local state_file="$1"
 local new_state="$2"
 local previous
 shift 2
 previous=$(head -n1 "$state_file" 2>/dev/null)
 if ! write_state_line "$state_file" "$new_state" ;then
  echo "Low disk space alerts: not reported now"
  return 0
 fi
 if "$@" ;then
  return 0
 fi
 if [ -n "$previous" ];then
  write_state_line "$state_file" "$previous"
 else
  rm -f "$state_file"
 fi
 return 0
}

function post_to_slack {
 # POST the text $1 to SLACK_WEBHOOK_URL_TEAM; succeeds if Slack answered 'ok'.
 # $2 names the alert in the line printed for the cron log. That line never
 # contains the webhook URL: it is a secret, and the cron log may be web-visible.
 local response
 local curl_exit_code
 response=$(curl --silent --show-error --max-time 30 -X POST -H 'Content-type: application/json' \
      --data "$(printf '%s' "$1" | python3 -c 'import json,sys; print(json.dumps({"text": sys.stdin.read()}))')" \
      "$SLACK_WEBHOOK_URL_TEAM" 2>&1)
 curl_exit_code=$?
 if [ $curl_exit_code -eq 0 ] && [ "$response" = "ok" ];then
  echo "$2 Slack alert: sent"
  return 0
 fi
 response="${response//"$SLACK_WEBHOOK_URL_TEAM"/(webhook URL)}"
 response=$(printf '%s' "$response" | tr -c 'A-Za-z0-9 ._:,;()/=+-' ' ' | tr -s ' ' | cut -c1-200)
 echo "$2 Slack alert: NOT delivered (curl exit code $curl_exit_code, Slack response: ${response:-none}) - it will be tried again"
 return 1
}

function post_disk_space_warning_to_slack {
 # $1 - the disk space WARNING line, as shown on the summary page.
 # One try per run: when Slack is down, the many warnings of a run must not
 # each wait for curl to give up.
 if [ -z "$SLACK_WEBHOOK_URL_TEAM" ] || [ -n "$DISK_SPACE_SLACK_ALERT_TRIED" ];then
  return 0
 fi
 DISK_SPACE_SLACK_ALERT_TRIED="yes"
 if hourly_slot_is_due "$DISK_SPACE_SLACK_ALERT_STATE_FILE" ;then
  record_then_report "$DISK_SPACE_SLACK_ALERT_STATE_FILE" "$(date +%s)" post_to_slack ":warning: $(plain_text "$1")
Processing log: $URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_PROCESSING_SUMMARY_HTML_NAME" "Low disk space"
 fi
}

function disk_full_next_step {
 # What the summary page or Slack, whose disk full state the state file $1
 # keeps (full, reopened or resolved, and the unix time it was recorded),
 # needs now ($3, unix time) that the disk check says $2: full (uploads
 # refused), reopened (accepted, but the free space is below the soft limit or
 # btrfs warns) or resolved (no problem). Prints 'report' (a change to report:
 # full or resolved), 'record' (only remember the new state: reopened, or full
 # again within the hour) or nothing.
 local line
 local last
 local since
 local now="$3"
 line=$(head -n1 "$1" 2>/dev/null)
 last=$(printf '%s\n' "$line" | awk '{print $1}')
 since=$(valid_unix_time "$(printf '%s\n' "$line" | awk '{print $2}')")
 case "$2:$last" in
  full:full|reopened:reopened|reopened:resolved|reopened:|resolved:resolved|resolved:)
   ;;
  full:reopened)
   # Full again after uploads were accepted for an hour or more: news. A time
   # in the future (the clock was wrong) or none counts as long ago.
   if [ -z "$since" ] || [ "$since" -gt "$now" ] || [ $((now - since)) -ge 3600 ];then
    echo "report"
   else
    echo "record"
   fi
   ;;
  full:*)
   echo "report"
   ;;
  reopened:full)
   echo "record"
   ;;
  resolved:full|resolved:reopened)
   echo "report"
   ;;
 esac
}

function disk_full_report_or_record {
 # $1 - state file (see disk_full_next_step), $2 - the new state: full,
 # reopened or resolved, $3 - now (unix time); the rest: the report to make.
 # A state that cannot be recorded leaves the previous one in place, so the
 # next run decides again.
 local state_file="$1"
 local new_state="$2"
 local now="$3"
 shift 3
 case "$(disk_full_next_step "$state_file" "$new_state" "$now")" in
  report)
   record_then_report "$state_file" "$new_state $now" "$@"
   ;;
  record)
   write_state_line "$state_file" "$new_state $now"
   ;;
 esac
 return 0
}

function add_summary_row_not_about_a_field {
 # Add a row that describes no field to the summary page
 # OUTPUT_PROCESSING_SUMMARY_HTML_NAME, started if there is none yet:
 # $1 - the status cell, $2 - the comment. Fails if the row was not written.
 local coordinate_headers
 local n
 local blank_coordinate_cells=""
 if [ ! -f "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME" ];then
  make_summary_page_head
 fi
 # One empty cell per coordinate column of this page: an earlier header may
 # list Altitude first or omit one or both
 mapfile -t coordinate_headers < <(grep -m 1 -oE '<th>(Azimuth|Altitude)\(&deg;\)</th>' "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME" 2>/dev/null)
 for (( n = 0; n < ${#coordinate_headers[@]}; n++ )) ;do
  blank_coordinate_cells+="<td></td>"
 done
 # LOG LINE: not about a field (the disk is full, or the disk space issue is resolved)
 echo "<tr><td>&mdash;</td><td>$(date -u '+%d.%m.%Y %H:%M:%S')</td><td>&mdash;</td><td>&nbsp;&nbsp;&mdash;&nbsp;&nbsp;</td><td>$1</td><td></td><td></td>$blank_coordinate_cells<td></td><td></td><td></td><td>$2</td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
}

function report_disk_full {
 # Processing stopped - disk full, and resolved (see the comment above
 # DISK_SPACE_SLACK_ALERT_STATE_FILE); run once, before the camera loop
 local check_output
 local check_exit_code
 local message
 local new_state
 local status_cell
 local comment
 local slack_text
 local slack_name
 local now
 # Without the upload CGI and its uploads directory there is nothing to refuse
 if [ ! -f "$SCRIPTDIR/upload.py3" ] || [ ! -d "$SCRIPTDIR/uploads" ];then
  return 0
 fi
 check_output=$(cd "$SCRIPTDIR" && python3 -B upload.py3 --check-disk-space "$(readlink -f uploads)" 2>/dev/null)
 check_exit_code=$?
 now=$(date +%s)
 message="${check_output%%$'\n'*}"
 case "$check_exit_code:$message" in
  "2:ERROR: "*"out of disk space"*)
   new_state="full"
   ;;
  "1:WARNING: "*)
   # Uploads are accepted, but the disk is still low: not resolved
   new_state="reopened"
   ;;
  "0:"?*)
   new_state="resolved"
   ;;
  *)
   echo "WARNING: the disk full check 'upload.py3 --check-disk-space' failed (exit code $check_exit_code)"
   return 0
   ;;
 esac
 # The summary page of this half-night, named as in the camera loop below
 DAY=$(date +%Y%m%d)
 HOUR=$(date +%H)
 EVENING_OR_MORNING="evening"
 if [ $HOUR -lt 17 ];then
  EVENING_OR_MORNING="morning"
 fi
 OUTPUT_PROCESSING_SUMMARY_HTML_NAME="${DAY}_${EVENING_OR_MORNING}_summary.html"
 if [ "$new_state" = "full" ];then
  message=$(plain_text "$message")
  status_cell="<span class='status-error'>DISK FULL</span>"
  comment="Processing stopped - disk full: $message - new uploads are refused; resolved only when the low disk space warning is gone too"
  slack_text=":rotating_light: *Processing stopped - disk full*: $message - new uploads are refused. Free disk space: this is resolved only when the low disk space warning is gone too."
  slack_name="Disk full"
 elif [ "$new_state" = "resolved" ];then
  # The check prints no level word when there is enough space
  message=$(plain_text "INFO: $message")
  status_cell="<span class='status-ok'>RESOLVED</span>"
  comment="Disk space issue resolved: $message - new uploads are accepted"
  slack_text=":white_check_mark: *Disk space issue resolved*: $message - new uploads are accepted."
  slack_name="Disk space resolved"
 fi
 # Reopened is only ever recorded, never reported: no row and no message
 disk_full_report_or_record "$DISK_FULL_SUMMARY_ROW_STATE_FILE" "$new_state" "$now" add_summary_row_not_about_a_field "$status_cell" "$comment"
 if [ -n "$SLACK_WEBHOOK_URL_TEAM" ];then
  disk_full_report_or_record "$DISK_FULL_SLACK_ALERT_STATE_FILE" "$new_state" "$now" post_to_slack "$slack_text
Processing log: $URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_PROCESSING_SUMMARY_HTML_NAME" "$slack_name"
 fi
}

function make_summary_page_head {
 # Start the summary page OUTPUT_PROCESSING_SUMMARY_HTML_NAME (the page head
 # and the table header) and list it in index.html
 # make head, including the LOG LINE
 echo "<!DOCTYPE html>
<html>
<head>
<meta name='viewport' content='width=device-width, initial-scale=1.0'>

<script type='text/javascript'>
(function() {
    var savedTheme = localStorage.getItem('pageTheme');
    if (savedTheme === 'dark-theme') {
        document.write('<style>body{background-color:#121212;color:#d0d0d0;}</style>');
    } else {
        document.write('<style>body{background-color:#ffffff;color:#000000;}</style>');
    }
})();
</script>

<style>
  body {
    font-family: monospace;
    font-size: 12px;
    margin: 8px;
  }

  body.light-theme {
    background-color: #ffffff;
    color: #000000;
  }

  body.light-theme a { color: #0000ee; }
  body.light-theme a:visited { color: #551a8b; }

  body.dark-theme {
    background-color: #121212;
    color: #d0d0d0;
  }

  body.dark-theme a { color: #7aa2f7; }
  body.dark-theme a:visited { color: #5c7fa3; }

  body.dark-theme th {
    color: #ffffff;
  }

  .main th, .main td {
    text-align: center;
  }

  .status-ok { color: #00cc00; }
  body.dark-theme .status-ok { color: #66ff66; }

  .status-error { color: #FF0033; }

  .field-name { color: teal; }
  body.dark-theme .field-name { color: #4db8b8; }

  .disk-warning { color: red; }
  body.dark-theme .disk-warning { color: #ff6666; }

  .floating-btn {
    position: fixed;
    top: 5vh;
    background-color: #007bff;
    color: white;
    border: none;
    border-radius: 5px;
    padding: 10px 20px;
    font-size: 16px;
    cursor: pointer;
    z-index: 1000;
    box-shadow: 0 4px 8px rgba(0, 0, 0, 0.2);
  }

  .floating-btn:hover { background-color: #0056b3; }

  #theme-btn {
    right: 20px;
    top: 5vh;
  }

  body.dark-theme .floating-btn {
    background-color: #2d6cdf;
    color: #ffffff;
  }

  body.dark-theme .floating-btn:hover {
    background-color: #1f56b5;
  }
</style>

<script type='text/javascript'>
function toggleTheme() {
    var body = document.body;
    var themeButton = document.getElementById(\"theme-btn\");

    if (body.classList.contains(\"dark-theme\")) {
        body.classList.remove(\"dark-theme\");
        body.classList.add(\"light-theme\");
        themeButton.textContent = \"Dark theme\";
        localStorage.setItem(\"pageTheme\", \"light-theme\");
    } else {
        body.classList.remove(\"light-theme\");
        body.classList.add(\"dark-theme\");
        themeButton.textContent = \"Light theme\";
        localStorage.setItem(\"pageTheme\", \"dark-theme\");
    }
}

document.addEventListener(\"DOMContentLoaded\", function() {
    var savedTheme = localStorage.getItem(\"pageTheme\");
    var themeButton = document.getElementById(\"theme-btn\");

    if (savedTheme === \"dark-theme\") {
        document.body.classList.add(\"dark-theme\");
        themeButton.textContent = \"Light theme\";
    } else {
        document.body.classList.add(\"light-theme\");
        themeButton.textContent = \"Dark theme\";
    }
});
</script>

</head>
<body>
<button id='theme-btn' class='floating-btn' onclick='toggleTheme()'>Dark theme</button>

<table align='center' width='100%' border='0' class='main'>
<tr><th>Camera</th><th>Obs.Time(UTC)</th><th>Field</th><th>Preview</th><th>Status</th><th>Log</th><th>Pointing.Offset(&deg;)</th><th>Azimuth(&deg;)</th><th>Altitude(&deg;)</th><th>mag.lim.</th><th>FWHM(pix)</th><th>Candidates(new/total)</th><th>Comments</th></tr>" > "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
#<tr><th>Camera</th><th>Obs.Time(UTC)</th><th>Field</th><th>&nbsp;&nbsp;&mdash;&nbsp;&nbsp;</th><th>Status</th><th>Log</th><th>Pointing.Offset(&deg;)</th><th>mag.lim.</th><th>Candidates(new/total)</th><th>Comments</th></tr>" > "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"

 # Add this summary file to the list
 SUMMARY_FILE_NAME_FOR_THE_TABLE=$(basename $OUTPUT_PROCESSING_SUMMARY_HTML_NAME .html)
 SUMMARY_FILE_NAME_FOR_THE_TABLE="${SUMMARY_FILE_NAME_FOR_THE_TABLE//_/ }"
 echo "<tr><td><span class='summary-link'><a href='$OUTPUT_PROCESSING_SUMMARY_HTML_NAME' target='_blank'>$SUMMARY_FILE_NAME_FOR_THE_TABLE</a></span></td></tr>" >> index.html
}

# This script creates a lock file at $DATA_PROCESSING_ROOT/combine_reports.lock and writes its own process ID into that file.
# If another instance of the script runs, it checks the lock file, and if it exists,
# it sends a null signal (kill -0) to the PID contained in the file.
# If the process is still running, kill -0 will succeed and the script will exit, otherwise,
# it will assume that the process is no longer running and will continue execution.

# create a lockfile in the DATA_PROCESSING_ROOT
LOCKFILE="combine_reports.lock"
if [ -e "${LOCKFILE}" ] && kill -0 "$(cat "${LOCKFILE}")"; then
 echo "Already running."
 exit
fi
# Make sure the lockfile is removed when we exit and when we receive a signal
#trap "rm -f ${LOCKFILE}; exit" INT TERM EXIT
trap 'rm -f "${LOCKFILE}"; exit' INT TERM EXIT
echo $$ > "${LOCKFILE}"

# Processing stopped - disk full: the summary page row and the Slack alert
report_disk_full

# loop through the cameras
# (roof_closed_report_camera in roof_closed_alert.sh has the same list - keep the two in step)
for CAMERA in Stas STL-11000M TICA_TESS ED80__Black TTUQ1b1x1 TTUQ2b1x1 ;do

debug_log "========== Processing CAMERA=$CAMERA =========="

DAY=$(date +%Y%m%d)
HOUR=$(date +%H)
EVENING_OR_MORNING="evening"
if [ $HOUR -lt 17 ];then
 EVENING_OR_MORNING="morning"
fi
OUTPUT_COMBINED_HTML_NAME="${DAY}_${EVENING_OR_MORNING}_${CAMERA}.html"
OUTPUT_FILTERED_HTML_NAME="${DAY}_${EVENING_OR_MORNING}_${CAMERA}_filtered.html"
OUTPUT_PROCESSING_SUMMARY_HTML_NAME="${DAY}_${EVENING_OR_MORNING}_summary.html"

######################################################### 12 hours
INPUT_LIST_OF_RESULT_DIRS=$(find . -maxdepth 1 -type d -mmin -720 -name "results*$CAMERA*")

#echo "DEBUG: $INPUT_LIST_OF_RESULT_DIRS"

if [ -z "$INPUT_LIST_OF_RESULT_DIRS" ];then
 # nothing to process, continue to the next camera
 debug_log "CAMERA=$CAMERA: no result directories found matching 'results*$CAMERA*' in last 720 min, skipping"
 continue
fi

# a silly attempt to make sure files are sorted in time and only completed files are listed
LIST_OF_FILES=""
for INPUT_DIR in $INPUT_LIST_OF_RESULT_DIRS ;do
 # check that this report does not look like a test - we don't want them in the ombined list
 if [[ "$INPUT_DIR" == *"_test"* ]]; then
  debug_log "CAMERA=$CAMERA: skipping test directory $INPUT_DIR"
  continue
 fi
 # check that this report has not apeared in a combined report before
 # combine_reports.log may not exist or be empty if this is the first-ever run of combine_reports.sh
 if [ -s combine_reports.log ];then
  grep --quiet "$INPUT_DIR/index.html" combine_reports.log
  if [ $? -eq 0 ];then
   debug_log "CAMERA=$CAMERA: $INPUT_DIR already in combine_reports.log, skipping"
   continue
  fi
 fi
 #if [ -f $INPUT_DIR/index.html.combine_reports_lock ];then
 # continue
 #fi
 LIST_OF_FILES="$LIST_OF_FILES $INPUT_DIR/index.html"
done

#echo "DEBUG000 #$LIST_OF_FILES#"

if [ -z "$LIST_OF_FILES" ];then
 # nothing to process, continue to the next camera
 debug_log "CAMERA=$CAMERA: no new files to process (all filtered out or already processed), skipping"
 continue
fi

SORTED_LIST_OF_FILES=$(ls -tr $LIST_OF_FILES)

INPUT_LIST_OF_RESULT_DIRS=""
for FILE in $SORTED_LIST_OF_FILES ;do
 grep --quiet 'Processing complete!' "$FILE"
 if [ $? -ne 0 ];then
  debug_log "CAMERA=$CAMERA: $FILE not complete (missing 'Processing complete!'), skipping"
  continue
 fi
 #
 INPUT_LIST_OF_RESULT_DIRS="$INPUT_LIST_OF_RESULT_DIRS "$(dirname "$FILE")
done

#echo "DEBUG--- INPUT_LIST_OF_RESULT_DIRS #$INPUT_LIST_OF_RESULT_DIRS#"

if [ -z "$INPUT_LIST_OF_RESULT_DIRS" ];then
 # nothing is completed yet, continue to the next camera
 debug_log "CAMERA=$CAMERA: no completed reports found, skipping"
 continue
fi

debug_log "CAMERA=$CAMERA: processing directories: $INPUT_LIST_OF_RESULT_DIRS"

if [ ! -f "$OUTPUT_COMBINED_HTML_NAME" ];then
 # make head
 debug_log "CAMERA=$CAMERA: creating new combined file $OUTPUT_COMBINED_HTML_NAME"
 for INPUT_DIR in $INPUT_LIST_OF_RESULT_DIRS ;do

  if [ ! -d "$INPUT_DIR" ];then
   echo "ERROR: there is no directory $INPUT_DIR"
   debug_log "CAMERA=$CAMERA: directory $INPUT_DIR does not exist, skipping"
   continue
  fi

  if [ ! -f "$INPUT_DIR/index.html" ];then
   echo "ERROR: there is no file $INPUT_DIR/index.html"
   debug_log "CAMERA=$CAMERA: file $INPUT_DIR/index.html does not exist, skipping"
   continue
  fi

  # The combined HTML page should have the same HEAD as an individual field results page, so we just copy its head
  # and -A2 is for the floating buttons (Invert + Dark theme)
  grep --max-count=1 -B10000 '<BODY>' -A2 "$INPUT_DIR/index.html" > "$OUTPUT_COMBINED_HTML_NAME" && break
 
 done

 ################ 
 if [ ! -f index.html ];then
  # make head
  echo "<!DOCTYPE html>
<HTML>
<HEAD>
<meta name='viewport' content='width=device-width, initial-scale=1.0'>

<script type='text/javascript'>
(function() {
    var savedTheme = localStorage.getItem('pageTheme');
    if (savedTheme === 'dark-theme') {
        document.write('<style>body{background-color:#121212;color:#d0d0d0;}</style>');
    } else {
        document.write('<style>body{background-color:#ffffff;color:#000000;}</style>');
    }
})();
</script>

<style>
  body {
    font-family: monospace;
    font-size: 14px;
    margin: 8px;
  }

  body.light-theme {
    background-color: #ffffff;
    color: #000000;
  }

  body.light-theme a { color: #0000ee; }
  body.light-theme a:visited { color: #551a8b; }

  body.dark-theme {
    background-color: #121212;
    color: #d0d0d0;
  }

  body.dark-theme a { color: #7aa2f7; }
  body.dark-theme a:visited { color: #5c7fa3; }

  .summary-link { color: teal; }
  body.dark-theme .summary-link { color: #4db8b8; }

  .floating-btn {
    position: fixed;
    top: 5vh;
    background-color: #007bff;
    color: white;
    border: none;
    border-radius: 5px;
    padding: 10px 20px;
    font-size: 16px;
    cursor: pointer;
    z-index: 1000;
    box-shadow: 0 4px 8px rgba(0, 0, 0, 0.2);
  }

  .floating-btn:hover { background-color: #0056b3; }

  #theme-btn {
    right: 20px;
    top: 5vh;
  }

  body.dark-theme .floating-btn {
    background-color: #2d6cdf;
    color: #ffffff;
  }

  body.dark-theme .floating-btn:hover {
    background-color: #1f56b5;
  }
</style>

<script type='text/javascript'>
function toggleTheme() {
    var body = document.body;
    var themeButton = document.getElementById('theme-btn');

    if (body.classList.contains('dark-theme')) {
        body.classList.remove('dark-theme');
        body.classList.add('light-theme');
        themeButton.textContent = 'Dark theme';
        localStorage.setItem('pageTheme', 'light-theme');
    } else {
        body.classList.remove('light-theme');
        body.classList.add('dark-theme');
        themeButton.textContent = 'Light theme';
        localStorage.setItem('pageTheme', 'dark-theme');
    }
}

document.addEventListener('DOMContentLoaded', function() {
    var savedTheme = localStorage.getItem('pageTheme');
    var themeButton = document.getElementById('theme-btn');

    if (savedTheme === 'dark-theme') {
        document.body.classList.add('dark-theme');
        themeButton.textContent = 'Light theme';
    } else {
        document.body.classList.add('light-theme');
        themeButton.textContent = 'Dark theme';
    }
});
</script>

</HEAD>
<BODY>
<button id='theme-btn' class='floating-btn' onclick='toggleTheme()'>Dark theme</button>

<table align='center' width='50%' border='0' class='main'>" > index.html
   if [ -s 'results_comets.txt' ];then
    echo "<tr><td>Summary of comet detections: <a href='results_comets.txt' target='_blank'>results_comets.txt</a></td></tr>" >> index.html
    echo "<tr><td></td></tr>" >> index.html
   fi
 fi
 # Add this summary file to the list
 OUTPUT_COMBINED_HTML_NAME_FOR_THE_TABLE=$(basename $OUTPUT_COMBINED_HTML_NAME .html)
 OUTPUT_COMBINED_HTML_NAME_FOR_THE_TABLE="${OUTPUT_COMBINED_HTML_NAME_FOR_THE_TABLE//_/ }"
 echo "<tr><td><a href='$OUTPUT_COMBINED_HTML_NAME' target='_blank'>$OUTPUT_COMBINED_HTML_NAME_FOR_THE_TABLE</a></td></tr>" >> index.html
 #
 OUTPUT_FILTERED_HTML_NAME_FOR_THE_TABLE=$(basename $OUTPUT_FILTERED_HTML_NAME .html)
 OUTPUT_FILTERED_HTML_NAME_FOR_THE_TABLE="${OUTPUT_FILTERED_HTML_NAME_FOR_THE_TABLE//_/ }"
 echo "<tr><td><a href='$OUTPUT_FILTERED_HTML_NAME' target='_blank'>$OUTPUT_FILTERED_HTML_NAME_FOR_THE_TABLE</a></td></tr>" >> index.html
 ################
  
 # report that we are writing a new file 
 HOST=$(hostname)
 HOST="@$HOST"
 NAME="$USER$HOST"
 #DATETIME=$(LANG=C date --utc)
 SCRIPTNAME=$(basename $0)
 # Yes, I'm being silly
 # Generate a wish-you-well string
 MONTECARLO=$(( RANDOM % 20 ))
 if [ $MONTECARLO -gt 18 ]; then
  WISHWELLSTRING="Have fun observing!"
 elif [ $MONTECARLO -gt 17 ]; then
  WISHWELLSTRING="Watch the Skies!"
 elif [ $MONTECARLO -gt 16 ]; then
  WISHWELLSTRING="Happy observing!"
 elif [ $MONTECARLO -gt 15 ]; then
  WISHWELLSTRING="Clear Skies!"
 elif [ $MONTECARLO -gt 14 ]; then
  WISHWELLSTRING="Enjoy observing!"
 elif [ $MONTECARLO -gt 13 ]; then
  WISHWELLSTRING="Have fun!"
 elif [ $MONTECARLO -gt 12 ]; then
  WISHWELLSTRING="Good luck searching for a Nova!"
 elif [ $MONTECARLO -gt 11 ]; then
  WISHWELLSTRING="Nova or never!"
 elif [ $MONTECARLO -gt 10 ]; then
  WISHWELLSTRING="Don't miss a Nova!"
 elif [ $MONTECARLO -gt 9 ]; then
  WISHWELLSTRING="Catch those cosmic fireworks!"
 elif [ $MONTECARLO -gt 8 ]; then
  WISHWELLSTRING="The stars are calling!"
 elif [ $MONTECARLO -gt 7 ]; then
  WISHWELLSTRING="Happy hunting in the Milky Way!"
 elif [ $MONTECARLO -gt 6 ]; then
  WISHWELLSTRING="May your nights be filled with novae!"
 elif [ $MONTECARLO -gt 5 ]; then
  WISHWELLSTRING="Onward to transient treasure!"
 elif [ $MONTECARLO -gt 4 ]; then
  WISHWELLSTRING="Keep your eyes on the skies!"
 elif [ $MONTECARLO -gt 3 ]; then
  WISHWELLSTRING="Nova seekers unite!"
 elif [ $MONTECARLO -gt 2 ]; then
  WISHWELLSTRING="May the novae be with you!"
 elif [ $MONTECARLO -gt 1 ]; then
  WISHWELLSTRING="Good luck with the hunt!"
 else
  WISHWELLSTRING="Watch for the next cosmic surprise!"
 fi
 #
 MSG="Creating a new combined list of candidates at 
$URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_COMBINED_HTML_NAME

The filtered version of that list (no known variables and asteroids) is at
$URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_FILTERED_HTML_NAME

The corresponding processing summary page: 
$URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_PROCESSING_SUMMARY_HTML_NAME

Processing logs for the individual fields:
$URL_OF_DATA_PROCESSING_ROOT/autoprocess.txt

$WISHWELLSTRING
$SCRIPTNAME $HOST
"
 if [ -n "$CURL_USERNAME_URL_TO_EMAIL_TEAM" ];then
  curl --silent $CURL_USERNAME_URL_TO_EMAIL_TEAM --data-urlencode "name=[NMW combined list] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
 fi
 # Slack notification to the team channel. Slack has no separate subject field,
 # so the e-mail subject is folded into the message text as a prefix line.
 # python3 builds the JSON payload so the multi-line body is escaped correctly.
 if [ -n "$SLACK_WEBHOOK_URL_TEAM" ];then
#  SLACK_TEXT="[NMW combined list] $NAME running $SCRIPTNAME
#$MSG"
  SLACK_TEXT="New *candidates* list from *$CAMERA*: $URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_FILTERED_HTML_NAME
Processing log: $URL_OF_DATA_PROCESSING_ROOT/$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
  curl --silent -X POST -H 'Content-type: application/json' \
       --data "$(printf '%s' "$SLACK_TEXT" | python3 -c 'import json,sys; print(json.dumps({"text": sys.stdin.read()}))')" \
       "$SLACK_WEBHOOK_URL_TEAM"
 fi
fi

# Summary file
if [ ! -f "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME" ];then
 make_summary_page_head
fi

# Use the page's column order when appending rows after a mid-night update.
# Earlier headers may list Altitude first or omit one or both coordinates.
mapfile -t SUMMARY_COORDINATE_HEADERS < <(grep -m 1 -oE '<th>(Azimuth|Altitude)\(&deg;\)</th>' "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME")

# make body
for INPUT_DIR in $INPUT_LIST_OF_RESULT_DIRS ;do
 debug_log "CAMERA=$CAMERA: processing $INPUT_DIR"

 if [ ! -d "$INPUT_DIR" ];then
  echo "ERROR: there is no directory $INPUT_DIR"
  debug_log "CAMERA=$CAMERA: directory $INPUT_DIR does not exist, skipping"
  continue
 fi

 if [ ! -f "$INPUT_DIR/index.html" ];then
  echo "ERROR: there is no file $INPUT_DIR/index.html"
  debug_log "CAMERA=$CAMERA: file $INPUT_DIR/index.html does not exist, skipping"
  continue
 fi

 # check file size before doing any grep
 command -v stat &>/dev/null
 if [ $? -eq 0 ];then
  INPUT_HTML_FILE_SIZE_BYTES=$(stat --format="%s" "$INPUT_DIR/index.html")
  INPUT_HTML_FILE_SIZE_MB=$(echo "$INPUT_HTML_FILE_SIZE_BYTES" | awk '{printf "%.0f",$1/(1024*1024)}')
  #TEST=$(echo "$INPUT_HTML_FILE_SIZE_MB>100" | bc -ql)
  #if [ $TEST -eq 1 ];then
  if echo "$INPUT_HTML_FILE_SIZE_MB" | awk '{ exit ($1 > 100 ? 0 : 1) }'; then
   # too large file error
   HOST=$(hostname)
   HOST="@$HOST"
   NAME="$USER$HOST"
   #DATETIME=$(LANG=C date --utc)
   SCRIPTNAME=$(basename $0)
   MSG="The individual-field report at $URL_OF_DATA_PROCESSING_ROOT/$INPUT_DIR/index.html
is too large -- $INPUT_HTML_FILE_SIZE_MB MB. This is very-very wrong! It is being
skipped and left out of the combined list $OUTPUT_COMBINED_HTML_NAME.

Reports on the individual fields may be found at $URL_OF_DATA_PROCESSING_ROOT/autoprocess.txt"
   if [ -n "$CURL_USERNAME_URL_TO_EMAIL_KIRX" ];then
    curl --silent $CURL_USERNAME_URL_TO_EMAIL_KIRX --data-urlencode "name=[NMW ERROR: large HTML file] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
   fi
   # Mark this dir as processed and skip it, rather than exit 1: exiting here
   # aborted the whole cron cycle (all remaining dirs and cameras) AND never
   # recorded the dir, so the same oversized report was rediscovered and
   # re-emailed on every run (~8 min) until it aged out of the scan window.
   # 'continue' keeps the huge file out of the combined list while letting the
   # rest of the run proceed; do NOT drop the lockfile - the run continues.
   echo "$INPUT_DIR/index.html" >> combine_reports.log
   continue
  fi
 fi

 grep --max-count=1 --quiet 'Processing complete!' "$INPUT_DIR/index.html"
 if [ $? -ne 0 ];then
  echo "ERROR: incomplete report in $INPUT_DIR/index.html"
  debug_log "CAMERA=$CAMERA: $INPUT_DIR/index.html incomplete (no 'Processing complete!'), skipping"
  continue
 fi

 debug_log "CAMERA=$CAMERA: adding $INPUT_DIR to combined report"
 FIELD=$(grep 'Processing fields' "$INPUT_DIR/index.html" | sed 's:Processing:processing:g' | sed 's:processing fields::g' | sed 's:<br>::g' | awk '{print $1}')
 
 # Count how many candidates are listed in HTML file (and are to be inserted in the combined report)
 NUMBER_OF_CANDIDATE_TRANSIENTS=$(grep 'script' "$INPUT_DIR/index.html" | grep -c 'printCandidateNameWithAbsLink')
 # Because we use 'grep -c' NUMBER_OF_CANDIDATE_TRANSIENTS will always be set to a number, possibly 0
 
 # See how many unidentified candidates are there (there shouldn't be too many real ones per field)
 NUMBER_OF_UNIDENTIFIED_CANDIDATES=$(grep 'Found' "$INPUT_DIR/index.html" | grep 'unidentified candidates (excluding asteroids, hot pixels and known' | awk '{printf "%d", $2}') 
 # if NUMBER_OF_UNIDENTIFIED_CANDIDATES is not set, set it to a special value to signify we might have a problem parsing the output file
 if [ -z "$NUMBER_OF_UNIDENTIFIED_CANDIDATES" ];then
  NUMBER_OF_UNIDENTIFIED_CANDIDATES="99999"
 fi
 
 # Always include the high-priority crowded Galactic Center region fields
 IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD="no"
 if is_high_priority_field "$FIELD" ;then
  IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD="yes"
 fi
 # Use a higher total candidate limit if most candidates are already identified
 if [ $NUMBER_OF_UNIDENTIFIED_CANDIDATES -le $MAX_UNIDENTIFIED_CANDIDATES_FOR_RELAXED_LIMIT ];then
  MAX_CANDIDATES_FOR_COMBINED_LIST=$MAX_CANDIDATES_FOR_COMBINED_LIST_IF_MOST_ARE_KNOWN
 else
  MAX_CANDIDATES_FOR_COMBINED_LIST=$MAX_CANDIDATES_FOR_COMBINED_LIST_DEFAULT
 fi
 if { [ $NUMBER_OF_CANDIDATE_TRANSIENTS -lt $MAX_CANDIDATES_FOR_COMBINED_LIST ] && [ $NUMBER_OF_UNIDENTIFIED_CANDIDATES -lt $MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST ]; } || [ "$IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD" = "yes" ]; then
  # Copy the body of the individual-field report - everything between the
  # 'Processing fields' and 'Processing complete!' markers - into the combined
  # report. This used to be done with 'grep -A100000 | grep -B100000', which
  # silently produced an EMPTY result if the report body was longer than the
  # 100000-line window (about 530 candidates at the measured 189 lines per
  # candidate) while still marking the field OK on the summary page. awk has no
  # such window, and the emptiness check below turns a failed extraction into a
  # visible ERROR instead of a green row with no candidates.
  # The second sed rewrites the "$FIELD field processing log" self-link emitted by
  # VaST's make_report_in_HTML.sh (href='./') so that on the combined page each
  # candidate links back to the originating field's results directory rather than
  # the directory holding the combined HTML. Matched on the class marker by contract.
  COMBINED_REPORT_BODY_TMP="combine_reports_body_$$.tmp"
  awk '/Processing fields/{combined_report_body=1} combined_report_body{print} /Processing complete!/{if(combined_report_body) exit}' "$INPUT_DIR/index.html" | grep -v -e 'Processing fields' -e 'Processing complete' | sed "s:src=\":src=\"$INPUT_DIR/:g" | sed "s:class='field-processing-log-link' href='\./':class='field-processing-log-link' href='$INPUT_DIR/':g" > "$COMBINED_REPORT_BODY_TMP"
  # An EMPTY extraction is NORMAL and must not be reported as a failure: about half
  # of all fields find no candidates at all, and then 'Processing complete!' follows
  # 'Processing fields' immediately with nothing in between. Test that the MARKERS
  # are present instead of testing the size of the output. (With the awk extractor
  # above there is no line window to overrun, so a missing marker is the only way
  # the extraction can genuinely fail.)
  if grep --quiet 'Processing fields' "$INPUT_DIR/index.html" && grep --quiet 'Processing complete!' "$INPUT_DIR/index.html" ;then
   cat "$COMBINED_REPORT_BODY_TMP" >> "$OUTPUT_COMBINED_HTML_NAME"
   INCLUDE_REPORT_IN_COMBINED_LIST="OK"
  else
   echo "ERROR: cannot extract the report body from $INPUT_DIR/index.html"
   HOST=$(hostname)
   HOST="@$HOST"
   NAME="$USER$HOST"
   SCRIPTNAME=$(basename $0)
   MSG="Cannot extract the report body from $URL_OF_DATA_PROCESSING_ROOT/$INPUT_DIR/index.html
-- the 'Processing fields' and 'Processing complete!' markers were not both found.
The field is left out of the combined list $OUTPUT_COMBINED_HTML_NAME."
   if [ -n "$CURL_USERNAME_URL_TO_EMAIL_KIRX" ];then
    curl --silent $CURL_USERNAME_URL_TO_EMAIL_KIRX --data-urlencode "name=[NMW ERROR: cannot extract report body] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
   fi
   INCLUDE_REPORT_IN_COMBINED_LIST="ERROR"
  fi
  rm -f "$COMBINED_REPORT_BODY_TMP"
 elif [ "$NUMBER_OF_UNIDENTIFIED_CANDIDATES" = "99999" ];then
  echo "ERROR: parsing $INPUT_DIR/index.html"
  HOST=$(hostname)
  HOST="@$HOST"
  NAME="$USER$HOST"
  SCRIPTNAME=$(basename $0)
  MSG="ERROR parsing candidates list in $URL_OF_DATA_PROCESSING_ROOT/$INPUT_DIR/
-- the 'Found N unidentified candidates ...' line could not be found in index.html.
The field is left out of the combined list $OUTPUT_COMBINED_HTML_NAME."
  # A field dropped from the combined report is invisible apart from a red row on
  # the summary page, so tell the operator about it.
  if [ -n "$CURL_USERNAME_URL_TO_EMAIL_KIRX" ];then
   curl --silent $CURL_USERNAME_URL_TO_EMAIL_KIRX --data-urlencode "name=[NMW ERROR: cannot parse candidates list] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
  fi
  INCLUDE_REPORT_IN_COMBINED_LIST="ERROR"
 else
  echo "ERROR: too many candidates in $INPUT_DIR/index.html"
  HOST=$(hostname)
  HOST="@$HOST"
  NAME="$USER$HOST"
  SCRIPTNAME=$(basename $0)
  MSG="Too many candidates ($NUMBER_OF_UNIDENTIFIED_CANDIDATES with no ID, $NUMBER_OF_CANDIDATE_TRANSIENTS total) in $URL_OF_DATA_PROCESSING_ROOT/$INPUT_DIR/
The limits are $MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST unidentified and $MAX_CANDIDATES_FOR_COMBINED_LIST total candidates.
The field is left out of the combined list $OUTPUT_COMBINED_HTML_NAME COMPLETELY -- none of
its candidates appear there. Please have a look at the individual-field report."
  # A field dropped from the combined report is invisible apart from a red row on
  # the summary page, so tell the operator about it.
  if [ -n "$CURL_USERNAME_URL_TO_EMAIL_KIRX" ];then
   curl --silent $CURL_USERNAME_URL_TO_EMAIL_KIRX --data-urlencode "name=[NMW ERROR: too many candidates] $NAME running $SCRIPTNAME" --data-urlencode "message=$MSG" --data-urlencode 'submit=submit'
  fi
  INCLUDE_REPORT_IN_COMBINED_LIST="ERROR"
 fi
 echo "$INPUT_DIR/index.html" >> combine_reports.log
 
 # Summary file
 # remove .000 seconds and UTC
 LAST_IMAGE_DATE=$(grep 'Last  image' "$INPUT_DIR/index.html" | head -n1 | awk '{print $4" "$5}' | sed 's/\.000/ /g' | sed 's/UTC/ /g')
 # sed is for the case Record 39: "TIMESYS = 'UTC     '           / Default time system" status=0 to avoid 'UTC
 TIMESYS_OF_LAST_IMAGE_DATE=$(grep 'time system' "$INPUT_DIR/index.html" | head -n1 | awk '{print $5}' | sed "s:'::g")
 LAST_IMAGE_DATE="$LAST_IMAGE_DATE $TIMESYS_OF_LAST_IMAGE_DATE"
 IMAGE_CENTER_OFFSET_FROM_REF_IMAGE=$(grep 'Angular distance between the image centers' "$INPUT_DIR/index.html" | awk 'BEGIN{max=-1} {if($7+0 > max) max=$7} END{if (max == -1) print "ERROR"; else printf "%.4f", max}')
 MAG_LIMIT=$(grep 'All-image limiting magnitude estimate' "$INPUT_DIR/index.html" | tail -n1 | awk '{print $5}')
 # Extract maximum FWHM from new (second epoch) images
 FWHM_PIX=$(nmw_second_epoch_fwhm "$INPUT_DIR/index.html")
 # The lowest altitude of the new (second epoch) images, blank when their FITS headers carry none
 MIN_ALTITUDE_DEG=$(nmw_second_epoch_min_altitude "$INPUT_DIR/index.html")
 # The azimuth of that image from its FITS header, blank when the report carries none
 AZIMUTH_DEG=$(nmw_second_epoch_azimuth "$INPUT_DIR/index.html")
 COORDINATE_CELLS=""
 BLANK_COORDINATE_CELLS=""
 for COORDINATE_HEADER in "${SUMMARY_COORDINATE_HEADERS[@]}" ;do
  case "$COORDINATE_HEADER" in
   '<th>Azimuth(&deg;)</th>') COORDINATE_CELLS+="<td>$AZIMUTH_DEG</td>" ;;
   '<th>Altitude(&deg;)</th>') COORDINATE_CELLS+="<td>$MIN_ALTITUDE_DEG</td>" ;;
  esac
  BLANK_COORDINATE_CELLS+="<td></td>"
 done
 # remove "UTC" as we have it in the table header
 # LOG LINE: the universal start
 #echo -n "<tr><td>$CAMERA</td><td>${LAST_IMAGE_DATE/ UTC/}</td><td><font color='teal'> $FIELD </font></td><td>&nbsp;&nbsp;&mdash;&nbsp;&nbsp;</td>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
 echo -n "<tr><td>$CAMERA</td><td>${LAST_IMAGE_DATE/ UTC/}</td><td><span class='field-name'> $FIELD </span></td>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
 # Image preview or mdash
 if [ -f "$INPUT_DIR/small_field_preview.png" ];then
  echo -n "<td><a href='$INPUT_DIR/index.html#small_field_preview_log_section' target='_blank'><img src=\"$INPUT_DIR/small_field_preview.png\"></a></td>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
 else
  echo -n "<td>&nbsp;&nbsp;&mdash;&nbsp;&nbsp;</td>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
 fi
 # Status
 if [ "$INCLUDE_REPORT_IN_COMBINED_LIST" != "OK" ];then
  # LOG LINE: too many candidates to exclude in the combined report error
  echo "<td><span class='status-error'>ERROR</span></td><td><a href='$INPUT_DIR/' target='_blank'>log</a></td><td>$IMAGE_CENTER_OFFSET_FROM_REF_IMAGE</td>$COORDINATE_CELLS<td>$MAG_LIMIT</td><td>$FWHM_PIX</td><td>$NUMBER_OF_UNIDENTIFIED_CANDIDATES/$NUMBER_OF_CANDIDATE_TRANSIENTS</td><td>too many candidates ($NUMBER_OF_UNIDENTIFIED_CANDIDATES with no ID, $NUMBER_OF_CANDIDATE_TRANSIENTS total) to include in the combined list ($(basename $0))</td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
 else
  # Match a line carrying both the ERROR word and either phrasing of the
  # stuck-camera message ('IMAGE PROCESSING ERROR (stuck camera ...)' in the
  # processing log banner, 'ERROR the camera is stuck ...' in the filtering
  # log), both of which are embedded in index.html.
  grep 'ERROR' "$INPUT_DIR/index.html" | grep --quiet -e 'stuck camera' -e 'camera is stuck'
  if [ $? -eq 0 ];then
   FIELD=$(grep 'Processing fields' "$INPUT_DIR/index.html" | sed 's:Processing:processing:g' | sed 's:<br>::g' | awk '{print $1}')
   # LOG LINE: suck camera error
   echo "<td><span class='status-error'>CAMERA STUCK</span></td><td><a href='$INPUT_DIR/' target='_blank'>log</a></td><td></td>$BLANK_COORDINATE_CELLS<td></td><td></td><td></td><td></td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
  elif grep 'ERROR' "$INPUT_DIR/index.html" | grep --quiet 'OBSERVATORY ROOF CLOSED' ;then
   # VaST's closed-roof check: the latest new image shows no stars and no sky
   # light (autoprocess.sh sends the Slack alert for it)
   # LOG LINE: closed observatory roof
   echo "<td><span class='status-error'>ROOF CLOSED</span></td><td><a href='$INPUT_DIR/' target='_blank'>log</a></td><td></td>$BLANK_COORDINATE_CELLS<td></td><td></td><td></td><td>no stars and no sky light on the latest new image - is the observatory roof closed?</td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
  else
   ### Check for all other errors
   grep --quiet 'ERROR' "$INPUT_DIR/index.html"
   if [ $? -eq 0 ] ;then
    ERROR_MSG=$(grep --max-count=1 'ERROR' "$INPUT_DIR/index.html")
    # LOG LINE: generic error
    echo "<td><span class='status-error'>ERROR</span></td><td><a href='$INPUT_DIR/' target='_blank'>log</a></td><td>$IMAGE_CENTER_OFFSET_FROM_REF_IMAGE</td>$COORDINATE_CELLS<td></td><td>$FWHM_PIX</td><td>$NUMBER_OF_UNIDENTIFIED_CANDIDATES/$NUMBER_OF_CANDIDATE_TRANSIENTS</td><td>$ERROR_MSG</td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
   else
    DISK_SPACE_WARNING_MSG=$(grep 'WARNING' "$INPUT_DIR/index.html" | grep 'low on disk space' | tail -n1)
    WARNING_MSG=$(grep 'WARNING' "$INPUT_DIR/index.html" | grep -v 'replace_file_with_symlink_if_filename_contains_white_spaces' | tail -n1)
    if [ -n "$DISK_SPACE_WARNING_MSG" ];then
     WARNING_MSG="<span class='disk-warning'>$DISK_SPACE_WARNING_MSG</span>"
     post_disk_space_warning_to_slack "$DISK_SPACE_WARNING_MSG"
    elif [ -z "$WARNING_MSG" ];then
     # Special check for corrupted index.html: 'Processing complete!' is there but not 'List of TOCP transients'
     if ! grep --quiet -e 'List of TOCP transients' -e 'Truncated list of TOCP transients' "$INPUT_DIR/index.html" ;then
      WARNING_MSG="WARNING: corrupted log file $WARNING_MSG"
      # maybe do something about it, like check the disk space?
     fi
    fi
    #
    #if [ -z "$WARNING_MSG" ];then
    # WARNING_MSG=$(grep 'CPU temperature' "$INPUT_DIR/index.html" | tail -n1)
    #fi
    # LOG LINE: everything fine
    echo "<td><span class='status-ok'>OK</span></td><td><a href='$INPUT_DIR/' target='_blank'>log</a></td><td>$IMAGE_CENTER_OFFSET_FROM_REF_IMAGE</td>$COORDINATE_CELLS<td>$MAG_LIMIT</td><td>$FWHM_PIX</td><td>$NUMBER_OF_UNIDENTIFIED_CANDIDATES/$NUMBER_OF_CANDIDATE_TRANSIENTS</td><td>$WARNING_MSG</td></tr>" >> "$OUTPUT_PROCESSING_SUMMARY_HTML_NAME"
    ####
   fi # grep --quiet 'ERROR' "$INPUT_DIR/index.html"
  fi # 'camera is stuck'
 fi # if [ "$INCLUDE_REPORT_IN_COMBINED_LIST" != "OK" ];then
 #
 
done

# Try regenerating the filtered report every time
if [ -s "$OUTPUT_COMBINED_HTML_NAME" ];then
 {
  "$SCRIPTDIR"/filter_report.py "$OUTPUT_COMBINED_HTML_NAME" || echo "ERROR runnig filter_report.py!"
 } &
fi

# update results_comets.txt - do the update if we saw a comet that night with this camera
grep --quiet 'comets.txt' "$OUTPUT_COMBINED_HTML_NAME"
if [ $? -eq 0 ];then
 "$SCRIPTDIR"/combine_results_comets.sh &
fi

# wait for the child processes to complete
wait

debug_log "CAMERA=$CAMERA: done processing"

done # for CAMERA in Stas Nazar ;do

debug_log "All cameras processed, exiting"
rm -f "${LOCKFILE}"
