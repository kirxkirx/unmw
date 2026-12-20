#!/usr/bin/env bash
# Install into a NEW, caller-owned directory, never overwrite the system RAR.
set -euo pipefail
if [[ -n ${GATEWAY_INTERFACE:-}${REQUEST_METHOD:-} ]]; then
 echo 'ERROR: not a CGI' >&2
 exit 1
fi
[[ $# == 1 ]] || exit 2
test_tools=$1
mkdir -m 700 -- "$test_tools"
test_tools=$(cd -- "$test_tools" && pwd)
# The newest RAR for Linux x64 that the rarlab download page links (a beta
# has a letter in its number and is left out). Not pinned: the tests use the
# release a new installation would get.
download_page=$(curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location \
 --connect-timeout 10 --max-time 60 --retry 2 \
 https://www.rarlab.com/download.htm)
rar_file=$(printf '%s\n' "$download_page" | grep -o 'rarlinux-x64-[0-9][0-9]*\.tar\.gz' | sort -u -V | tail -n 1 || true)
if [[ -z $rar_file ]]; then
 echo 'ERROR: https://www.rarlab.com/download.htm links no rarlinux-x64-NNN.tar.gz' >&2
 exit 1
fi
echo "Installing RAR from https://www.rarlab.com/rar/$rar_file"
# https only, redirects included: nothing checks the download but the
# connection it came over, and it is run right away
curl --proto '=https' --proto-redir '=https' --fail --location --connect-timeout 10 --max-time 120 --retry 2 \
 "https://www.rarlab.com/rar/$rar_file" -o "$test_tools/rar.tar.gz"
# Not checked against anything (the newest release is not known in advance),
# but recorded, so a run can be traced to the exact file
sha256sum "$test_tools/rar.tar.gz"
tar -xzf "$test_tools/rar.tar.gz" -C "$test_tools" rar/rar rar/unrar rar/default.sfx
"$test_tools/rar/rar"
