#!/usr/bin/env bash
set -euo pipefail

mode=${1:-}
if [[ $# -ne 1 || ( $mode != --check && $mode != --apply ) ]]; then
    printf 'Usage: %s --check|--apply (set SEISCOMP_ROOT, SEISCOMP_SERVICE_USER, SEISCOMP_HUB_API_ORIGIN)\n' "$0" >&2
    exit 2
fi

: "${SEISCOMP_ROOT:?Set the installed SeisComP root}"
: "${SEISCOMP_SERVICE_USER:?Set the account that runs SeisComP}"
: "${SEISCOMP_HUB_API_ORIGIN:?Set the private backend API origin}"
scripts_dir=$(cd "$(dirname "$0")" && pwd -P)
root=$(realpath "$SEISCOMP_ROOT")
python=$(command -v "${SEISCOMP_PYTHON:-python3}")

if [[ ! $root =~ ^/[a-zA-Z0-9/_.-]+$ || ! $scripts_dir =~ ^/[a-zA-Z0-9/_.-]+$ ||
      ! $SEISCOMP_SERVICE_USER =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ||
      ! $SEISCOMP_HUB_API_ORIGIN =~ ^https?://[a-zA-Z0-9.:-]+(/[a-zA-Z0-9_/-]*)?$ ]]; then
    printf 'Invalid service user, installation path, or private backend origin.\n' >&2
    exit 2
fi
id "$SEISCOMP_SERVICE_USER" >/dev/null
test -x "$root/bin/seiscomp"
test -d "$root/lib/python"

# The SeisComP SDK is built for a specific Python ABI.
export SEISCOMP_ROOT="$root"
export PYTHONPATH="$root/lib/python"
export LD_LIBRARY_PATH="$root/lib"
"$python" -c 'import seiscomp.client, seiscomp.datamodel, seiscomp.seismology'
if [[ $mode == --check ]]; then
    printf 'SeisComP SDK imports with %s. Target user and backend origin are set.\n' "$python"
    exit 0
fi

venv="$scripts_dir/.venv"
"$python" -m venv --system-site-packages "$venv"
"$venv/bin/python3" -m pip install -r "$scripts_dir/requirements.txt"
"$venv/bin/python3" -c 'import requests, seiscomp.client, seiscomp.datamodel, seiscomp.seismology'

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
units=(event-messaging-proxy.service pick-messaging-proxy.service)
for unit in "${units[@]}"; do
    sed -e "s|<user>|$SEISCOMP_SERVICE_USER|g" \
        -e "s|<seiscomp-root>|$root|g" \
        -e "s|<scripts-dir>|$scripts_dir|g" \
        -e "s|<python3-path>|$venv/bin/python3|g" \
        -e "s|<api-origin>|$SEISCOMP_HUB_API_ORIGIN|g" \
        "$scripts_dir/service-units/$unit.template" > "$work/$unit"
done
systemd-analyze verify "$work"/"${units[0]}" "$work"/"${units[1]}"
backup=$(sudo mktemp -d /var/backups/ehub-seiscomp-units.XXXXXX)
for unit in "${units[@]}"; do
    installed="/etc/systemd/system/$unit"
    if sudo test -f "$installed"; then
        sudo cp -p "$installed" "$backup/"
    fi
    sudo install -m 0644 "$work/$unit" "$installed"
done
printf 'Previous unit files saved to %s\n' "$backup"
sudo systemctl daemon-reload
sudo systemctl enable "${units[@]}"
sudo systemctl restart "${units[@]}"
sudo systemctl is-active "${units[@]}"
