[![test_ubuntu](https://github.com/kirxkirx/unmw/actions/workflows/test_ubuntu.yml/badge.svg)](https://github.com/kirxkirx/unmw/actions/workflows/test_ubuntu.yml)

# unmw
This repository contains server-side scripts for transient search with [VaST](https://github.com/kirxkirx/vast).
These are the scripts used to analyze the [NMW survey](https://scan.sai.msu.ru/nmw/) images.

This is very much work in progress. You may reach me at kirx[at]kirx.net

The [spacecraft maintenance guide](spacecraft_service/OPERATIONS.md) covers
updating the orbits of Spektr-R and Spektr-RG, checking new TTU
measurements, publishing the page and API, and recovering after a gap.
See [spacecraft tracking](spacecraft_service/README.md) for installation,
measurement criteria and the orbit model.

The [nightly GNSS clock check](gnss_clock.md) measures camera timing from
satellite trails in solved images. It runs independently of transient processing.

## Python version compatibility

The code supports Python 3.9 through 3.13+. For **Python 3.13 and later**, the `cgi` and `cgitb` modules were removed from the standard library. You must install the `legacy-cgi` package:

```bash
pip install legacy-cgi
```

Alternatively, install all dependencies from `requirements.txt` which handles this automatically:

```bash
pip install -r requirements.txt
```

### How the CGIs find `legacy-cgi` in production (single point of failure)

On Python 3.13+, the CGIs (`upload.py`, `coord_search.py`,
`coord_forced_photometry.py`, `archive_forced_photometry.py`,
`archive_phot_status.py`, `forced_phot_download.py`, `fastplot.py`) will exit with an
`Error: 'cgi' module not found` page unless `legacy-cgi` is importable. On the
production server this is arranged **entirely through Apache and a dedicated
virtualenv**, not through the system Python:

- `legacy-cgi` (and the other requirements) are installed into a venv, e.g.
  `/var/www/cgi-venv`.
- The Apache vhost points the CGIs' interpreter at that venv by exporting
  `PATH` (and `VIRTUAL_ENV`) into the CGI environment, e.g. in the
  `<Directory>`/vhost config:

  ```apache
  SetEnv VIRTUAL_ENV /var/www/cgi-venv
  SetEnv PATH /var/www/cgi-venv/bin:/usr/bin:/bin
  ```

  Because the scripts use `#!/usr/bin/env python3`, that `PATH` makes
  `env python3` resolve to `/var/www/cgi-venv/bin/python3`, which has
  `legacy-cgi`.

**This is a single point of failure**: if the venv is deleted/moved, the
`SetEnv PATH` line is dropped, or the venv's Python is upgraded without
re-installing `legacy-cgi`, **every** CGI breaks at once with the opaque
"cgi module not found" error. When touching the Apache config or rebuilding
the venv, keep these two facts wired together.

### Browser caching of result images (Cache-Control)

Result images under `uploads/` are served with an explicit `Cache-Control`
so browsers do not re-download them on every page view. This is done in the
vhost with `mod_headers` and must distinguish two kinds of image:

- **Write-once images** (archive / forced-photometry result plots and
  cutouts) live in a unique per-job directory and are never overwritten, so
  they can be cached aggressively and permanently.
- **Monitoring plots** (`uploads/monitoring/<source>/lightcurve.png`) are
  **overwritten in place** at the same URL every time the lightcurve gains a
  point, so they must NOT be marked `immutable` - otherwise the browser
  serves a stale plot for up to a year and does not even revalidate on a
  normal reload (the whole point of `immutable`).

The original single rule marked ALL `uploads/` images immutable, which was
wrong for the monitoring plots:

```apache
#      # Long-cache the immutable result images (they never change once written).
#      # URL-scoped to /unmw/uploads/ images only; HTML is intentionally left alone.
#      <LocationMatch "^/unmw/uploads/.*\.(png|jpe?g|gif|webp)$">
#          Header set Cache-Control "public, max-age=31536000, immutable"
#      </LocationMatch>
```

The corrected version excludes the `monitoring/` subfolder from the immutable
rule (PCRE negative-lookahead `(?!monitoring/)`, supported by Apache 2.4) and
gives the monitoring plots a `no-cache` (always-revalidate) policy instead -
so unchanged plots still return a cheap `304 Not Modified`, but a regenerated
plot is served fresh immediately:

```apache
        # Long-cache the immutable result images (they never change once written).
        # URL-scoped to /unmw/uploads/ images only; HTML is intentionally left alone.
        # The monitoring subfolder is EXCLUDED here: its lightcurve plots are
        # overwritten in place as lightcurves grow, so they must not be immutable.
        <LocationMatch "^/unmw/uploads/(?!monitoring/).*\.(png|jpe?g|gif|webp)$">
            Header set Cache-Control "public, max-age=31536000, immutable"
        </LocationMatch>

        # Monitoring plots change in place - always revalidate (cheap 304 when
        # unchanged, fresh 200 the moment the plot is regenerated).
        <LocationMatch "^/unmw/uploads/monitoring/.*\.(png|jpe?g|gif|webp)$">
            Header set Cache-Control "no-cache"
        </LocationMatch>
```

As a second line of defence that needs no Apache change, the monitoring
per-source page also appends the plot's mtime to the image URL
(`lightcurve.png?v=<mtime>`), so a regenerated plot is a new URL that no
cache holds - this works even if the `immutable` rule is left in place.
Note that images a browser already cached under the old `immutable` header
stay stale until a hard reload (Ctrl-Shift-R) or the one-year max-age
expires; both fixes only govern responses served from the change onward.

After editing the vhost, `apachectl configtest && apachectl -k graceful`
(or `/etc/init.d/apache2 reload` on OpenRC) applies the new headers.

## Source monitoring: image inspection and publication filters

On a monitored source's page each image name links to the inspection CGI
`monitoring_inspect.py`, which shows the measurement on its image with the
photometric aperture drawn, says why the point is published or excluded, and
steps to the previous and next measurement. The source pages are static files
under `/unmw/uploads/`, so the link is the absolute
`/cgi-bin/unmw/monitoring_inspect.py`; set `MONITORING_INSPECT_URL` in
`local_config.sh` when the CGIs are served elsewhere (`no` removes the links).
No vhost change is needed: the script runs like the other CGIs in this
directory. Only images still on disk get a link (the CGI finds them in
`IMAGE_ARCHIVE_DIR`, or through `transient_search_verdicts.txt` in their
upload directory, wherever it has been sorted to); measurements made before
December 2026 have no recorded aperture, so their image is shown without it.

Per-source publication filters, for a blended source like BL Lac:

````
./monitoring_update.py --set-filter "BL Lac" aperture-limit 5.5     # pixels
./monitoring_update.py --set-filter "BL Lac" exclude-camera TTUQ2b1x1
./monitoring_update.py --set-filter "BL Lac" exclude-field Cyg-07-Q2b1x1
./monitoring_update.py --clear-filter "BL Lac" aperture-limit
````

Measurements made with a larger aperture, or from an excluded camera or
field, move from the lightcurve and the AAVSO file to the excluded table. See
`source_monitoring_design.md` (section 6.7) and `monitoring_update.py --help`.

***Don't forget to add new camera name to combine_reports.sh (and to the same list in roof_closed_alert.sh)***

# draft installation instructions

 1. place the code in 'cgi-bin'
````
cd /var/www/scan.sai.msu.ru/cgi-bin
git clone https://github.com/kirxkirx/unmw.git
````
 2. create the data directory
````
mkdir /home/NMW_web_upload
````
 3. create a symlink (or use `mount --bind` if your Apache configuration does
not allow symlinks) to the data directory
````
cd /var/www/scan.sai.msu.ru/cgi-bin/unmw
ln -s /home/NMW_web_upload uploads
````
 4. create the htdocs directory for the web interface pages and install them
with `generate_htdocs.sh` (it adapts the pages to this host's
configuration: the black band at the top of every page and the main page
title show the survey name from `SURVEY_NAME_TO_DISPLAY` - NMW by default
(the CGI result pages and the monitoring pages read the same setting), the
archival photometry link is
hidden when `IMAGE_ARCHIVE_DIR` is not set, and the manual upload page link
is hidden - and the upload page itself is not installed - unless
`SHOW_MANUAL_UPLOAD_LINK=yes`; set `HTDOCS_DIR` in 'local_config.sh' -
see step 6 - and `git_unmw_automated_update.sh` will refresh the pages after
every code update)
````
mkdir /var/www/scan.sai.msu.ru/htdocs/unmw
./generate_htdocs.sh /var/www/scan.sai.msu.ru/htdocs/unmw
````
re-run `./generate_htdocs.sh` after changing 'local_config.sh' (in
particular after step 6 below - at this point 'local_config.sh' does not
exist yet, so the page is generated with the archival photometry link
hidden); note that the 'processing results' link on the main page starts
working after the first uploaded archive is processed and
`combine_reports.sh` (step 7) creates the results index.
Alternatively, just copy the content of the 'move_to_htdocs' folder to your
htdocs (all links are shown, and the pages have to be re-copied by hand after
every code update)
````
cp move_to_htdocs/* /var/www/scan.sai.msu.ru/htdocs/unmw/
````
 5. create a symlink (or use `mount --bind`) to the data directory in htdocs
````
cd /var/www/scan.sai.msu.ru/htdocs/unmw
ln -s /home/NMW_web_upload uploads
````
 6. go back to the cgi directory and set the data directory path and the URL exposing it in 
'local_config.sh', see the example in 'local_config.sh_example'

 7. Add `unmw/combine_reports.sh` to cron for it to be run every few minutes. For example `/etc/crontab` may look like:
 ````
*/8     *       *       *       *       www-data        /dataX/cgi-bin/unmw/combine_reports.sh &> /dev/null
 ````
where www-data is the apache user, `/dataX/cgi-bin/unmw/combine_reports.sh` is the full path to `combine_reports.sh` (will be different for your system).

Note: the cron examples in this README use different user names on purpose -
`www-data` in the draft example above and `apache` in the AlmaLinux example
below - because they were taken from different machines running different
Linux distributions (Debian/Ubuntu call the web-server user `www-data`, while
RedHat/AlmaLinux call it `apache`). Use whichever user runs Apache on **your**
distribution.

An optional helper `git_unmw_automated_update.sh` can be run manually or from
cron to auto-update this checkout from upstream once its GitHub Actions checks
pass. It intentionally **discards** any local changes to tracked files before
pulling (logging what it discarded): the production tree is meant to track
upstream only, so all fixes belong upstream, not in local edits. Untracked
files such as `local_config.sh` are left untouched.

# Restricting access with a password

The recommended way to protect the web interface is HTTP Basic
Authentication configured in Apache. Nothing in the unmw code itself needs
to change: the automated uploader
([astrocam-go](https://github.com/kirxkirx/astrocam-go)) already sends
Basic Auth credentials with both its status-check `GET` and its upload
`POST` when `SAI_USERNAME`/`SAI_PASSWORD` are set in its `config.env`, and
a browser simply prompts the human visitor for the password.

Create the password file **outside** any web-served directory:
````
htpasswd -c /var/www/.htpasswd_unmw uploader
````
(repeat `htpasswd /var/www/.htpasswd_unmw anotheruser` without `-c` to add
more users).

Do **not** put the `Auth*` directives into the `.htaccess` file of this
checkout: it is a tracked file, so `git_unmw_automated_update.sh` would
discard the local edit on the next update. Put them in the Apache server
configuration instead (e.g. a snippet in `conf.d/`), then check and reload:
`apachectl configtest && apachectl graceful`.

Two useful setups (adapt the URL paths to your `ScriptAlias`/htdocs layout):

**Password-protect only the image upload** - the results, reference-image
search and the photometry tools stay public, but only someone with the
password (the telescope control computers and team members doing a rare
manual upload) can submit images:
````
<Location "/cgi-bin/unmw/upload.py">
    AuthType Basic
    AuthName "NMW image upload"
    AuthUserFile /var/www/.htpasswd_unmw
    Require valid-user
</Location>
````

**Password-protect everything** (including the results pages and the
archival photometry) - the whole interface becomes team-only; every
visitor and the uploading telescopes need the password:
````
<Location "/unmw">
    AuthType Basic
    AuthName "NMW transient search"
    AuthUserFile /var/www/.htpasswd_unmw
    Require valid-user
</Location>
<Location "/cgi-bin/unmw">
    AuthType Basic
    AuthName "NMW transient search"
    AuthUserFile /var/www/.htpasswd_unmw
    Require valid-user
</Location>
````
`<Location>` blocks match the request URL, so they also cover the results
served through the `uploads` symlink. The server-side scripts do not fetch
their own pages over HTTP, so full protection does not break the processing
pipeline - just remember to set `SAI_USERNAME`/`SAI_PASSWORD` on every
uploading telescope before enabling it.

The lightweight `start_unmw_here_with_sthttpd.sh` development server does
not support authentication - this section applies to production Apache
installations only.

# Log of suspicious upload file names

`upload.py` keeps a log of the suspicious file names it is sent, outside the
web-served trees:

- the name of every file part of the request, also of one under another
  field name or inside a nested multipart part, that has a directory part,
  a leading dot, `..`, special or control characters, more than 255
  characters or an extension other than `.zip`/`.rar`;
- every member of the uploaded archive that is a symlink, has an absolute or
  `..` path, a hidden directory or one with shell or Windows special
  characters, a file name with a leading dot, `..`, special or control
  characters, or an extension other than `.fit`/`.fits`/`.fts`.

The members of an archive rejected before its contents are checked (too
small, or not the archive its name says), or that cannot be listed as the
archive its name says, are listed by what the file contains: a RAR archive,
also a self-extracting one, and a ZIP archive. Without the optional Python
`rarfile` module, RAR archives are inspected with the installed `rar` or
`unrar` binary. A tolerant technical-listing parser can preserve suspicious
names for the log, including line breaks; if its output cannot be trusted
or exceeds the inspection limits, the log says so. This forensic parser
is separate from the stricter validation described below. A rejected
upload is deleted, and the access log never sees the names inside a request
body, so this log is their only record. One line per name; every value is a
single-quoted Python string literal with quotes, control characters and
non-ASCII characters escaped (`ast.literal_eval` reads one back), so the log
is safe to `cat`:
````
2026-10-08 22:26:15 -0500 addr='203.0.113.7' user='-' agent='curl/8.5.0' upload='web_upload_160654NDljrTaa' archive='x_reboot.zip' member='shell.php' problems='not a .fit, .fits or .fts image' result='rejected: Symlink in archive is not allowed: link.fits'
````
At most 100 names of one upload get a line each: a last `more=` line counts
the rest by problem, the members past the first 4000 of an oversized
archive, which are never examined, and anything else worth noting. A value
is cut at 256 characters of its escaped form, marked by `...` after the
closing quote. The members are not listed for an upload over the 2 GB file
limit, nor for one whose name is longer than 255 characters (that name
itself is logged). Requests declaring more than 2 GB plus 1 MiB for
multipart headers and fields are rejected before their bodies are parsed;
their filenames are therefore unavailable to this log. ZIP directory
metadata is limited to 16 MiB and actual member records are counted before
Python builds its in-memory directory, including when an archive reports
a false count. Upload POSTs must use `multipart/form-data`; multipart
headers and preambles are limited to 64 KiB in total so malformed input
cannot make the parser buffer a file-sized header in memory.

One absolute, drive-qualified, or parent-traversal (`..` component) member
rejects the **entire archive**, including when that member is an empty
directory. Both `/` and `\` separators are checked. Ordinary relative
subdirectories remain supported; suspicious members are not silently removed.

`rarfile` is not required. Without it, validation cross-checks exact member
names from the native bare and technical listings and reads member types and
sizes from the latter. It rejects links/redirections, encrypted or split
inputs, missing or ambiguous metadata, and inconsistent listings. It applies
the same 4000-member, 32 GiB expanded-size, and 200:1 compression-ratio limits.
Directory entries count towards the member limit but not the required two
FITS images. Each native listing is bounded to 16 MiB, 64 KiB per line, and
120 seconds; comments, user configuration and password input are disabled.
An installed UTF-8 locale is required for native validation: the plain C
locale can silently drop Unicode characters from a listing.
The wrapper reuses these validation rules before starting processing. These
are metadata checks, not an extraction sandbox or a substitute for patched
native archive tools and server resource limits.

The default location is `unmw_suspicious_filenames.txt` in
`UNMW_CGITB_LOGDIR`, or in `/tmp` when that is unset. That does not last
(reboots, systemd's PrivateTmp), and in a `/tmp` shared with other local
users anyone can block the file by creating it first, so set
`SUSPICIOUS_FILENAMES_LOG` in `local_config.sh` to a private location in a
directory the web server user can write (see `local_config.sh_example`). A
location inside the checkout, the uploads tree or the data directories
behind it, `HTDOCS_DIR` or the web server's `DOCUMENT_ROOT` is refused. The
log is created with mode 0600 and renamed to `<log>.1` when it would grow
past 64 MB; if its directory does not let the web server user do that,
logging stops at 64 MB. Problems writing the log are reported in the Apache
error log; the development servers of this repository put such a note into
the HTTP response (sthttpd) or into their own web-served log instead.

Upload error pages escape client-supplied text and retain the
`UNMW_STATUS:ERROR` marker used by camera clients. Unexpected errors go to
the server error log; the upload, coordinate-search and photometry CGIs do
not display traceback pages. Coordinate and job-status forms accept text
fields only, with a 64 KiB request-body limit. These application checks
complement the web server's request-size and timeout configuration; they
do not limit concurrent connections or a proxy's own buffering.

# An overly-detailed and ugly example installation on a fresh AlmaLinux 9
````
# The following commands should be executed as root

# (optional) Update the system
dnf update -y

# Install packages needed for VaST
dnf install libX11-devel
dnf install libpng-devel
dnf install gfortran

# Install packages needed for VaST control scripts
dnf install zip
# !!! Install rar archiver manually !!!
# !!! DO NOT USE unrar - it is incompatible with rar version at the NMW camera control computers
# unrar will produce corrupted files after unpacking. !!!
# The linux binary rar may be found at https://www.win-rar.com/download.html

# (optional) Install sensors for CPU temperature monitoring
dnf install sensors
sensors-detect

# Install Apache web server
dnf install httpd -y
systemctl enable httpd
systemctl start httpd

# Create directory for data, cgi-scripts and the analysis code
mkdir -p /data/cgi-bin
chown apache:apache /data/cgi-bin
chmod 755 /data/cgi-bin

# Use text editor to change the CGI directory from default /var/www/cgi-bin/ to /data/cgi-bin/
# in the Apache configuration file 
# (you'll need to update ScriptAlias and the relevant Directory section, 
# make sure the section includes "Options +ExecCGI")
nano /etc/httpd/conf/httpd.conf

# Check Apache configuration file syntax
apachectl configtest

# If the test is successful, restart Apache
systemctl restart httpd

#### At this point, regret that we are doing this on a paranoid RedHat derivative

# Configure the firewall to allow HTTP traffic
firewall-cmd --permanent --add-service=http
firewall-cmd --reload

# Check if SElinux is enabled
getenforce

# if Enforcing, configure SElinux to allow CGI scripts
#semanage fcontext -a -t httpd_sys_script_exec_t "/data/cgi-bin(/.*)?"
#restorecon -R /data/cgi-bin
#
# The overall transient search systems in its current form seems incompatible with SElinux.
# !!! Disable SElinux permanently !!!
grubby --update-kernel ALL --args selinux=0
# then reboot reboot

#### End of Linux distribution related regrets

# Install the wrapper scripts in cgi-bin
cd /data/cgi-bin
git clone https://github.com/kirxkirx/unmw.git

# Create the data directory
mkdir /data/cgi-bin/unmw/uploads
chown apache:apache /data/cgi-bin/unmw/uploads

# Make a directory for static pages
mkdir /var/www/html/unmw
chown apache:apache /var/www/html/unmw

# Create a symlink (or use mount --bind) to the data directory in the static pages directory
ln -s /data/cgi-bin/unmw/uploads /var/www/html/unmw/uploads

# Create and edit the local configuration file for the control scripts
# IMAGE_DATA_ROOT and DATA_PROCESSING_ROOT should be set to /data/cgi-bin/unmw/uploads
# while URL_OF_DATA_PROCESSING_ROOT should be set to 
# the URL at which the content of /data/cgi-bin/unmw/uploads is accessible
# You may also need to set mkdir /data/reference_images
cp /data/cgi-bin/unmw/local_config.sh_example /data/cgi-bin/unmw/local_config.sh
nano /data/cgi-bin/unmw/local_config.sh
chmod +x /data/cgi-bin/unmw/local_config.sh

# Install VaST to where the control scripts will find it
cd /data/cgi-bin/unmw/uploads/
sudo -u apache git clone https://github.com/kirxkirx/vast/
cd /data/cgi-bin/unmw/uploads/vast
sudo -u apache make
sudo -u apache lib/update_offline_catalogs.sh force

# Create reference images directory
mkdir /data/reference_images
# !!! copy the reference images to that directory !!!

# Add summary transient report creation and offline catalog updating to crontab.
# It may look something like
# */8     *       *       *       *       apache  /data/cgi-bin/unmw/combine_reports.sh &> /data/cgi-bin/unmw/uploads/combine_reports_cronlog.txt
# 00      16      *       *       2       apache  /data/cgi-bin/unmw/uploads/vast/lib/update_offline_catalogs.sh force > /data/cgi-bin/unmw/uploads/vast/lib/catalogs/update_offline_catalogs.log
nano /etc/crontab



# (optional, but recommended) Install local copy of astrometry.net code
# the following command are executed as user with sudo for operations requiring root
sudo dnf install bzip2-devel cfitsio-devel libjpeg-turbo-devel cairo-devel numpy python3-devel
# The swig package was not tin the available repositories, so had to enable a new one
# that is called AlmaLinux 9 - CRB
sudo dnf config-manager --set-enabled crb
sudo dnf install swig
# There is no astropy package for Alma Linux 9, so let's use pip
sudo pip3 install astropy
# Test that astropy works
python3 -c "import astropy; print(astropy.__version__)"
# Now get and compile the actual astrometry.net code
git clone https://github.com/dstndstn/astrometry.net.git
cd astrometry.net
./configure && make
sudo make install
# !!! Download the index files from http://data.astrometry.net/ !!!
# !!! and copy them to /usr/local/astrometry/data/ !!!

# (optional) use VaST test data to check that VaST found the local astrometry.net
util/wcs_image_calibration.sh ../NMW-STL__find_Neptune_test/second_epoch_images/000_2023-7-19_21-26-29_003.fts
util/listhead wcs_000_2023-7-19_21-26-29_003.fts | grep VAST
# The second command should print something like 
# """"
# VAST001 = 'wcs_image_calibration.sh' / VaST script name
# VAST002 = 'local   '           / ASTROMETRYNET_LOCAL_OR_REMOTE
# VAST003 = 'local   '           / PLATE_SOLVE_SERVER
# VAST004 = 'iteration02'        / astrometry.net run
# """"
# Indicating that the local copy of astrometry.net code was used, not a remote one

# (optional) Install swarp and ImageMagick for the fastplot script
# swarp
git clone https://github.com/astromatic/swarp.git
cd swarp/
./autogen.sh
./configure && make
sudo make install
# ImageMagick
dnf install ImageMagick

# Install beautifulsoup4 for preparing filtered combined reports (that exclude known things)
dnf install python3-beautifulsoup4

# Final touches
#
# Create the candidate exclusion list for the camera
touch /data/cgi-bin/unmw/uploads/exclusion_list_STL.txt
chown apache:apache /data/cgi-bin/unmw/uploads/exclusion_list_STL.txt

````

# (recommended) Cache result images for faster candidate-list reloads

The combined candidate list embeds many PNG images (finding charts, cutouts,
full-frame previews). These images never change once written, but the list page
is reloaded frequently, so by default every reload re-fetches them. Telling the
browser to cache the images aggressively makes reloads dramatically faster -- on
reload the images come straight from the browser cache with no network request.

Add the following to the Apache configuration. On RHEL/CentOS/AlmaLinux the
cleanest place is a new file `/etc/httpd/conf.d/unmw-cache.conf`; on Gentoo (or
any setup using a site `<VirtualHost>`) put it inside that VirtualHost:

```apache
# Long-cache the immutable NMW result images (they never change once written).
# URL-scoped to /unmw/uploads/ images only; HTML is intentionally left alone so
# the candidate pages keep revalidating and pick up newly added candidates.
<LocationMatch "^/unmw/uploads/.*\.(png|jpe?g|gif|webp)$">
    Header set Cache-Control "public, max-age=31536000, immutable"
</LocationMatch>
```

Then check the configuration and reload Apache:

```sh
apachectl configtest          # expect "Syntax OK"
systemctl reload httpd        # RHEL/CentOS/AlmaLinux
# rc-service apache2 reload   # Gentoo (OpenRC)
```

Notes:
- Requires the `mod_headers` Apache module, which is loaded by default on
  RHEL/CentOS/AlmaLinux and Gentoo (check with `httpd -M | grep headers`).
- The match is scoped to the `/unmw/uploads/` URL path and to image extensions
  only. Adjust the path in the pattern if your `URL_OF_DATA_PROCESSING_ROOT`
  serves the results under a different path. Do NOT extend it to `.html`, or the
  candidate pages would stop showing new candidates on reload.
- Verify it took effect with:
  `curl -sI http://<host>/unmw/uploads/<dir>/<image>.png | grep -i cache-control`

# Downloading forced-photometry results

The results pages of the forced-photometry page (`coord_forced_photometry.py`)
and of the archival photometry queue end with three links to
[`forced_phot_download.py`](forced_phot_download.py):

- **Download results (ZIP)**: everything the page shows or links: the page
  itself (its images become relative links, so it opens from the unpacked
  archive), all thumbnails, the lightcurve plot and data files, the skip log,
  the photometry table as `photometry.csv` (one row per frame, full precision,
  skipped frames included) and `photometry.txt`, a `README.txt` with the
  request parameters, and the full-frame download script.
- **Download results + FITS cutouts (ZIP)**: the same plus `cutouts/`, a FITS
  cutout centred on the target from every measured frame. The cutouts are
  `FORCED_PHOT_CUTOUT_PIXELS` pixels square (`local_config.sh`, default 501,
  clipped at frame edges, at most 2000 per archive), made with VaST's
  `util/fitscopy`: the pixels and header of the calibrated frame with `CRPIX`
  shifted, so its TAN-SIP solution stays valid (checked against astropy and
  WCSTools on NMW-TexasTech frames, plain and fpacked). `IMAGEW`/`IMAGEH` follow
  the cutout, `LTV1`/`LTV2` make DS9's "physical" coordinates full-frame pixels,
  and `HISTORY` names the source frame and section.
- **FITS download script**: `download_fits.sh`, a bash script that downloads
  the full-frame FITS images with `wget -c` (or `curl -C -`); running it again
  resumes. There is deliberately no archive of full frames (122 MB each).

Only runs made after this feature was added offer the links: each run now
saves `download_manifest.json` (its frames and parameters) and, for the
recent-images page, a copy of the page as `index.html` in its result
directory. Nothing else happens until somebody clicks: an archive is built on
the first click (a progress page, then a redirect), published into the result
directory and served by Apache as a static, resumable download from then on.
It is deleted together with its result directory (see below). Frames are
looked up where they are at click time, after `sort_workdir_images.sh` or
`archive_frame_quality.sh` moved them; frames in `IMAGE_QUARANTINE_DIR` (not
web-served) get cutouts but no full-frame link, and archival frames get links
only when `IMAGE_ARCHIVE_URL` is set. At most two archives are built at a
time (each within 30 minutes; the browser has to stay on the progress page,
since Apache stops a CGI whose client went away), and a build is refused when
it would leave less free disk than the transient pipeline's own floor
(`WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB`, default 5 GB, below which
`autoprocess.sh` stops) plus 1 GiB.

# Archive frame-quality review

For routine TTU operation, follow the [setup and operator guide](NMW_archive_plan.txt).
Install the path configuration, shared permissions and one daily cron job.
Run `archive_images.sh --check` as `apache` to preview the sort. **Running
`archive_images.sh` without arguments permanently deletes confirmed rejects
and disposable intermediates.** It publishes accepted solved FITS directly
in the configured archive and leaves visual decisions for the observer.

In your own graphical terminal run `review_images`. X or right-click accepts
one image and Q rejects it. Ctrl+C in the terminal pauses. At the pause or
after the last image, press U to undo the last click, R to resume or F to
archive accepted images and permanently delete the session's rejects.
An interrupted session reopens with its decisions saved. Only one observer
can use the queue at a time.

## Manual staging and diagnostics

These lower-level commands remain available for manual work. Avoid mixing
them with the daily job or an open review session.

Run the sorter and classifier from the same installed checkout as the work
directory owner (on tau, `apache`). The sorter puts newly solved frames in
`frame_quality/review/img_<upload>/`. The classifier publishes accepted frames
in `good_wcs_fd_images/img_<upload>/`. Both tools start in preview mode.
To put staging on another drive, link the review directory or an upload
directory there. Deploy the archive-aware VaST `util/transients/fastplot.sh`
with the sorter so charts can find staged, approved and rejected images.

```sh
./sort_workdir_images.sh --workdir "$workdir" --execute
./archive_frame_quality.sh --workdir "$workdir" --vast "$vast"
./archive_frame_quality.sh --workdir "$workdir" --vast "$vast" --execute
```

Both scripts first try a same-filesystem rename. When a copy is needed,
they write each image or catalog to a temporary file on the destination drive,
flush it, and publish it under its final name before removing the source.
If the destination fills, the run reports an error and stops. Completed moves
stay in place and the failed file stays at its source. Free space on the
affected drive and rerun the same command to finish the upload.

A frame needs elevation ≥15°, Moon separation ≥30° at the field centre,
predicted Moon brightening ≤0.75 mag, and Sun altitude ≤−18°. These limits
also apply to visual approvals. With Astropy and NumPy available, QA uses
VaST's exposure-midpoint and ephemeris utilities before stellar extraction.
Set `AFQ_GEOMETRY_PYTHON` to the archive Python interpreter when running outside
its virtual environment. Full VaST measurement handles ambiguous geometry and
platforms without the optional packages. A failed extraction leaves the FITS
pending, reports an error and retries on the next run.

Preview produces `frame_quality/plan_*.tsv` and `verdicts_*.tsv`.
Execution checks the measured sky brightness and pointing before reconciling
the physical folders and writing `moves_*.tsv`. Files already awaiting a
human cloud decision stay in review when the automatic verdict improves.
Former automatic rejects that now qualify for another look also require
a human decision. Visual bad files and their labels remain available.

For QHY600M-TTU1 and QHY600M-TTU2, automatic sorting uses two exposures
from the same camera and upload. Incomplete uploads wait in staging. A
REJECT on either image rejects both, including when only one falls below
15° elevation. Two REVIEW results go to visual review. KEEP plus REVIEW
also sends both to review for `sky_structure` or `nearby_bad_uploads`.
Otherwise KEEP plus REVIEW accepts both. Two KEEP results stay accepted.
The verdict report records the individual decision when a companion
changes the result. The classifier leaves automatic rejects in
`frame_quality/rejected/` and accepted FITS in `good_wcs_fd_images/img_*/`.

Run visual review as the user who owns the graphical session and can write to
`frame_quality`. On tau, open a terminal on the `kirx` VNC desktop.
The queue and blind-sample reviewers use `pgfv` from
`VAST_REFERENCE_COPY` in the installed unmw `local_config.sh`. A reviewer
without read access to that file can pass `--viewer /path/to/pgfv`.
X or right-click accepts the displayed target and Q rejects it. Each TTU
image in review gets its own decision, even across classifier runs.
To correct a mistake, press Ctrl+C in the terminal, run the undo command
printed there, then restart review. The next run resumes with the remaining
frames. Milky Way structure and uniform
attenuation can be acceptable. Look for patchy extinction or stellar losses
that vary across the field. The `--with-context` option opens available
comparison images first. X or Q closes a comparison without recording a
decision. This optional visual comparison uses approved references from
three other dark nights on the same camera and meridian side.

A frame otherwise ready to keep can pass as `repeated_sky_structure` when
the sky pattern recurs at the same pointing. This check requires airmass ≤2,
a complete 6×4 grid, and at least two earlier dark nights matching the camera,
field, meridian side, exposure time and pointing (within 0.25°). It uses
one photometric exposure per night. The median reference pattern must span
at least 1% of the sky and have cosine similarity ≥0.75 to the target.
At least two nights must each show ≥1% structure with similarity ≥0.50.
After subtraction the target residual must span ≤2%. This check applies at
every Galactic latitude, including fields with a bright Milky Way background.

A `transparency` case can become `patchy_extinction` when the stars fade
in the same cells where the sky brightens. After removing smooth quadratic
gradients, the 5th-to-95th percentile spans must reach 3% in sky brightness
and 0.12 mag in stellar zero point, with correlation ≤−0.80 across all 24
measured cells. Against that field's own cell baselines, the third-worst
cell must also lose at least 0.10 mag more than the median cell. This keeps
uniform dimming in a field with a fixed stellar pattern out of this rejection.

```sh
python3 review_archive_frames.py --workdir "$workdir" review
python3 review_archive_frames.py --workdir "$workdir" review sky_structure --with-context
python3 review_archive_frames.py --workdir "$workdir" undo
python3 review_archive_frames.py --workdir "$workdir" relabel "$frame" good
```

Use the first command for the whole queue. To review in two passes,
start with `review --pass primary`. Run the classifier with `--execute`
again after review.
For cameras outside the TTU pair policy, a bad primary review or measured
`patchy_extinction` can still reject an unlabelled KEEP from the same
upload, camera and observing night as `reviewed_bad_mate`.

The `nearby_bad_uploads` queue still requires visual review. Both nearest
independent uploads with evidence must be bad, share the target's camera and
observing night, lie within 20 minutes and point within 30°. An upload with
primary visual decisions counts as bad only if all those decisions are bad.
An upload without primary reviews can qualify through measured `patchy_extinction`.

```sh
python3 review_archive_frames.py --workdir "$workdir" review --pass followup
```

Apply these final clicks as the archive owner with another classifier run.
Complete reconciliation before exporting accepted frames from
`good_wcs_fd_images/img_*/`. The classifier can still report a new verdict
for a frame in the long-term archive, but reconciliation only moves files
in the work directory.
Use `review_archive_frames.py --workdir "$workdir" apply-labels --execute`
for just the staged labels, or `archive_frame_quality.sh --workdir "$workdir"
--geometry-only` to preview just the geometry cuts on visually good frames.

For a blind check, use a sample directory writable by the observer. The sample
tool can read the owner's completed verdict report and create a batch on another
drive. The classifier's `--make-label-sample` remembers the IDs it draws.
Pass other earlier batches with `--prior-sample` to exclude their frame IDs.
The draw mixes ordinary automatic KEEP controls with several REVIEW reasons.
It balances camera, observing night, elevation and Galactic latitude and uses
at most one exposure per upload. A reviewer error leaves the target pending.
Score the completed sample before explicitly importing any labels.

```sh
python3 archive_quality_sample.py make --workdir "$workdir" --verdicts "$verdicts" --output "$batch" --count 48
python3 archive_quality_sample.py review --sample "$batch"
python3 archive_quality_sample.py undo --sample "$batch"
python3 archive_quality_sample.py score --sample "$batch"
```

# Housekeeping: pruning old per-request result directories

The coordinate-search, forced-photometry and archival-photometry pages leave
their per-request output directories (`uploads/coord_search_*`,
`uploads/forced_phot_*`, `uploads/archive_phot_*`) in place so that result
URLs keep working (together with any result ZIPs downloaded from them). Nothing deletes them automatically; when disk space
becomes a concern, run [`archive_phot_prune.sh`](archive_phot_prune.sh):
````
./archive_phot_prune.sh 90            # delete result dirs older than 90 days
./archive_phot_prune.sh 90 --dry-run  # only show what would be deleted
````
Archival-photometry jobs that are still queued or running are never touched,
whatever their age. The script also removes disposable VaST working copies
(`uploads/vast_forced_phot_*`, `uploads/vast_archive_phot_*`) orphaned by a
crash: those are only deleted when they are older than one day AND the
process that created them (the pid embedded in the directory name) is no
longer alive.

To run it automatically, add a line like this to `/etc/crontab` (it must run
as the web server user that owns the uploads directory):
````
41 4 * * * apache cd /data/cgi-bin/unmw && ./archive_phot_prune.sh 90 >> uploads/archive_phot_prune.log 2>&1
````

# Notifications

All notifications are optional. They go to a form-to-email relay
(`CURL_USERNAME_URL_TO_EMAIL_TEAM`, `CURL_USERNAME_URL_TO_EMAIL_KIRX`) and to a
Slack incoming webhook (`SLACK_WEBHOOK_URL_TEAM`) set in `local_config.sh` (see
the "Notification hooks" block of `local_config.sh_example`); nothing is sent
while they are unset. They must be `export`ed: `autoprocess.sh` is started by
`wrapper.sh` as a separate process and sees only exported variables (without
`export` its alerts are not sent, while those of `combine_reports.sh`, which
sources `local_config.sh` itself, still are). `autoprocess.sh` sends nothing
for a test upload (an archive name containing `test`, `Test` or `TEST`), and
`combine_reports.sh` leaves results directories with `_test` in the name out of
its lists.

- **New candidates list** (`combine_reports.sh`): an e-mail to the team and a
  Slack message when the first combined list of a camera for the half-night is
  created, so once per camera per half-night.
- **Stuck camera** (`autoprocess.sh`): an e-mail to the team and a Slack message
  after every run whose report says the camera keeps sending the same image.
- **Closed observatory roof** (`autoprocess.sh`, `roof_closed_alert.sh`): a
  Slack message when VaST finds no stars and no sky light on the latest new
  image of a field - the roof is closed, but the camera keeps imaging (NINA
  does not know that the roof is closed). It names the camera, the field, the
  UTC time of the frame and the results page, e.g. `:warning: *Observatory roof
  appears to be CLOSED* - camera *TTUQ2b1x1*: no stars and no sky light on the
  latest new image of Pup-02-Q2b1x1 taken 12.11.2026 08:56:16 UTC, but the camera
  keeps imaging (NINA may not know that the roof is closed). Please check the
  observatory. Log: <results URL>`. It is not sent for a test upload, for the
  manual reprocessing of an image directory, for a frame taken more than
  `ROOF_CLOSED_ALERT_MAX_AGE_HOURS` (default 6) ago - a frame of unknown time
  is alerted - or with `ROOF_CLOSED_SLACK_ALERT=no`. A camera gets at most one
  alert per `ROOF_CLOSED_ALERT_REPEAT_HOURS` (default 3). A successful run of
  the camera whose newest frame was taken after the closed-roof frame of the
  last alert re-arms the alert, so that the next closure is reported at once; frame times
  decide, not the order in which the runs finish, because uploads are not
  processed in the order they were taken (for the same reason a closed-roof
  frame older than a good frame already processed is not alerted; a frame time
  more than 10 min in the future, from a camera clock running ahead, is treated
  as unknown and never recorded). The state is
  one line per camera in `DATA_PROCESSING_ROOT/roof_closed_alert_<camera>.state`,
  rewritten under a lock and never deleted; if it cannot be used, the alert is
  sent without the rate limit. curl gives up after 30 s, and `autoprocess.txt`
  records for every closed-roof run whether the alert was sent (with the curl
  exit code and the Slack response) or why not; a failed POST is retried by the
  next closed-roof run of the camera. The summary page shows such a run as
  ROOF CLOSED. VaST's closed-roof check and its settings are described next to
  the alert settings in `local_config.sh_example`.
- **Low disk space** (`combine_reports.sh`): a Slack message when the
  processing log of a field has VaST's disk space warning (free space below
  `WARN_ON_LOW_DISK_SPACE_SOFTLIMIT_KB`, default 100 GB), the line shown in red
  on the summary page, followed by a link to that page, e.g. `:warning: WARNING:
  server tau is low on disk space, only 79.3 GB free at .` and `Processing log:
  <summary page URL>`. All the cameras share the disk, so the server gets at most
  one such message per hour. The time of the last delivered message is kept in
  `DATA_PROCESSING_ROOT/disk_space_slack_alert.state`; a failed POST (curl
  gives up after 30 s) is not counted, so a later warning tries again, once per
  run of `combine_reports.sh`.
- **Processing stopped - disk full** (`combine_reports.sh`, `upload.py3`): below
  the hard limit (`WARN_ON_LOW_DISK_SPACE_HARDLIMIT_KB`, default 5 GB, or when
  btrfs metadata is exhausted) `upload.py3` refuses every new upload, so no run
  starts and nothing reaches the processing logs. Each run of
  `combine_reports.sh` asks `upload.py3 --check-disk-space` whether it would
  refuse an upload now (the same check, limits and message), and reports the
  changes, day or night: when uploads start being refused, a DISK FULL row,
  which describes no field, on the summary page of the half-night (the page is
  started if there is none yet), and a Slack message like
  `:rotating_light: *Processing stopped - disk full*: ERROR: server tau is out
  of disk space, only 0.0 GB free at /data_ssd/NMW-TexasTech/workdir - new
  uploads are refused. Free disk space: this is resolved only when the low disk
  space warning is gone too.`; when the check finds no problem at all again
  (free space at or above the soft limit, no btrfs warning or error), a
  RESOLVED row and a message like `:white_check_mark: *Disk space issue
  resolved*: INFO: server tau has sufficient free disk space available: 148.8
  GB at /data_ssd/NMW-TexasTech/workdir - new uploads are accepted.` Uploads
  are accepted again as soon as the free space is at or above the hard limit
  (and btrfs has no error), but that is not reported: a disk just above the
  hard limit is full again within minutes (a night of uploads takes about 200
  GB; on 2026-12-20 the disk went from 4.9 to 5.4 GB free in 3 minutes and
  that used to be announced as resolved). It is only recorded, as reopened,
  and the processing logs of the fields carry the low disk space warning
  again. A disk that is full again after the check had said accepted for an
  hour or more gets a new DISK FULL; within the hour it is the same episode,
  the free space wobbling around the hard limit. The Slack messages link the
  summary page. The summary page and Slack each keep, in
  `DATA_PROCESSING_ROOT/disk_full_summary_row.state` and
  `disk_full_slack_alert.state`, whether a disk full episode is open (full or
  reopened, with the time) or resolved; RESOLVED is reported once per episode.
  The state files are replaced through a temporary file, so a write that fails
  on a full disk keeps the previous state. A report is recorded before it is
  made, so nothing is reported when even that small file cannot be written; a
  report that fails (Slack unreachable, summary page not writable) is taken
  back and tried again in a later run while the condition lasts.
- **Bright candidate** (`autoprocess.sh`): an e-mail to
  `CURL_USERNAME_URL_TO_EMAIL_KIRX` for a new candidate brighter than magnitude
  9.5 that is not found in the catalogs.
- **Fields left out of the combined list** (`combine_reports.sh`): an e-mail to
  `CURL_USERNAME_URL_TO_EMAIL_KIRX` (oversized report, unparsable candidate list,
  too many candidates, report body that cannot be extracted), once per results
  directory.

# Optional: TNS (Transient Name Server) transient matching
The pipeline can cross-match each transient candidate against transients registered on the
[Transient Name Server](https://www.wis-tns.org/) within the last 30 days. Matched candidates are
flagged as `known_transient` in the combined reports (see
[`filter_report_json_format.md`](filter_report_json_format.md)).

This requires TNS API credentials, which must be exported from `local_config.sh` so that VaST sees
them in the environment. Add the following to `local_config.sh`:
````
# TNS (https://www.wis-tns.org/) credentials for known-transient matching.
# Obtain your numeric bot/user ID and name from https://www.wis-tns.org/user
export TNS_ID="123456"           # required: numeric TNS bot/user ID
export TNS_NAME="your_tns_bot"   # required: TNS bot/user name
#export TNS_TYPE="user"          # optional: "user" (default) or "bot"
````
Both `TNS_ID` and `TNS_NAME` are required; `TNS_TYPE` defaults to `user`. They are passed to TNS as a
`tns_marker` User-Agent header, so the ID and name must belong to a real TNS account.

If either `TNS_ID` or `TNS_NAME` is unset, TNS matching is silently skipped (no error) -- VaST simply
does not download or cross-match the TNS list, and no candidate is classified as `known_transient` via
TNS. When both are set, VaST's `transient_factory_test31.sh` fetches the list via
`lib/update_tns_transients_list.sh` and caches it for 30 minutes (shared across all fields of a run) to
respect the TNS rate limit.

# Alternatively
The [scientific test runner](tests/run_science_test.py) creates a fresh private
copy, runs [unmw_selftest.sh](unmw_selftest.sh), and retains logs and processing
results there. Run it as an ordinary user, never against a deployment:

```bash
python3 tests/run_science_test.py /tmp/unmw-science-results-NEW
```

The destination must not exist and must be outside the checkout. The runner
does not copy deployment configuration, monitoring registries or credentials.
It uses a dummy observer code, no AAVSO submission hooks, loopback-only test
servers, and a 60-minute overall deadline. The self-test will refuse a direct
invocation outside this private copy.
Its disposable sthttpd build explicitly uses the test Python and RAR tool paths.
An HTTP CGI preflight checks the selected interpreter, required Python imports
and native RAR executable before building VaST or downloading scientific data;
the optional `rarfile` module is not required by this check.
The testing script relies on external services for plate solving and accessing
the [UCAC5](https://cdsarc.cds.unistra.fr/viz-bin/Cat?I/340) catalog, which is fine for testing but might be too slow or
unreliable for production. After initial testing, users are encouraged to
install local copies of [UCAC5](https://cdsarc.cds.unistra.fr/viz-bin/Cat?I/340)
(you may place its files at `uploads/ucac5` or `$HOME/ucac5`) and [astrometry.net code](https://github.com/dstndstn/astrometry.net) (and its associated [index files](http://data.astrometry.net/)).

## Notes for maintainers

### Automated tests

Install runtime requirements and `requirements-test.txt` into a **user-owned
virtual environment**. Run `python -m pytest` (not just `test_python.py`) as a
non-root user. Apache plus its CGI/authentication modules, `htpasswd`, `rar`,
`unrar`, `default.sfx`, `unzip` and `file` are required for the full suite.
`bash tests/install_rar.sh /tmp/unmw-rar-tools-NEW` installs the newest RAR
release from rarlab.com privately; add its `rar/` directory to `PATH`.
`rarfile` remains optional: install it to test that backend, or leave it absent
to exercise the native fallback throughout the complete suite.

For JUnit, branch coverage (including subprocesses), HTML coverage and Apache
logs, run:

```bash
bash tests/run_ci_tests.sh /absolute/path/to/venv/bin/python /tmp/unmw-unit-results-NEW absent
# Use "present" instead when rarfile is installed in that environment.
```

Ubuntu CI covers Python 3.9–3.14 with `rarfile`, a separate clean 3.14 job
without it, and an advisory 3.15 job. WSL also runs the complete suite as an
unprivileged user. CI executes these tests in a network namespace with only
loopback enabled: neither Python nor native child processes can contact AAVSO
or any other external service. Local pytest also blocks external Python
connections, but does not create that OS-level boundary; the Apache tests
replace only the scientific processor with an extraction-only stand-in.

Real-camera archive fixtures were sourced from this machine; provenance and
checksums are in [tests/fixtures/README.md](tests/fixtures/README.md). Tests
verify whole-archive rejection for unsafe paths, HTML escaping, authentication,
private-file denials, body limits and non-executable uploads. Identical image
uploads and retries after failure remain permitted; distinct exposure filenames
from the same field/night are processed independently. Queue/worker, coordinate
CGI and fastplot tests use private storage and stub external scientific tools.
The notification tests (`tests/test_roof_closed_alert.py`,
`tests/test_disk_space_slack_alert.py`) run `autoprocess.sh`
and `combine_reports.sh` with a stand-in VaST factory, put a fake `curl` first in
`PATH` and point `SLACK_WEBHOOK_URL_TEAM` at a loopback dummy, so they cannot
post to Slack even outside the CI network namespace; do the same in any new
test that can reach a notification.

Unexpected skips fail CI. Only library-specific tests may skip in a deliberately
`rarfile`-absent job. JSON-schema validation is mandatory, fatal Python lint
covers every `.py`/`.py3` source, and FWHM regression tests call the same helper
as the production report generator. Coverage collection itself fails if real
CGI subprocess data or branch data disappears; the percentage is reported, not
yet enforced as a minimum. This is not complete scientific-path coverage.

The separate scientific suite retains the existing 3.9/3.11/3.12/3.13 matrix
and uses remote plate-solving/catalog services. It uses the latest VaST and
sthttpd (the default branch on GitHub) and the newest RAR release, as a new
deployment would; the commits tested are recorded in `vast-revision.txt` and
`sthttpd-revision.txt` among the results. `tests/dependencies.env` keeps the
SHA256 of the camera archive and of the large legacy nova dataset. Both archives are
downloaded by `tests/fetch_fixture.sh`, which accepts a file only from the first
mirror that serves the pinned content (an HTTP error page or a wrong checksum
means the next mirror, never a saved archive). The dataset's checksum is also
recorded with the artifacts. Workflows retain logs on failure. Push/manual
triggers and deployment acceptance policy are unchanged.

- **Test datasets** (e.g. `NMW-STL__find_Neptune_test`, `NMW-TexasTech__*`)
  are downloaded on demand by VaST's `util/examples/test_vast.sh` from
  `http://tau.kirx.net/vast_test_data/<name>.tar.bz2`. To add a new test
  dataset, create the tarball and place it in that hosting directory
  (`/var/www/tau.kirx.net/htdocs/vast_test_data/` on the tau server); the
  test scripts unpack it into the parent directory beside the vast checkout.

- **Cross-repo string contracts**: several markers in the VaST-produced
  `transient_report/index.html` are grepped by the unmw scripts here
  (`combine_reports.sh`, `autoprocess.sh`) and by `filter_report.py` - for
  example `Processing fields`, `Processing complete!`,
  `printCandidateNameWithAbsLink`, `The object was found in`,
  `mag brighter than the`, `Last  image` (two spaces), `Angular distance between the
  image centers` and `Field altitude during imaging:` (the Pointing.Offset and
  Altitude columns of the summary page). The Azimuth column reads
  `Field azimuth during imaging:` for the same image as the lowest altitude.
  Older reports fall back to the `CENTAZ`/`OBJCTAZ` header card that dark frame
  subtraction (`util/ccd/ms`) logs as `Exploring image header: <path>` followed
  by `Record N: "<card>" status=0` lines. Without an azimuth for that image the
  column stays blank. New VaST reports work without dark subtraction.
  Stuck-camera detection uses `camera is stuck` / `stuck camera` on a line
  containing `ERROR`. The closed-roof
  alert (see "Notifications") relies on a line containing both `ERROR` and
  `OBSERVATORY ROOF CLOSED` (case-sensitive; no other VaST message contains that
  phrase, and the other roof-related VaST errors deliberately do not), on the
  `CAMERA_SETTINGS= <camera>` line of the processing parameters (the camera),
  on `Processing fields <FIELD> <br>` (the field) and on the first
  `Last  image: <JD> <DD.MM.YYYY> <HH:MM:SS.sss> UTC` line (the frame JD and
  time; for a successful run, the newest image, which re-arms the alert).
  `unmw_selftest.sh` even depends on the exact misspelling
  `too few refereence images`. If any
  of these strings is changed on the VaST side, the corresponding consumer
  here must be updated in step (and vice versa). When adding an ATTENTION/NOTE
  line, keep the phrases `The object was`, `found in`, `not found` out of it -
  they are parser anchors.

- **New non-CGI scripts** added to the repo root execute as CGI unless denied.
  Two things are needed, and the second is the one that actually protects you:

  1. Add the file to the deny list in `.htaccess`, following the existing
     `FilesMatch` blocks.
  2. Add a `GATEWAY_INTERFACE` guard to the file itself, at the top, before
     any third-party import and before any work. Shell:

     ````sh
     if [ -n "${GATEWAY_INTERFACE:-}" ] || [ -n "${REQUEST_METHOD:-}" ]; then
         printf 'Content-Type: text/plain\n\nERROR: this script must not be run as CGI\n'
         exit 1
     fi
     ````

     Python:

     ````python
     if os.environ.get('GATEWAY_INTERFACE') or os.environ.get('REQUEST_METHOD'):
         sys.stdout.write('Content-Type: text/plain\n\n'
                          'ERROR: this script must not be run as CGI\n')
         sys.exit(1)
     ````

  Step 1 alone is **not** sufficient. `.htaccess` is read only if the vhost
  grants the authority; with the Apache default `AllowOverride None` the file
  is ignored entirely, every `Require all denied` in it is silently inert, and
  `SetHandler cgi-script` still executes the script. Whether that authority is
  granted is server configuration this repository does not control and cannot
  verify, so the in-script guard is the authoritative defence and `.htaccess`
  is belt and braces. To grant the authority:

  ````apache
  <Directory "/var/www/example.net/cgi-bin">
      AllowOverride AuthConfig Options=ExecCGI
      Options ExecCGI FollowSymLinks
      SetHandler cgi-script
      Require all granted
  </Directory>
  ````

  `AuthConfig` is what permits the `Require` directives - they belong to that
  override class, **not** to `Limit`, which covers only the obsolete Apache 2.2
  `Order`/`Allow`/`Deny` - and `Options=ExecCGI` permits the `Options` line.
  Granting `Limit` instead of `AuthConfig` makes every `Require` here illegal
  and Apache answers 500 to every request in the tree. Never put `<Directory>`, `<DirectoryMatch>` or
  `AllowOverride` into `.htaccess` itself - they are legal only in
  server/vhost context and Apache answers **500 to every request** in that
  tree if it finds them there. `apachectl configtest` does not catch that,
  because `.htaccess` is parsed per request, so verify with a real HTTP
  request after any change:

  ````sh
  # expect 404, not 500 - proves .htaccess parses
  curl -s -o /dev/null -w '%{http_code}\n' http://HOST/cgi-bin/unmw/no_such_file
  # expect 403 - proves the deny rules are actually in force
  curl -s -o /dev/null -w '%{http_code}\n' http://HOST/cgi-bin/unmw/combine_reports.sh
  ````
