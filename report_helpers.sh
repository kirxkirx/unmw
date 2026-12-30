#!/usr/bin/env bash
# Pure report helpers, shared by the report generator and its regression tests.
if [ -n "${GATEWAY_INTERFACE:-}" ] || [ -n "${REQUEST_METHOD:-}" ]; then
 printf 'Content-Type: text/plain\n\nERROR: this script must not be run as CGI\n'
 exit 1
fi

nmw_second_epoch_fwhm() {
 local report="$1" first second
 first=$(grep 'SECOND_EPOCH__FIRST_IMAGE=' "$report" | head -n1 | sed 's|.*/||' | sed 's/<.*//')
 second=$(grep 'SECOND_EPOCH__SECOND_IMAGE=' "$report" | head -n1 | sed 's|.*/||' | sed 's/<.*//')
 # Only numeric first fields: do not mistake a star-elongation message for FWHM.
 {
  [ -n "$first" ] && grep "pix.*$first" "$report" | awk '$1 ~ /^[0-9.]+$/ {print $1}'
  [ -n "$second" ] && grep "pix.*$second" "$report" | awk '$1 ~ /^[0-9.]+$/ {print $1}'
 } | sort -rn | head -n1
}

nmw_second_epoch_min_altitude() {
 # The lowest altitude of the second-epoch images in degrees, to one decimal
 # place, from the 'Field altitude during imaging: NN.N deg' lines the VaST
 # transient factory writes for images whose FITS header records the altitude
 # (CENTALT or OBJCTALT). Empty when the report has no such line, so the
 # summary column stays blank for cameras whose headers carry no altitude.
 local report="$1"
 grep 'Field altitude during imaging:' "$report" | awk '{for (i = 2; i <= NF; i++) if ($i == "deg" && $(i-1) ~ /^[-+]?[0-9]+\.?[0-9]*$/) {print $(i-1); break}}' | sort -n | head -n1 | awk '{printf "%.1f", $1}'
}

nmw_second_epoch_azimuth() {
 # The azimuth in degrees (from North through East), to one decimal place, of
 # the second-epoch image whose altitude the Altitude column shows - the one
 # with the lowest altitude - so that the two columns describe the same image.
 # Prefer VaST's 'Field azimuth during imaging:' line. For older reports,
 # fall back to the FITS header dump of the same image: CENTAZ (written by
 # N.I.N.A. and Sequence Generator Pro) or OBJCTAZ (MaxIm DL, SGP, ACP), as a
 # number or as a sexagesimal 'D M S' string - the same keyword families and
 # value forms as the altitude. The header reaches the report through the log
 # of the dark frame subtraction, util/ccd/ms: 'Exploring image header: <path>'
 # and then one 'Record N: "<header card>" status=0' line per card, once for
 # each of the two second-epoch images. Empty when the report has no usable
 # azimuth card - no dark frame subtraction in this run (no dark frames
 # configured, or the images were calibrated by an earlier run), or no
 # azimuth keyword in the header. Never pair the lowest altitude with another
 # image's azimuth. Without altitude lines use the first available azimuth.
 local report="$1"
 awk '
# The value of a FITS card: the text after the "=" value indicator in column
# 9, without the quotes of a string value and without the comment after "/".
function card_value(card,  value, quote_position) {
 if (substr(card, 9, 1) != "=") return ""
 value = substr(card, 10)
 sub(/^[ \t]+/, "", value)
 if (substr(value, 1, 1) == "\047") {
  value = substr(value, 2)
  quote_position = index(value, "\047")
  if (quote_position > 0) value = substr(value, 1, quote_position - 1)
 } else {
  sub(/\/.*$/, "", value)
 }
 sub(/^[ \t]+/, "", value)
 sub(/[ \t]+$/, "", value)
 return value
}
# Decimal degrees from a number (FITS allows a D exponent) or from a
# sexagesimal "D M S" or "D:M:S" string; "" when the value is neither.
function to_degrees(value,  n_parts, parts, i, sign, degrees) {
 if (value ~ /^[-+]?([0-9]+\.?[0-9]*|\.[0-9]+)([eEdD][-+]?[0-9]+)?$/) {
  sub(/[dD]/, "e", value)
  return value + 0
 }
 gsub(/:/, " ", value)
 n_parts = split(value, parts, /[ \t]+/)
 if (n_parts < 2 || n_parts > 3) return ""
 for (i = 1; i <= n_parts; i++) {
  if (parts[i] !~ /^[-+]?([0-9]+\.?[0-9]*|\.[0-9]+)$/) return ""
 }
 for (i = 2; i <= n_parts; i++) {
  if (parts[i] + 0 < 0 || parts[i] + 0 >= 60) return ""
 }
 sign = (parts[1] ~ /^-/) ? -1 : 1
 degrees = parts[1]
 sub(/^[-+]/, "", degrees)
 degrees = degrees + parts[2] / 60.0
 if (n_parts == 3) degrees = degrees + parts[3] / 3600.0
 return sign * degrees
}
function usable_azimuth(value) {
 return (value != "" && value >= 0.0 && value <= 360.0) ? value : ""
}
/Exploring image header: / {
 image = $0
 sub(/.*Exploring image header: /, "", image)
 sub(/<.*$/, "", image)
 sub(/[ \t]+$/, "", image)
 sub(/.*\//, "", image)
 next
}
/^Record [0-9]+: "/ {
 if (image == "") next
 card = $0
 sub(/^Record [0-9]+: "/, "", card)
 sub(/" status=.*$/, "", card)
 keyword = substr(card, 1, 8)
 if (keyword != "CENTAZ  " && keyword != "OBJCTAZ ") next
 if (!(image in listed)) { listed[image] = 1; images[++n_images] = image }
 if (keyword == "CENTAZ  " && !(image in centaz)) centaz[image] = usable_azimuth(to_degrees(card_value(card)))
 if (keyword == "OBJCTAZ " && !(image in objctaz)) objctaz[image] = usable_azimuth(to_degrees(card_value(card)))
 next
}
/Field altitude during imaging: / {
 line = $0
 gsub(/<[^>]*>/, "", line)
 sub(/[ \t]+$/, "", line)
 n_fields = split(line, fields, /[ \t]+/)
 name = fields[n_fields]
 sub(/.*\//, "", name)
 for (i = 2; i <= NF; i++) {
  if ($i == "deg" && $(i-1) ~ /^[-+]?[0-9]+\.?[0-9]*$/) {
   if (lowest_image == "" || $(i-1) + 0 < lowest_altitude) {
    lowest_image = name
    lowest_altitude = $(i-1) + 0
   }
   break
  }
 }
}
/Field azimuth during imaging: / {
 line = $0
 gsub(/<[^>]*>/, "", line)
 sub(/[ \t]+$/, "", line)
 n_fields = split(line, fields, /[ \t]+/)
 name = fields[n_fields]
 sub(/.*\//, "", name)
 for (i = 2; i <= n_fields; i++) {
  if (fields[i] == "deg") {
   value = usable_azimuth(to_degrees(fields[i-1]))
   if (value != "" && !(name in direct)) {
    direct[name] = value
    if (!(name in listed)) { listed[name] = 1; images[++n_images] = name }
   }
   break
  }
 }
}
END {
 if (lowest_image != "") {
  if (lowest_image in direct) chosen = direct[lowest_image]
  else if (centaz[lowest_image] != "") chosen = centaz[lowest_image]
  else chosen = objctaz[lowest_image]
  if (chosen != "") printf "%.1f", chosen
  exit
 }
 for (k = 1; k <= n_images; k++) {
  image = images[k]
  if (image in direct) chosen = direct[image]
  else chosen = (centaz[image] != "") ? centaz[image] : objctaz[image]
  if (chosen != "") {
   printf "%.1f", chosen
   exit
  }
 }
}' "$report"
}

# The upload worker and the nightly summary must agree even when the report
# contains no literal ERROR but the field is omitted from the combined list.
nmw_report_too_large() {
 local bytes
 bytes=$(stat --format="%s" "$1") || return 1
 INPUT_HTML_FILE_SIZE_MB=$(echo "$bytes" | awk '{printf "%.0f",$1/(1024*1024)}')
 [ "$INPUT_HTML_FILE_SIZE_MB" -gt 100 ]
}

function is_high_priority_field {
 # Check if the field name provided as the first argument is one of the
 # high-priority fields listed in HIGH_PRIORITY_FIELDS.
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

# Set FIELD, both candidate counts and the applicable limits for the
# summary row and return success if this report passes the candidate limits.
nmw_summary_candidates_allowed() {
 local report="$1"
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
 # combine_reports.sh sources it before calling this helper. The built-in default below must stay in step
 # with the one in the VaST script for standalone runs.
 # Field names are matched EXACTLY - no patterns, no substrings.
 if [ -z "$HIGH_PRIORITY_FIELDS" ];then
  HIGH_PRIORITY_FIELDS="Sco6 Oph-08-Q1b1x1 Oph-08-Q2b1x1 Sco-04-Q1b1x1 Sco-04-Q2b1x1 Sgr-04-Q1b1x1 Sgr-04-Q2b1x1 242"
 fi

 FIELD=$(grep 'Processing fields' "$report" | sed 's:Processing:processing:g' | sed 's:processing fields::g' | sed 's:<br>::g' | awk '{print $1}')

 # Count how many candidates are listed in HTML file (and are to be inserted in the combined report)
 NUMBER_OF_CANDIDATE_TRANSIENTS=$(grep 'script' "$report" | grep -c 'printCandidateNameWithAbsLink')
 # Because we use 'grep -c' NUMBER_OF_CANDIDATE_TRANSIENTS will always be set to a number, possibly 0

 # See how many unidentified candidates are there (there shouldn't be too many real ones per field)
 NUMBER_OF_UNIDENTIFIED_CANDIDATES=$(grep 'Found' "$report" | grep 'unidentified candidates (excluding asteroids, hot pixels and known' | awk '{printf "%d", $2}')
 # if NUMBER_OF_UNIDENTIFIED_CANDIDATES is not set, set it to a special value to signify we might have a problem parsing the output file
 if [ -z "$NUMBER_OF_UNIDENTIFIED_CANDIDATES" ];then
  NUMBER_OF_UNIDENTIFIED_CANDIDATES="99999"
 fi

 # Always include the high-priority crowded Galactic Center region fields
 local IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD="no"
 if is_high_priority_field "$FIELD" ;then
  IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD="yes"
 fi
 # Use a higher total candidate limit if most candidates are already identified
 if [ $NUMBER_OF_UNIDENTIFIED_CANDIDATES -le $MAX_UNIDENTIFIED_CANDIDATES_FOR_RELAXED_LIMIT ];then
  MAX_CANDIDATES_FOR_COMBINED_LIST=$MAX_CANDIDATES_FOR_COMBINED_LIST_IF_MOST_ARE_KNOWN
 else
  MAX_CANDIDATES_FOR_COMBINED_LIST=$MAX_CANDIDATES_FOR_COMBINED_LIST_DEFAULT
 fi
 { [ $NUMBER_OF_CANDIDATE_TRANSIENTS -lt $MAX_CANDIDATES_FOR_COMBINED_LIST ] && [ $NUMBER_OF_UNIDENTIFIED_CANDIDATES -lt $MAX_UNIDENTIFIED_CANDIDATES_FOR_COMBINED_LIST ]; } || [ "$IS_GALACTIC_CENTER_CANDIDATE_LIMIT_EXEMPT_FIELD" = "yes" ]
}
