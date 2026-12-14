#!/usr/bin/env bash
# Release checks use a pinned backend reference and run offline.
#   check-backend-image.sh [ENV_FILE]
# To check the effective backend of a stack, resolve its tag on the registry.
#   check-backend-image.sh --compose docker-compose.yml [ENV_FILE]
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LEGACY_LIST="${repo_root}/.github/scripts/legacy-backend-images.txt"
compose_file=
if [[ ${1:-} == --compose ]]; then
  compose_file=${2:?provide the standard or dep-test Compose file}
  shift 2
fi
env_file=${1:-${repo_root}/.env}

if [[ -n $compose_file ]]; then
  case ${compose_file##*/} in
    docker-compose.yml) service=ehub-backend ;;
    docker-compose.dep-test.yml)
      service=earthquake-hub-backend-dep-test
      env_file=${1:-${repo_root}/.dep-test.env} ;;
    *) echo "Unknown Commons Compose file: ${compose_file}" >&2; exit 1 ;;
  esac
  ref="$(docker compose --env-file "$env_file" -f "$compose_file" config --format json "$service" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$service")"
  value_from=$compose_file
  if [[ $ref != *@* ]]; then
    digest="$(docker buildx imagetools inspect "$ref" | awk '/^Digest:/ {print $2}')"
    ref="${ref}@${digest}"
  fi
elif [[ -n ${EHUB_BACKEND_IMAGE:-} ]]; then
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
