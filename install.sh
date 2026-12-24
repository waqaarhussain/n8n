#!/usr/bin/env bash
set -euo pipefail
if [[ $EUID -ne 0 ]]; then exec sudo bash "$0" "$@"; fi
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
restore_dir=''
if [[ ${1:-} == --restore && $# == 2 ]]; then
  restore_dir=$(readlink -f -- "$2")
elif [[ $# != 0 ]]; then
  echo 'Usage: install.sh [--restore /absolute/backup-directory]' >&2; exit 2
fi
source /etc/os-release
if [[ ${ID:-} != ubuntu || ${VERSION_ID:-} != 24.04 ]]; then
  echo 'This installer targets Ubuntu 24.04.' >&2; exit 1
fi
apt-get update -qq
apt-get install -y ca-certificates curl git python3 openssl
if ! command -v docker >/dev/null; then
  # Ubuntu-maintained Docker packages. Do not replace an existing Docker installation.
  apt-get install -y docker.io docker-compose-v2
fi
if ! docker compose version >/dev/null 2>&1; then
  echo 'Docker exists but Compose v2 is missing. Install the matching Compose plugin, then rerun.' >&2
  exit 1
fi
systemctl enable --now docker
if [[ -n $restore_dir ]]; then
  python3 scripts/restore.py stage "$restore_dir"
fi
install -d -m 750 -o root -g 1000 config
install -d -m 700 -o 1000 -g 1000 data
install -d -m 700 backups
if [[ ! -f .env ]]; then
  python3 scripts/environment.py
fi
chmod 600 .env
# Never source credentials as shell code.
if ! grep -q '^N8N_IMAGE=.*@sha256:' .env; then
  n8n_release=$(python3 scripts/environment.py --default-image)
  docker pull "$n8n_release" </dev/null
  image_ref=$(docker image inspect "$n8n_release" --format '{{index .RepoDigests 0}}')
  python3 scripts/environment.py --image "$image_ref"
fi
# These public source files are read-only mounts used by the non-root n8n user.
# A restore/checkout may have inherited a private umask.
chmod 0644 engine/fast-mail.cjs engine/weekly-ssh.cjs
docker compose config --quiet
docker compose build school-bridge </dev/null
if [[ -n $restore_dir ]]; then
  python3 scripts/restore.py database "$restore_dir"
  # Restore credentials first, then change only the public web endpoint.
  python3 scripts/environment.py --web
  python3 scripts/restore.py rehost "$restore_dir"
fi
# The wizard saves shared credentials; school-import selects the calendar later.
if [[ ! -f config/settings.json ]]; then
  docker compose -f compose.yml -f compose.setup.yml run --rm --no-deps --user 0:0 school-bridge python setup.py
fi
chmod 640 config/settings.json
chown root:1000 config/settings.json
install -m 755 scripts/n8n-live /usr/local/bin/n8n-live
python3 scripts/install-helper.py
printf '%s\n' "$PWD" > /etc/waqaar-n8n.path
if [[ ! -e /usr/local/bin/update-live ]]; then
  ln -s /usr/local/bin/n8n-live /usr/local/bin/update-live
elif [[ $(readlink -f /usr/local/bin/update-live) != /usr/local/bin/n8n-live ]]; then
  echo 'Existing update-live command kept. Use n8n-live update for this project.'
fi
ln -sf /usr/local/bin/n8n-live /usr/local/bin/n8n-setup
if grep -qx 'COMPOSE_PROFILES=https' .env; then
  docker compose pull caddy
fi
docker compose up -d --wait --wait-timeout 180
python3 scripts/install-telegram.py
if [[ -n $restore_dir ]]; then
  python3 scripts/onedrive_backup.py install --restore-pending
else
  python3 scripts/onedrive_backup.py install
fi
if [[ -z $restore_dir && ! -f config/telegram.json ]]; then
  python3 scripts/telegram.py setup
fi
if [[ -n $restore_dir ]]; then
  python3 scripts/finish.py --restored
else
  python3 scripts/finish.py
fi

