#!/usr/bin/env bash
# Static Compose validation for Earthquake Hub Commons.
#
# Renders every tracked Compose file with the committed placeholder values in
# .env.example (plus a fixture of fake, digest-pinned image references) and
# fails on errors or warnings. Covers shared tags, overrides and release pins.
# It never reads a real .env file, pulls or builds images, starts containers,
# or connects to a server.
#
# Usage (from anywhere in the repository):
#   bash .github/scripts/validate-compose.sh
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: keep paths as written.

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

ENV_EXAMPLE=.env.example
PINNED_FIXTURE=.github/scripts/fixtures/pinned-images.env
PROD_FILE=docker-compose.yml
TEST_FILE=docker-compose.dep-test.yml
COMPOSE_FILES=("$PROD_FILE" "$TEST_FILE")

failures=0
fail() {
  echo "::error::$*"
  failures=$((failures + 1))
}

# Windows Python and Docker need C:/... paths; elsewhere this is a no-op.
host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi
}

find_python() {
  local candidate
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
      "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

# A moving tag can point at a different image tomorrow: no digest, and either
# no tag at all or one of the aliases the image-tag policy moves.
is_moving_ref() {
  local ref=$1 last
  [[ $ref == *@sha256:* ]] && return 1
  last=${ref##*/}
  [[ $last != *:* || $last == *:latest || $last == *:stable || $last == *:dev || $last == *:staging ]]
}

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

mapfile -t names < <(grep -ohE '\$\{[A-Za-z_][A-Za-z0-9_]*' "${COMPOSE_FILES[@]}" | sed 's/^\${//' | sort -u)

# Variables exported in the calling shell override env files; drop them so the
# result depends only on the committed fixtures.
unset "${names[@]}" COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_PROFILES 2>/dev/null || true

# Only used to render Compose in this process. Deployments supply their own password.
export PG_PASSWORD=ci-render-only

echo "== Every variable the Compose files read is listed in ${ENV_EXAMPLE}"
missing=0
for name in "${names[@]}"; do
  if ! grep -qE "^[[:space:]]*#?[[:space:]]*${name}=" "$ENV_EXAMPLE"; then
    fail "${name} is used by a Compose file but not listed in ${ENV_EXAMPLE} (add it; comment it out if it is optional)"
    missing=$((missing + 1))
  fi
done
[[ $missing -eq 0 ]] && echo "   ok: ${#names[@]} variables"

for file in "${COMPOSE_FILES[@]}"; do
  app_tag=
  [[ $file == "$PROD_FILE" ]] && app_tag=staging
  echo "== ${file}: render with ${ENV_EXAMPLE} (app tag: ${app_tag:-default})"
  if EHUB_APP_TAG=$app_tag docker compose -f "$file" --env-file "$ENV_EXAMPLE" config --format json >"$work/$file.json" 2>"$work/$file.err"; then
    if grep -qiE 'level=warn|^WARN' "$work/$file.err"; then
      sed 's/^/   /' "$work/$file.err"
      fail "${file}: Compose printed warnings (usually a variable that ${ENV_EXAMPLE} does not set)"
    else
      echo "   ok"
    fi
  else
    sed 's/^/   /' "$work/$file.err"
    fail "${file}: docker compose config failed"
    continue
  fi

  # Report moving default tags without failing: production still uses them
  # until a pinned baseline is approved.
  while read -r image; do
    [[ -n $image ]] || continue
    if is_moving_ref "$image"; then
      echo "::notice::${file}: default image '${image}' is a moving tag; pin it per environment (docs/deployment-runbook.md, Image inputs)"
    fi
  done < <(EHUB_APP_TAG=$app_tag docker compose -f "$file" --env-file "$ENV_EXAMPLE" config --images 2>/dev/null)
done

echo "== Image inputs: the pinned references in ${PINNED_FIXTURE} replace the defaults"
for file in "${COMPOSE_FILES[@]}"; do
  if ! images="$(docker compose -f "$file" --env-file "$ENV_EXAMPLE" --env-file "$PINNED_FIXTURE" config --images 2>"$work/pinned.err")"; then
    sed 's/^/   /' "$work/pinned.err"
    fail "${file}: docker compose config failed with ${PINNED_FIXTURE}"
    continue
  fi
  pinned_ok=1
  while IFS='=' read -r key value; do
    [[ -z $key || $key == \#* ]] && continue
    value=${value%$'\r'}
    if ! grep -qxF "$value" <<<"$images"; then
      fail "${file}: ${key} did not reach a service image (expected ${value})"
      pinned_ok=0
    fi
  done <"$PINNED_FIXTURE"
  [[ $pinned_ok -eq 1 ]] && echo "   ok: ${file}"
done

echo "== Application tag and component override precedence"
backend_repo=ghcr.io/upri-earthquake/earthquake-hub-backend
frontend_repo=ghcr.io/upri-earthquake/earthquake-hub-frontend

check_selection() {
  local file=$1 expected_backend=$2 expected_frontend=$3
  shift 3
  local images expected
  images="$(env "$@" docker compose -f "$file" --env-file "$ENV_EXAMPLE" config --images)" || {
    fail "${file}: could not render image selection"; return
  }
  for expected in "$expected_backend" "$expected_frontend"; do
    grep -qxF "$expected" <<<"$images" || fail "${file}: missing expected image $expected"
  done
}

if docker compose -f "$PROD_FILE" --env-file "$ENV_EXAMPLE" config --quiet 2>"$work/required.err"; then
  fail "Standard Compose must require a shared tag or a backend image"
elif ! grep -q 'ehub-backend' "$work/required.err"; then
  fail "Unexpected error rendering standard Compose without a backend selection"
fi
check_selection "$PROD_FILE" "$backend_repo:staging" "$frontend_repo:staging" EHUB_RELEASE=staging
check_selection "$PROD_FILE" "$backend_repo:dev" "$frontend_repo:dev" EHUB_RELEASE=staging EHUB_APP_TAG=dev
check_selection "$PROD_FILE" "$backend_repo:v1" "$frontend_repo:dev" EHUB_RELEASE=dev "EHUB_BACKEND_IMAGE=$backend_repo:v1"
check_selection "$TEST_FILE" "$backend_repo:dev" "$frontend_repo:dev"
check_selection "$PROD_FILE" "$backend_repo:v1" "$frontend_repo:latest" "EHUB_BACKEND_IMAGE=$backend_repo:v1"
for file in "${COMPOSE_FILES[@]}"; do
  check_selection "$file" "$backend_repo:staging" "$frontend_repo:staging" EHUB_APP_TAG=staging
  check_selection "$file" "$backend_repo:staging" "$frontend_repo:v2" EHUB_APP_TAG=staging "EHUB_FRONTEND_IMAGE=$frontend_repo:v2"
  check_selection "$file" "$backend_repo:v1" "$frontend_repo:staging" EHUB_APP_TAG=staging "EHUB_BACKEND_IMAGE=$backend_repo:v1"
done

echo "== check-backend-image.sh accepts pinned PostgreSQL images and rejects unset, moving and MongoDB ones"
check_image() { # expect (pass|fail), env file, optional EHUB_BACKEND_IMAGE value
  local expect=$1 env_file=$2 value=${3:-} result=pass
  if [[ -n $value ]]; then
    EHUB_BACKEND_IMAGE=$value bash .github/scripts/check-backend-image.sh "$env_file" >"$work/check.out" 2>&1 || result=fail
  else
    bash .github/scripts/check-backend-image.sh "$env_file" >"$work/check.out" 2>&1 || result=fail
  fi
  if [[ $result != "$expect" ]]; then
    sed 's/^/   /' "$work/check.out"
    fail "check-backend-image.sh: expected ${expect} for ${value:-the value in ${env_file}}"
    return 1
  fi
}
legacy_digest="$(grep -m1 -E '^sha256:' .github/scripts/legacy-backend-images.txt | cut -d' ' -f1)"
image_checks_ok=1
check_image fail "$ENV_EXAMPLE" || image_checks_ok=0
check_image pass "$PINNED_FIXTURE" || image_checks_ok=0
check_image fail "$ENV_EXAMPLE" "${backend_repo}:latest" || image_checks_ok=0
check_image fail "$ENV_EXAMPLE" "${backend_repo}:latest@${legacy_digest}" || image_checks_ok=0
# Pinned overrides exercise the Compose preflight without registry access.
pinned_backend="$(sed -n 's/^EHUB_BACKEND_IMAGE=//p' "$PINNED_FIXTURE")"
for file in "${COMPOSE_FILES[@]}"; do
  EHUB_BACKEND_IMAGE="$pinned_backend" bash .github/scripts/check-backend-image.sh --compose "$file" "$ENV_EXAMPLE" ||
    fail "${file}: Compose preflight rejected the pinned fixture"
done
[[ $image_checks_ok -eq 1 ]] && echo "   ok: fixture passes; unset, :latest and a MongoDB digest are rejected"

echo "== Deployment identity is required and reaches both app containers"
for file in "${COMPOSE_FILES[@]}"; do
  if EHUB_DEPLOYMENT_ENV='' EHUB_APP_TAG=staging docker compose -f "$file" --env-file "$ENV_EXAMPLE" config --quiet 2>"$work/required.err"; then
    fail "${file}: Compose accepted an empty EHUB_DEPLOYMENT_ENV"
  elif ! grep -q 'EHUB_DEPLOYMENT_ENV' "$work/required.err"; then
    fail "${file}: expected a missing deployment identity error"
  fi
done

echo "== Backend variables: ${TEST_FILE} matches ${PROD_FILE}; database setup is explicit"
if [[ -s "$work/$PROD_FILE.json" && -s "$work/$TEST_FILE.json" ]]; then
  if py="$(find_python)"; then
    if "$py" - "$(host_path "$work/$PROD_FILE.json")" "$(host_path "$work/$TEST_FILE.json")" <<'PY'; then
import json
import sys

SERVICES = {
    "docker-compose.yml": ("ehub-backend", "ehub-postgres"),
    "docker-compose.dep-test.yml": ("earthquake-hub-backend-dep-test", "ehub-postgres-dep-test"),
}
DB_KEYS = ("PG_HOST", "PG_PORT", "PG_DATABASE", "PG_USER", "PG_PASSWORD")

rendered = {}
for label, path in zip(SERVICES, sys.argv[1:3]):
    with open(path, encoding="utf-8") as fh:
        rendered[label] = json.load(fh)

errors = []
backend_env = {}
for label, (backend, postgres) in SERVICES.items():
    services = rendered[label]["services"]
    if backend not in services or postgres not in services:
        errors.append(f"{label}: missing backend or PostgreSQL service")
        continue
    if any("upload-permissions" in name or "backend-migrate" in name for name in services):
        errors.append(f"{label}: setup jobs must run outside Compose startup")
    b_env = services[backend].get("environment") or {}
    pg_env = services[postgres].get("environment") or {}
    backend_env[label] = b_env
    for key in DB_KEYS:
        if key not in b_env:
            errors.append(f"{label}: {backend} does not set {key}")
    for key, pg_key in (("PG_DATABASE", "POSTGRES_DB"), ("PG_USER", "POSTGRES_USER"),
                        ("PG_PASSWORD", "POSTGRES_PASSWORD")):
        if b_env.get(key) != pg_env.get(pg_key):
            errors.append(f"{label}: backend and PostgreSQL must agree on {key}")
    frontend = backend.replace("backend", "frontend")
    f_env = services.get(frontend, {}).get("environment", {})
    if b_env.get("EHUB_DEPLOYMENT_ENV") != "development" or f_env.get("EHUB_DEPLOYMENT_ENV") != "development":
        errors.append(f"{label}: both app containers must receive deployment identity")
    for key, default in (("REACT_APP_BACKEND", "/api"), ("REACT_APP_FDSNWS", "/fdsnws"),
                         ("REACT_APP_RINGSERVER_WS", "/ringserver/datalink")):
        if f_env.get(key) != default:
            errors.append(f"{label}: {key} must default to {default}")
    dependencies = services[backend].get("depends_on") or {}
    if b_env.get("PG_HOST") != postgres or dependencies.get(postgres, {}).get("condition") != "service_healthy":
        errors.append(f"{label}: backend must use and wait for {postgres}")
    health = services[backend].get("healthcheck") or {}
    probe = health.get("test") or []
    if health.get("disable") or not any("http://127.0.0.1:5000/ready" in arg for arg in probe):
        errors.append(f"{label}: {backend} must check the local readiness endpoint")
    host = b_env.get("PG_HOST")
    if host and host not in services:
        errors.append(f"{label}: PG_HOST={host} is not a service in this file")

if len(backend_env) == len(SERVICES):
    prod_env, test_env = (set(env) for env in backend_env.values())
    missing = sorted(prod_env - test_env)
    if missing:
        errors.append("backend variables in docker-compose.yml but not in docker-compose.dep-test.yml: " + ", ".join(missing))

for error in errors:
    print(f"::error::{error}")
if errors:
    sys.exit(1)
print(f"   ok: {len(prod_env)} production backend variables are also in the deployment-test file;"
      " normal startup has no setup jobs")
PY
      :
    else
      failures=$((failures + 1))
    fi
  elif [[ ${CI:-} == true ]]; then
    fail "python3 is not installed; cannot compare backend variables"
  else
    echo "   SKIPPED: no Python 3 found (CI runs this check)"
  fi
else
  fail "cannot compare backend variables: a Compose file did not render"
fi

if [[ $failures -gt 0 ]]; then
  echo "Compose validation: ${failures} problem(s) found"
  exit 1
fi
echo "Compose validation: all checks passed"
