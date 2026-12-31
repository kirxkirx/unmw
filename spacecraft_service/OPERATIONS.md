# Maintaining the UNMW spacecraft service

Run the orbit commands on the **measurement host** as the account that
owns the private ledger. Use the UNMW checkout that processes survey
images. The CGI can run under another account with read access to the
published releases.

For a first installation, the [tracking reference](README.md) describes the
private seed, CGI, measurement tests, orbit model and regression tests.
Never run `init` again or unpack a seed over an existing ledger.

| Task | Procedure |
|---|---|
| Include a new TTU pair, refresh the forecast or publish a page change | [Build, review and publish](#update-the-orbits) |
| Check tonight's data or an expired prediction | [Monitoring and recovery](#monitoring-and-recovery) |
| Add a verified external observation | [External astrometry](#external-astrometry), then build and review |
| Investigate a systematic offset or suspected maneuver | [Orbit problems](#orbit-problems) |
| Undo a publication | [Rollback](#rollback) |

## What runs where

Each VaST client can query the spacecraft CGI for the discovery epochs.
A match adds an identification warning. It never vetoes a nova candidate.
The Horizons lookups run independently.

Designate one host to measure TTU pairs. The worker saves accepted pairs
and their four cutouts in private storage, even for fields with no
transient candidates. The public CGI reads one approved release per
request. No fitting takes place inside the CGI. Nothing is sent to the MPC.

A single machine can perform all three roles. Set the relevant options
in each installation's `local_config.sh` using the
[configuration example](../local_config.sh_example).

| Role | Configuration |
|---|---|
| Measurement host | `UNMW_SPACECRAFT_MEASURE=yes`, private directory `UNMW_SPACECRAFT_STATE`, worker interpreter `UNMW_SPACECRAFT_PYTHON`, Gaia catalog and camera masks |
| Serving host | `UNMW_SPACECRAFT_API=yes` for predictions. Also set `UNMW_SPACECRAFT_WEB=yes` for the page, previews and downloads. |
| VaST client | `VAST_SPACECRAFT_URL` points to the serving host's CGI. The optional `VAST_SPACECRAFT_STATE` is a writable client file. |

The worker and CGI both need `UNMW_SPACECRAFT_RELEASE` set to the absolute
path of the published `current` symlink. If they run on different hosts,
make the same symlink and release tree visible to both. Keep the private
ledger on the measurement host.

| Operation | What changes |
|---|---|
| Successful worker measurement | Private `ledger.sqlite` and `stamps/` |
| `poll` | Private candidate source files under `imports/leads/` |
| `report`, `optical-state`, `policy` | Inputs for future fits in the ledger |
| `fit --web` with kernel and library | New `releases/ID/` and `last-build`, including both orbits, sources, MPC files, previews and page |
| `review ID` | Prints private diagnostics without changing the release |
| `promote ID` or `rollback ID` | Atomically switches `current` for **all** targets |
| `recover` with kernel and library | Refreshes only the worker's `recovery/release.sqlite` from `current` |

## Update the orbits

### 1. Start a fresh Bash session

Start in the UNMW checkout containing your installation's `local_config.sh`.
Repeat this block after changing accounts or opening another terminal.
The `spacecraft_admin` function calls the configured worker Python directly.
The examples assume the kernel and library locations from the
[installation instructions](README.md#install-on-the-measurement-host).

```bash
source ./local_config.sh
base=${UNMW_SPACECRAFT_STATE:?Set the private state directory in local_config.sh}
py=${UNMW_SPACECRAFT_PYTHON:?Set the worker Python in local_config.sh}
url=${VAST_SPACECRAFT_URL:-}
export OPENBLAS_NUM_THREADS=1
spacecraft_admin() {
    "$py" -m spacecraft_service.manage --state "$base" "$@"
}
orbit_args=(--kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so")
```

Confirm the paths and record the active release ID somewhere outside the
shell for rollback. Stop on any failure. `last-build` can differ from `current`.

```bash
test -x "$py" && test -r "$base/ledger.sqlite" &&
test -r "$base/bootstrap/de440s.bsp" && test -r "$base/gravity.so" &&
test -L "$base/current" && test -r "$base/current/release.sqlite" &&
previous=$(readlink "$base/current") && previous=${previous##*/} &&
printf 'Current release %s\n' "$previous"
```

**For a page or software update**, first check `git log -1 --oneline`
and `git status --short --untracked-files=no` in the deployed checkout.
Use the usual UNMW deployment procedure to install the intended revision. The optional
`./git_unmw_automated_update.sh` exits without updating when CI is still
running or failed. It discards local tracked edits when updating. Check
the revision afterwards. A change to `gravity.c` also needs a
[library rebuild](#software-and-backups).

### 2. Build a candidate

Run after new observations, when the public table needs to move forward,
or whenever the page code changes. A single invocation fits **all** targets
using the current ledger. The TTU records are already there. No export,
reimport or rerun of the image processing is needed.

```bash
candidate=
spacecraft_admin fit "${orbit_args[@]}" --web &&
candidate=$(cat "$base/last-build") &&
printf 'Candidate %s\n' "$candidate"
```

Check that the ID matches the final `Review release` line from **your**
fit. Keep that ID through promotion. Stop if the fit failed or the IDs
differ. A failed fit can leave an older `last-build` in place.

* Keep `--web` if you publish the page. Omit it for an API-only release
  without the page, previews or downloadable MPC records.
* Use today's default UTC date. `--date` selects the table window. It
  does **not** exclude observations newer than that date for a backtest.
* Routine runs can add `--if-needed` to reuse a build with the same ledger
  revision, UTC window and web option. This can reuse an unpublished build.
  **Omit it after code, template or JavaScript changes.** The build embeds
  the HTML in `release.sqlite`. A page refresh also fits any new observations.
  To update just the spacecraft links in the landing page header and main
  list, run `./generate_htdocs.sh` with `HTDOCS_DIR` set in `local_config.sh`
  or pass the target directory as its argument. No orbit fit is needed.

### 3. Review before making it public

```bash
spacecraft_admin review "$candidate" | less
```

Press `q` to leave `less`. For comparison, run
`spacecraft_admin review "$previous" | less`. The review includes covariance matrices.
Start with the fit summaries printed by `fit`, then check the following
for each spacecraft.

1. Confirm `latest`, `inputs.TTU` and `inputs.public` against the new
   observations. Each accepted pair contributes two positions. Each TTU
   position has two MPC lines, V and v. Downloads also include archived
   positions outside the fitted arc. Check the fitted counts separately.
2. `ttu_fit_as` and `public_fit_as` give the median and maximum radial
   residuals in arcseconds. Compare them with the previous fit and check
   `diagnostics.visits` for consistent east and north offsets at one site
   or on one night. `public_only_on_ttu_as` evaluates an external-only fit
   on the survey observations when possible. A small in-fit residual alone
   cannot establish future accuracy.
3. Read **every** entry of `diagnostics.review`. Check the gap length,
   outliers, changes in solar pressure and any assumed impulses. Inspect
   `uncertainty.daily` and the impulse timing trials. These are uncalibrated
   geocentric diagnostics. Expect a forecast length warning for a 120-day
   table. Check how quickly the search radius grows, particularly for
   Spektr-RG. A flag is advisory. The promotion command
   checks integrity and ledger revision but does not reject a flagged fit.
4. For a surprising pair, check the two discoveries, both references,
   detector masks, station and time before accepting a change in orbit.
   See [private inspection](#private-inspection) below. If a change is
   unexplained, leave `current` alone and investigate.

For Spektr-RG, check how many independent nights follow any assumed
velocity change. Compare the first new night with the previously published
prediction before interpreting a small residual in the new fit.

### 4. Publish the reviewed ID and refresh recovery

Keep the candidate ID you reviewed. If you opened another shell, restore
the variables in step 1 and set `candidate` to that exact ID. Confirm that
the active release has not changed since your review.

```bash
readlink "$base/current"
printf 'Reviewed candidate %s\n' "$candidate"
```

After accepting the review, run

```bash
spacecraft_admin promote "$candidate" &&
spacecraft_admin recover "${orbit_args[@]}" &&
readlink "$base/current"
```

Expect `releases/` followed by your candidate ID. A new pair, report or
policy change during review can cause `Ledger changed during review`.
Build and review again. If promotion succeeded but recovery failed,
the public switch already happened. Check `current` and retry `recover`
after correcting the problem. Do not use rollback to bypass a stale fit.

### 5. Verify the public API, web page and VaST

If the API is enabled, use JSON to check the target statuses at the current
time. If this installation does not query the service itself, set `url` to
the full HTTPS URL of the serving host's `spacecraft.py` before continuing.
The release parameter detects another publication during the check.

```bash
: "${url:?Set url to the spacecraft CGI URL}"
jd=$("$py" -c 'import time; print(f"{2440587.5 + time.time()/86400:.8f}")')
curl -fsS "$url?site=TTU&jd=$jd&release=$candidate" |
"$py" -c 'import json, sys
from datetime import datetime, timezone
data = json.load(sys.stdin)
print(data["release"], data["site"])
for row in data["epochs"][0]["targets"]:
    end = datetime.fromtimestamp((row["end"]-2440587.5)*86400, timezone.utc)
    print(row["name"], row["status"], "latest", row["latest"], "end", end.isoformat(timespec="seconds"),
          "long-range", row.get("recovery"), "fit", data["sources"][row["cospar"]]["dynamics"].get("orbit_fit"))'
```

`warning_only` supplies a position. `outside_validity` and `suspended`
supply none, even if HTTP returned 200. The end is exclusive. HTTP 409
means the release changed. Reload the page and check `current`.

```bash
curl -fsS "$url?sources=1&release=$candidate" | "$py" -m json.tool | less
```

If the page is enabled, open the CGI URL in a browser without query parameters.
Check its release ID, the latest pairs, separate MPC downloads and links
to the external reports. Click an image and press `B` to blink the two
discoveries. Keys `3` and `4` select the references.

For an end-to-end identification check, run the client with the JD from
above if it is inside the public interval. For a historical check, substitute
the actual pair's UTC midpoint JDs, separated by a space. The command uses
the VaST installation configured in `local_config.sh`. Set `VAST_REFERENCE_COPY`
to the path of your VaST checkout if it is unset.

```bash
VAST_SPACECRAFT_URL="$url" VAST_SPACECRAFT_STATE="${VAST_SPACECRAFT_STATE:-$base/client.json}" \
python3 -I "${VAST_REFERENCE_COPY:?}/util/spacecraft_service.py" query TTU "$jd"
```

The client prints available positions. With `VAST_SPACECRAFT_URL` set,
the service is the only source for both Spektr positions. Update VaST on
every client to prevent older versions from filling gaps with Project
Pluto positions. Check the warnings even when the command succeeds.
Use `TTU` for the survey. V36 is a different
observatory and the CGI rejects the roving code 247.

## Monitoring and recovery

Check every observing morning and after an unexpected offset. Run the
[shell setup](#1-start-a-fresh-bash-session) first. The private log appears
after the worker has been enabled and an upload has started.

```bash
tail -n 40 "$base/measure.log"
sqlite3 -readonly -header -column "$base/ledger.sqlite" \
  'SELECT target, camera, first, second, updated FROM pairs
   ORDER BY updated DESC, first DESC LIMIT 12;'
```

`first` and `second` are nominal exposure keys. For astrometry use the
MPC epochs in the pair. `updated` is the database write time. The log
line `QHY600 forecast timing applied applied` indicates a forecast for
both frames. `Saved spacecraft pair` confirms a new or changed measurement.
An empty field can have a forecast but no saved pair. Reprocessing the
identical pair adds no duplicate.

To see which changes are waiting for publication, compare the ledger
with the revision in the active release. The rows can include replacement
measurements and policy changes. The following commands use the SQLite
command-line client with JSON support.

```bash
revision=$(sqlite3 -readonly "$base/current/release.sqlite" \
  "SELECT json_extract(value, '$.revision') FROM meta WHERE key='orbit';") &&
sqlite3 -readonly -header -column "$base/ledger.sqlite" \
  "SELECT seq, modified, action, ref FROM changes WHERE seq > $revision ORDER BY seq;"
```

If no fields appear, check the next normal TTU faint pass, its OK summary
verdict, `transient_factory.log` and the UNMW processing log. Check
`UNMW_SPACECRAFT_MEASURE=yes` on the measurement host, the absolute path
to the `current` symlink, the worker interpreter, Gaia DR2, both camera
masks and the VaST checkout.
See the [measurement criteria](README.md#routine-operation) and
[configuration example](../local_config.sh_example). Keep the private
state on one host. Other hosts need only the VaST URL and writable client
state. A failed ingest may leave `run.*` under the state directory.
Preserve it and the logs until diagnosed.

### Daily recovery

Check `crontab -l` as the worker account on the measurement host. If the
job is missing, replace `/path/to/unmw` with the absolute checkout path
and add this **one line** with `crontab -e`. It runs at 08:15 local time.
It reads the configuration because cron does not inherit the interactive
function or its variables.

```cron
15 8 * * * cd /path/to/unmw && /bin/bash -c 'source ./local_config.sh && base="${UNMW_SPACECRAFT_STATE:?}" && OPENBLAS_NUM_THREADS=1 "${UNMW_SPACECRAFT_PYTHON:?}" -m spacecraft_service.manage --state "$base" recover --kernel "$base/bootstrap/de440s.bsp" --library "$base/gravity.so" >>"$base/recover.log" 2>&1'
```

Run `spacecraft_admin recover "${orbit_args[@]}"` manually after promotion
or rollback. Repeating it for the same UTC day and release can succeed
silently. Inspect `recover.log` for errors. Compare both tables directly
with the following read-only check.

```bash
"$py" - "$base" <<'PY'
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sys
from spacecraft_service.ephemeris import open_release, metadata

def utc(jd):
    return datetime.fromtimestamp((jd - 2440587.5) * 86400, timezone.utc).isoformat(timespec="seconds")

for name in ("current", "recovery"):
    with closing(open_release(Path(sys.argv[1]) / name)[1]) as db:
        table = metadata(db)
        print(name, table["release"], utc(table["start"]), "to", utc(table["table_end"]))
        if name == "current":
            for obj in table["objects"]:
                print(obj["name"], "long-range from", utc(obj["expires"]),
                      "private search through", utc(obj["expires"] + obj["recovery_days"]))
PY
```

Both release IDs should match. The worker first uses the approved table.
Only a miss of that table's time range triggers a lookup in the private
table, which must belong to the same release.

| Time limit | Meaning |
|---|---|
| Public build | From 3 days before the build date through 120 days after it, including both UTC dates |
| Public position | Available throughout the table unless suspended. The JSON flag `recovery` turns true at `nominal_end`, by default 14 days after the latest fitted observation for Spektr-R or 4 days for Spektr-RG. |
| Private table | UTC midnight on the recovery date minus 2 days through midnight plus 5 days, excluding the end |
| Private search | By default, up to 365 days for Spektr-R and 60 days for Spektr-RG after their respective nominal forecasts |

Rebuild, review and promote when new astrometry arrives. To extend the
public table, repeat that procedure before the last available date.
Rebuilding with unchanged data moves the table window but leaves the
nominal cutoff and private search deadline unchanged. Daily recovery
never extends the published dates. For example, a 2026-12-31 build
covers 2026-12-28 through 2027-04-30 inclusive. These dates describe
coverage only. Long-range positions can drift outside the identification
radius, especially after a maneuver.

For the seasonal Spektr-R gap, keep recovery running. After the nominal forecast or
suspension the worker widens the search from 45 to 300 arcsec and requires
S/N of at least 5 on each exposure. The same motion, reference, catalog
and detector checks still apply. A recovered pair must enter a new reviewed
fit before it can improve public predictions. If the spacecraft has drifted
outside the search radius, seek independent optical observations.

## Private inspection

To compare the published and candidate positions at TTU without changing
the CGI, use an epoch inside their common coverage. The example uses now.
For a recovered pair use the measured midpoint and check the older orbit
before interpreting the new fit. An older expired orbit may have no
public position at the requested epoch.

```bash
jd=$("$py" -c 'import time; print(f"{2440587.5 + time.time()/86400:.8f}")')
"$py" - "$base" "$previous" "$candidate" "$jd" <<'PY'
from contextlib import closing
from pathlib import Path
import sys
from spacecraft_service.ephemeris import open_release, metadata, query
base, old, new, jd = sys.argv[1:]
for version in (old, new):
    with closing(open_release(Path(base) / "releases" / version)[1]) as db:
        data = query(metadata(db), {"site": ["TTU"], "jd": [jd]})
        for row in data["epochs"][0]["targets"]:
            print(version, row["name"], row["status"], row.get("ra", "-"),
                  row.get("dec", "-"), row.get("speed_as_min", "-"))
PY
```

For visual review, use a separate private installation of the CGI with
its own `local_config.sh` and `UNMW_SPACECRAFT_RELEASE` pointing to the
absolute `$base/releases/ID` directory. Keep production on `$base/current`.
Alternatively inspect the candidate cutouts directly. This query lists the
newest pairs and their complete image metadata in the private release.

```bash
sqlite3 -readonly "$base/releases/$candidate/release.sqlite" \
  "SELECT target, i, pair FROM gallery
   ORDER BY json_extract(pair, '$.science[0].utc') DESC LIMIT 6;"
```

In each `src` value the filename follows `?preview=` and ends before
`&release=`. The file is in `$base/releases/$candidate/images/`. The
two discovery images and both references share a north-up, east-left
grid. Verify motion and absence on the references. Q2 has known tilt.
Check its masks and compare the two cameras if possible.

## External astrometry

TTU detections need no manual import. For optional external leads run

```bash
spacecraft_admin poll
```

This checks Project Pluto's [identification list](https://www.projectpluto.com/sat_id2.htm),
a rotating subset of the listed pseudo-MPECs, and the Spektr-RG optical
state when available. Results can be cached, incomplete or stale. A URL
failure does not stop local measurement or propagation. Review an exact
case-sensitive alias, its identification, station codes, measured track,
observation dates and residuals against an independent prediction.
Compare with `?sources=1` to avoid reusing the same observations under
another alias. Record the previously used report and checksum before
replacing an existing alias.

Use only the first fields of the relevant output line. Replace the
uppercase placeholders below. Omit the trailing count and word `positions`
or the trailing cutoff date. Never pipe poll output into a shell.

```text
spacecraft_admin report COSPAR ALIAS PATH SHA256
spacecraft_admin optical-state 2019-040A PATH SHA256
```

* `2011-037A` is Spektr-R. `2019-040A` is Spektr-RG. `report` imports a
  reviewed Project Pluto pseudo-MPEC from the exact cached bytes. It
  replaces any earlier report for that target and alias. Redacted and
  excluded rows are skipped. Cross-alias duplicates or unknown stations
  can still stop the next fit. Recheck the source before trying again.
* `optical-state` accepts only Project Pluto's integrated **optical H
  vector** for Spektr-RG with a newer observation cutoff. Verify that
  usable observations remain beyond the cutoff. Earlier impulses covered
  by the new state are dropped. The fit excludes observations through
  that UTC date to avoid double counting. No NORAD elements are used.
* Both imports affect the next build. Run the [update procedure](#update-the-orbits)
  and verify the source links, stations and fitted counts. Keep original
  inputs and TTU astrometry separate. Do not import a second reduction
  of the same TTU frames as external astrometry.

## Orbit problems

For persistent residuals check the TTU site, UTC timing, local plate
solution, Q1 versus Q2 and the displacement vector first. A fit can
downweight an entire displaced visit. For Spektr-R inspect the fitted
pressure coefficient and the length of the arc. For active Spektr-RG
a change in velocity is possible. An assumed date is a modeling choice.

If the identification is unreliable, suspend that target and publish
a reviewed release. Use this **policy change** only to withhold public
predictions. The private search stays enabled within its time limits.

```bash
spacecraft_admin policy 2019-040A --suspended yes
```

Follow [the maneuver procedure](README.md#handling-a-gap-in-spektr-rg-observations).
Test alternatives on a private copy. Each `--impulse-utc` invocation
replaces the whole list, so specify all intended epochs together.
Preserve the two exposures of every pair on the same side of an epoch
or arc cutoff. Compare `continuous_fit_as`, the visits, timing trials
and a later independent visit. Once justified, use `--suspended no`
with the same policy command, refit, review and promote. Policy changes
persist in the ledger even if their release is never promoted.

## Rollback

Use a known good release ID recorded before the faulty publication. If
necessary, list `"$base/releases"` and review the intended version first.
Check its time coverage and web products. Run in the same shell as the
update, or set `previous` to the saved ID after restoring the shell setup.

```bash
spacecraft_admin rollback "$previous" &&
spacecraft_admin recover "${orbit_args[@]}" &&
readlink "$base/current"
```

Set `candidate=$previous` for the verification commands in step 5.
Rollback switches releases without checking the current ledger revision.
The ledger, policy, latest imports and `last-build` stay as they were.
A subsequent fit will reuse them. Correct the cause before republishing.
VaST clients remember a suspension through outages and older releases.
To restore a suspended prediction they need a newer release giving a
valid position with an observation at least as recent as the held one.

## Software and backups

* Keep VaST and UNMW compatible. Test the [worker and CGI](README.md#verification)
  after upgrades. Refresh `astropy-iers-data` in the worker environment
  periodically. Recompile after changing `gravity.c`. Build to a new
  file and replace the library only on success.

```bash
cc -O3 -fPIC -shared spacecraft_service/gravity.c -o "$base/gravity.so.new" \
  -lgsl -lgslcblas -lm && mv "$base/gravity.so.new" "$base/gravity.so"
```

* Back up the private state to a separate private filesystem. Keep
  `bootstrap/`, `imports/`, `stamps/`, `releases/`, `current` and the
  ledger together. Preserve hard links and permissions. Save configuration
  and deployed Git revisions separately. The example assumes a writable
  backup parent set in `backup_root` outside the state and web trees.
  Avoid simultaneous administrative changes or pruning during the copy.

```bash
backup=$(mktemp -d "${backup_root:?Set backup_root first}/spacecraft.XXXXXXXX") &&
sqlite3 -readonly "$base/ledger.sqlite" ".backup '$backup/ledger.sqlite'" &&
rsync -aH --exclude='/ledger.sqlite*' --exclude='/admin.lock' --exclude='/run.*' \
    "$base/" "$backup/" &&
sqlite3 -readonly "$backup/ledger.sqlite" 'PRAGMA quick_check;'
```

Expect `ok`. Periodically test restoration to a separate directory,
review its active release, and verify that its linked preview files
can be read. Keep the last known good release. Rebuilding from an
old seed loses later measurements. For a real restore, stop writers
and preserve the existing state before switching to the restored copy.
