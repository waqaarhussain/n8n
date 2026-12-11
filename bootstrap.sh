#!/usr/bin/env bash
set -euo pipefail
if [[ $EUID -ne 0 ]]; then exec sudo bash "$0" "$@"; fi
apt-get update -qq
apt-get install -y git curl ca-certificates python3
if [[ ! -d /opt/waqaar-n8n/.git ]]; then
  if [[ -e /opt/waqaar-n8n ]]; then
    echo '/opt/waqaar-n8n already exists and is not this checkout. Nothing overwritten.' >&2
    exit 1
  fi
  git clone https://github.com/waqaarhussain/n8n.git /opt/waqaar-n8n
fi
if [[ ${1:-} == --restore && $# == 2 && -f $2/backup-format ]]; then
  [[ ! -f /opt/waqaar-n8n/.env ]] || { echo 'Restore requires a fresh target.' >&2; exit 1; }
  python3 /opt/waqaar-n8n/scripts/restore.py validate "$2"
  restore_commit=$(cat -- "$2/commit")
  [[ $restore_commit =~ ^[0-9a-f]{40}$ ]] || { echo 'Invalid backup Git revision.' >&2; exit 1; }
  [[ -z $(git -C /opt/waqaar-n8n status --porcelain --untracked-files=no) ]] || { echo 'Local source edits found. Nothing overwritten.' >&2; exit 1; }
  git -C /opt/waqaar-n8n fetch origin "$restore_commit"
  git -C /opt/waqaar-n8n checkout -B main "$restore_commit"
fi
exec bash /opt/waqaar-n8n/install.sh "$@"
