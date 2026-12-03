#!/usr/bin/env bash
# Install the database backup and restore-drill timers on the Docker host.
#
# Run as root from the commons checkout the stack runs from:
#
#   sudo ./backups/install.sh               install, or update after moving the checkout
#   sudo ./backups/install.sh --uninstall   remove the timers and commands; keeps the
#                                           backups and /etc/ehub-backup/backup.env
#
# Installing:
#   - creates /etc/ehub-backup/backup.env from backup.env.example, if it doesn't exist;
#   - creates the backup folder (EHUB_BACKUP_DIR, default /var/backups/ehub), mode 700;
#   - links /usr/local/sbin/ehub-backup and /usr/local/sbin/ehub-restore-drill to the
#     scripts in this checkout, so a git pull here updates them;
#   - installs and starts ehub-backup.timer (every 30 minutes) and
#     ehub-restore-drill.timer (monthly).
#
# Procedures: docs/deployment-runbook.md, section 11.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
config_dir=/etc/ehub-backup
config="$config_dir/backup.env"
bin_dir=/usr/local/sbin
unit_dir=/etc/systemd/system
units=(ehub-backup.service ehub-backup.timer ehub-restore-drill.service ehub-restore-drill.timer)
timers=(ehub-backup.timer ehub-restore-drill.timer)

fail() {
  echo "install.sh: $*" >&2
  exit 1
}

[[ $EUID -eq 0 ]] || fail "run as root: sudo $0 ${*}"
command -v systemctl >/dev/null || fail "systemd is required"

if [[ ${1:-} == --uninstall ]]; then
  systemctl disable --now "${timers[@]}" 2>/dev/null || true
  for unit in "${units[@]}"; do rm -f "$unit_dir/$unit"; done
  rm -f "$bin_dir/ehub-backup" "$bin_dir/ehub-restore-drill"
  systemctl daemon-reload
  echo "Removed the timers and commands. Kept the backups and ${config}."
  exit 0
elif [[ -n ${1:-} ]]; then
  fail "unknown option: $1 (use --uninstall, or no option to install)"
fi

command -v docker >/dev/null || fail "docker is not installed"
command -v flock >/dev/null || fail "flock is not installed (package util-linux)"
for script in ehub-backup.sh ehub-restore-drill.sh; do
  [[ -x $script_dir/$script ]] || fail "$script_dir/$script is not executable (chmod +x it, or check out with core.fileMode)"
done

install -d -m 700 "$config_dir"
if [[ ! -f $config ]]; then
  install -m 600 "$script_dir/backup.env.example" "$config"
  echo "Created ${config}. Review it, and add the uptime-monitor URLs if you use one."
fi

# shellcheck source=/dev/null
backup_dir="$(. "$config" && echo "${EHUB_BACKUP_DIR:-/var/backups/ehub}")"
install -d -m 700 "$backup_dir"

ln -sfn "$script_dir/ehub-backup.sh" "$bin_dir/ehub-backup"
ln -sfn "$script_dir/ehub-restore-drill.sh" "$bin_dir/ehub-restore-drill"

for unit in "${units[@]}"; do
  install -m 644 "$script_dir/systemd/$unit" "$unit_dir/$unit"
done
systemctl daemon-reload
systemctl enable --now "${timers[@]}"

cat <<EOF

Installed. Backups go to ${backup_dir}.

Next:
  1. Take the first backup now and check it:   sudo ehub-backup
  2. Run a restore drill against it:            sudo ehub-restore-drill
  3. See when the timers run next:              systemctl list-timers 'ehub-*'
EOF
