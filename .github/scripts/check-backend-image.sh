#!/usr/bin/env bash
# Pre-deployment check of EHUB_BACKEND_IMAGE, the backend image this Commons
# revision runs. It must be a pinned PostgreSQL backend image:
#   - set (Compose also refuses to start without it);
#   - pinned by digest: <image>:<tag>@sha256:<64 hex>, so it can't move;
#   - not a backend built before the move to PostgreSQL. Those images still
#     expect MongoDB; their digests are in legacy-backend-images.txt.
# A digest that passes is checked again at start-up: the migrate service fails,
# and the backend doesn't start, if the image has no PostgreSQL migrations.
#
# It only reads text: it doesn't pull images or contact a registry.
#
# Usage:
#   bash .github/scripts/check-backend-image.sh [ENV_FILE]   # default: the checkout's .env
# EHUB_BACKEND_IMAGE set in the shell is checked instead of the file's value,
# as Compose would use it.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LEGACY_LIST="${repo_root}/.github/scripts/legacy-backend-images.txt"
env_file=${1:-${repo_root}/.env} # an argument is relative to where you run the script

if [[ -n ${EHUB_BACKEND_IMAGE:-} ]]; then
  ref=$EHUB_BACKEND_IMAGE
  value_from="the shell environment"
elif [[ -f $env_file ]]; then
  ref="$(grep -E '^[[:space:]]*EHUB_BACKEND_IMAGE=' "$env_file" | tail -n 1 | cut -d= -f2- || true)"
  ref=${ref%$'\r'}
  ref=${ref#[\"\']}
  ref=${ref%[\"\']}
  value_from=$env_file
else
  echo "::error::${env_file} not found, and EHUB_BACKEND_IMAGE is not set in the shell"
  exit 1
fi

if [[ -z $ref ]]; then
  echo "::error::EHUB_BACKEND_IMAGE is not set in ${value_from}. Set it to a pinned PostgreSQL backend image (docs/deployment-runbook.md, section 4)."
  exit 1
fi

if [[ ! $ref =~ @(sha256:[0-9a-f]{64})$ ]]; then
  echo "::error::EHUB_BACKEND_IMAGE (${ref}) is not pinned by digest. Use <image>:<tag>@sha256:<digest> from the release record."
  exit 1
fi
digest=${BASH_REMATCH[1]}

legacy_tags="$(awk -v d="$digest" '$1 == d { print $2 }' "$LEGACY_LIST")"
if [[ -n $legacy_tags ]]; then
  echo "::error::EHUB_BACKEND_IMAGE (${ref}) is a MongoDB backend (published as ${legacy_tags}). This Commons revision needs a PostgreSQL backend image."
  exit 1
fi

echo "Backend image check passed: ${ref}"
