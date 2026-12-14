#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 3 || ( $3 != ro && $3 != rw ) ]]; then
    printf 'Usage: %s <mountpoint> <expected-source> <ro|rw>\n' "$0" >&2
    exit 2
fi

# --mountpoint requires an exact mount, so a missing remote mount cannot
# pass by resolving to the local parent filesystem.
if ! mount=$(findmnt --noheadings --mountpoint "$1" --output SOURCE,OPTIONS); then
    printf 'Archive mount is missing at %s\n' "$1" >&2
    exit 1
fi
read -r source options <<< "$mount"
if [[ $source != "$2" || ,$options, != *",$3,"* ]]; then
    printf 'Archive mount source or access mode differs from the expected value.\n' >&2
    exit 1
fi
printf 'Archive mount source and access mode verified.\n'
