#!/usr/bin/env bash
# Restore drill: prove that a backup restores.
#
# Restores a dump into a throwaway PostgreSQL container (the same image as the
# live database, with no network), checks the result, then removes the
# container. The live database is only read, to compare row counts.
#
# The drill passes when:
#   - pg_restore finishes without errors;
#   - knex_migrations has rows (its newest migration is compared with the live
#     database's; a difference is only reported, because a deploy since the
#     dump is the usual reason);
#   - every table in the live database exists in the restored copy, and no table
#     with 10 or more rows in the live database is empty in the restored copy.
#     Smaller differences are normal: the live database has moved on since the
#     dump (job_locks, for example, fills and empties all the time).
# With no file given, it also fails if the newest dump in recent/ is more than
# 24 hours old, because that means scheduled backups have stopped.
#
# Usage:
#   sudo ehub-restore-drill                what ehub-restore-drill.timer runs: newest dump in recent/
#   sudo ehub-restore-drill --pre-deploy   newest dump in pre-deploy/
#   sudo ehub-restore-drill <file.dump>    a specific dump
#
# Settings: /etc/ehub-backup/backup.env (see backup.env.example), or the file
# named by EHUB_BACKUP_CONFIG. Procedures: docs/deployment-runbook.md, section 11.
set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage:
  sudo ehub-restore-drill                newest dump in recent/ (what ehub-restore-drill.timer runs)
  sudo ehub-restore-drill --pre-deploy   newest dump in pre-deploy/
  sudo ehub-restore-drill <file.dump>    a specific dump
EOF
}
fail() {
  echo "ehub-restore-drill: FAILED: $*" >&2
  exit 1
}
warn() { echo "ehub-restore-drill: warning: $*" >&2; }

config="${EHUB_BACKUP_CONFIG:-/etc/ehub-backup/backup.env}"
if [[ -f $config ]]; then
  # shellcheck source=/dev/null
  . "$config"
fi
backup_dir="${EHUB_BACKUP_DIR:-/var/backups/ehub}"
pg_container="${EHUB_PG_CONTAINER:-ehub-postgres}"
ping_url="${EHUB_DRILL_PING_URL:-}"
fallback_image="postgis/postgis:18-3.6" # used only if the live container doesn't exist
drill=ehub-restore-drill
max_age_minutes=1440

newest() { # <folder>: the newest ehub-*.dump in it, or nothing
  find "$1" -maxdepth 1 -type f -name 'ehub-*.dump' -printf '%f\n' 2>/dev/null | sort -r | head -n 1
}

scheduled=false
case "${1:-}" in
"")
  scheduled=true
  file="$(newest "$backup_dir/recent")"
  [[ -n $file ]] || fail "no dump in ${backup_dir}/recent"
  dump="$backup_dir/recent/$file"
  if [[ -z $(find "$dump" -mmin -"$max_age_minutes") ]]; then
    fail "the newest dump (${dump}) is more than 24 hours old; scheduled backups have stopped. Check: systemctl status ehub-backup.timer"
  fi
  ;;
--pre-deploy)
  file="$(newest "$backup_dir/pre-deploy")"
  [[ -n $file ]] || fail "no dump in ${backup_dir}/pre-deploy"
  dump="$backup_dir/pre-deploy/$file"
  ;;
-h | --help)
  usage
  exit 0
  ;;
-*)
  usage >&2
  exit 2
  ;;
*)
  dump="$1"
  [[ -f $dump ]] || fail "no such file: ${dump}"
  ;;
esac
command -v docker >/dev/null || fail "docker is not installed"

live=false
if [[ $(docker inspect --format '{{.State.Running}}' "$pg_container" 2>/dev/null || true) == true ]]; then
  live=true
fi
image="$(docker inspect --format '{{.Config.Image}}' "$pg_container" 2>/dev/null || true)"
if [[ -z $image ]]; then
  image="$fallback_image"
  warn "container ${pg_container} doesn't exist; using ${image}"
fi

work="$(mktemp -d)"
cleanup() {
  docker rm -f "$drill" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
docker rm -f "$drill" >/dev/null 2>&1 || true # left over from an interrupted drill

echo "Restoring ${dump} into a throwaway ${image} container"
# Like ehub-postgres in docker-compose.yml, drop the image's PostGIS init script
# so the dump's own CREATE EXTENSION statements are what is tested. No network,
# so trust authentication reaches nothing outside the container.
docker run -d --name "$drill" --network none \
  -e POSTGRES_USER=drill -e POSTGRES_DB=drill -e POSTGRES_HOST_AUTH_METHOD=trust \
  --entrypoint sh "$image" \
  -c 'rm -f /docker-entrypoint-initdb.d/10_postgis.sh && exec docker-entrypoint.sh postgres' >/dev/null

# TCP check: the temporary server used during first-start init listens on the socket only.
ready=false
for _ in $(seq 1 90); do
  if docker exec "$drill" pg_isready -q -h 127.0.0.1 -U drill -d drill; then
    ready=true
    break
  fi
  sleep 2
done
[[ $ready == true ]] || fail "the throwaway database did not start; see: docker logs ${drill}"

docker exec -i "$drill" pg_restore -U drill -d drill --no-owner --no-privileges \
  --exit-on-error --single-transaction <"$dump" 2>"$work/restore.err" || {
  sed 's/^/  /' "$work/restore.err" >&2
  fail "pg_restore stopped with an error (above)"
}
echo "pg_restore: ok"

drill_sql() { docker exec -i "$drill" psql -U drill -d drill -AtqX -v ON_ERROR_STOP=1; }
live_sql() {
  # shellcheck disable=SC2016 # expanded inside the container, not here
  docker exec -i "$pg_container" sh -c 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -AtqX -v ON_ERROR_STOP=1'
}

migration_sql="SELECT count(*) || '|' || coalesce(max(name), '') FROM knex_migrations;"
# Exact row count of every table, one "schema.table|rows" line each.
count_sql="SELECT format('%I.%I', table_schema, table_name) || '|' ||
  (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text
FROM information_schema.tables
WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1;"

migrations="$(drill_sql <<<"$migration_sql" 2>"$work/sql.err")" || {
  sed 's/^/  /' "$work/sql.err" >&2
  fail "could not read knex_migrations from the restored copy (above)"
}
restored_count="${migrations%%|*}"
restored_latest="${migrations#*|}"
[[ $restored_count -gt 0 ]] || fail "knex_migrations is empty in the restored copy"
echo "Migrations in the restored copy: ${restored_count}, newest ${restored_latest}"

drill_sql <<<"$count_sql" >"$work/restored.txt"

if [[ $live != true ]]; then
  warn "container ${pg_container} isn't running, so the restored copy isn't compared with the live database"
  awk -F'|' '{ printf "  %-45s %10s rows\n", $1, $2 }' "$work/restored.txt"
else
  live_migrations="$(live_sql <<<"$migration_sql")"
  live_latest="${live_migrations#*|}"
  if [[ $live_latest != "$restored_latest" ]]; then
    warn "the live database's newest migration is ${live_latest}; was there a deploy after this dump?"
  fi

  live_sql <<<"$count_sql" >"$work/live.txt"
  echo "Row counts (restored copy / live database):"
  if ! awk -F'|' '
    NR == FNR { restored[$1] = $2; next }
    {
      if (!($1 in restored)) { printf "  MISSING %-45s %10s %10s\n", $1, "-", $2; bad++; next }
      status = ($2 + 0 >= 10 && restored[$1] + 0 == 0) ? "EMPTY  " : "ok     "
      if (status != "ok     ") bad++
      printf "  %s %-45s %10s %10s\n", status, $1, restored[$1], $2
    }
    END { exit (bad > 0) }' "$work/restored.txt" "$work/live.txt"; then
    fail "tables are missing or empty in the restored copy (marked above)"
  fi
fi

echo "Restore drill passed: ${dump}"

if [[ $scheduled == true && -n $ping_url ]]; then
  curl -fsS -m 10 --retry 3 -o /dev/null "$ping_url" ||
    warn "the drill passed but the uptime monitor could not be reached"
fi
