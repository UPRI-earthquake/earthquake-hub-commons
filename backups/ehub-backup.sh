#!/usr/bin/env bash
# Back up the Earthquake Hub PostgreSQL database to local disk.
#
# Each run writes a pg_dump custom-format file, checks that pg_restore can read
# it, then deletes the oldest files past the retention settings. The files go
# into EHUB_BACKUP_DIR (default /var/backups/ehub):
#
#   recent/      every scheduled run (every 30 minutes)   keep EHUB_KEEP_RECENT
#   daily/       the first scheduled dump of each day     keep EHUB_KEEP_DAILY
#   weekly/      the first scheduled dump of each week    keep EHUB_KEEP_WEEKLY
#   pre-deploy/  runs with --pre-deploy                   keep EHUB_KEEP_PRE_DEPLOY
#
# daily/ and weekly/ files are hard links to a recent/ file, so they take no
# extra space until that recent/ file is deleted. Times in file names are UTC.
#
# Usage:
#   sudo ehub-backup                        what ehub-backup.timer runs
#   sudo ehub-backup --pre-deploy [label]   before a deploy or other risky change,
#                                           e.g. --pre-deploy v1.4.0
#
# Settings: /etc/ehub-backup/backup.env (see backup.env.example), or the file
# named by EHUB_BACKUP_CONFIG. Procedures: docs/deployment-runbook.md, section 11.
set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage:
  sudo ehub-backup                        what ehub-backup.timer runs
  sudo ehub-backup --pre-deploy [label]   before a deploy or other risky change, e.g. --pre-deploy v1.4.0
EOF
}
fail() {
  echo "ehub-backup: $*" >&2
  exit 1
}

mode=scheduled
label=""
case "${1:-}" in
"") ;;
--pre-deploy)
  mode=pre-deploy
  label="${2:-}"
  if [[ -n $label && ! $label =~ ^[A-Za-z0-9._-]+$ ]]; then
    fail "the label may only contain letters, digits, dots, dashes and underscores"
  fi
  ;;
-h | --help)
  usage
  exit 0
  ;;
*)
  usage >&2
  exit 2
  ;;
esac

config="${EHUB_BACKUP_CONFIG:-/etc/ehub-backup/backup.env}"
if [[ -f $config ]]; then
  # shellcheck source=/dev/null
  . "$config"
fi
backup_dir="${EHUB_BACKUP_DIR:-/var/backups/ehub}"
pg_container="${EHUB_PG_CONTAINER:-ehub-postgres}"
keep_recent="${EHUB_KEEP_RECENT:-96}"
keep_daily="${EHUB_KEEP_DAILY:-14}"
keep_weekly="${EHUB_KEEP_WEEKLY:-8}"
keep_pre_deploy="${EHUB_KEEP_PRE_DEPLOY:-10}"
ping_url="${EHUB_BACKUP_PING_URL:-}"

for setting in keep_recent keep_daily keep_weekly keep_pre_deploy; do
  [[ ${!setting} =~ ^[1-9][0-9]*$ ]] || fail "${setting} must be a whole number of at least 1"
done
command -v docker >/dev/null || fail "docker is not installed"
command -v flock >/dev/null || fail "flock is not installed (package util-linux)"

mkdir -p "$backup_dir"/{recent,daily,weekly,pre-deploy}

# One backup at a time: the timer and a manual --pre-deploy run can overlap.
exec 9>"$backup_dir/.lock"
flock -w 600 9 || fail "another backup has held the lock for 10 minutes; giving up"

# Files left by a run that was killed mid-dump.
find "$backup_dir" -name '.*.partial' -mmin +60 -delete

running="$(docker inspect --format '{{.State.Running}}' "$pg_container" 2>/dev/null || true)"
[[ $running == true ]] || fail "container ${pg_container} is not running"

now="$(date -u +%s)"
stamp="$(date -u -d "@$now" +%Y%m%dT%H%M%SZ)"
if [[ $mode == pre-deploy ]]; then
  dest_dir="$backup_dir/pre-deploy"
  name="ehub-${stamp}${label:+-$label}.dump"
else
  dest_dir="$backup_dir/recent"
  name="ehub-${stamp}.dump"
fi
dest="$dest_dir/$name"
partial="$dest_dir/.${name}.partial"
trap 'rm -f "$partial"' EXIT

# pg_dump runs inside the container, so its version always matches the server.
# POSTGRES_USER and POSTGRES_DB are the container's own settings (PG_USER and
# PG_DATABASE in .env).
# shellcheck disable=SC2016 # expanded inside the container, not here
docker exec "$pg_container" sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' >"$partial" ||
  fail "pg_dump failed"
[[ -s $partial ]] || fail "pg_dump wrote an empty file"

toc="$(docker exec -i "$pg_container" pg_restore --list <"$partial")" ||
  fail "the new dump can't be read back with pg_restore; it was not kept"
entries="$(grep -cv '^;' <<<"$toc" || true)"

mv "$partial" "$dest"
sync "$dest"

if [[ $mode == scheduled ]]; then
  # Hard links, or a copy on file systems without them.
  keep_as() { [[ -e $1 ]] || ln "$dest" "$1" 2>/dev/null || cp -p "$dest" "$1"; }
  keep_as "$backup_dir/daily/ehub-$(date -u -d "@$now" +%Y%m%d).dump"
  keep_as "$backup_dir/weekly/ehub-$(date -u -d "@$now" +%G-W%V).dump"
fi

prune() { # <folder> <how many to keep>
  # File names start with a UTC timestamp, so name order is age order.
  find "$1" -maxdepth 1 -type f -name 'ehub-*.dump' -printf '%f\n' | sort -r |
    tail -n +"$(($2 + 1))" | while read -r old; do rm -f -- "$1/$old"; done
}
prune "$backup_dir/recent" "$keep_recent"
prune "$backup_dir/daily" "$keep_daily"
prune "$backup_dir/weekly" "$keep_weekly"
prune "$backup_dir/pre-deploy" "$keep_pre_deploy"

echo "Backup written: ${dest} ($(du -h "$dest" | cut -f1), ${entries} objects)"

if [[ $mode == scheduled && -n $ping_url ]]; then
  curl -fsS -m 10 --retry 3 -o /dev/null "$ping_url" ||
    echo "ehub-backup: warning: the backup succeeded but the uptime monitor could not be reached" >&2
fi
