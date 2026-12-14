# Full n8n backup and migration

A project backup carries the working n8n stack, not a disk image of the operating
system or copies of remote VPSs. Keep the backup directory off the VPS you might
reset. The directory contains secrets; don't upload it to GitHub or chat.

## What carries over

- PostgreSQL: n8n owner/users and password hashes, workflow edits and publication
  state, encrypted credentials/API keys, execution history retained by n8n, stats
  and this project's pause/delivery settings.
- The matching `.env`: original n8n encryption key, database password, engine image
  digest, timezone and web settings. Restore never substitutes a new key.
- The entire `config/`: school/iCloud/OpenAI settings, selected calendar, Telegram
  bot token/chat configuration, VPS inventory and protected-host flags, restricted
  reboot SSH private/public keys and pinned remote SSH host keys.
- The entire `data/`: school event/mail deduplication and AI/OCR caches, Telegram
  subscriptions, command cursors, retry/delivery state and any configured work-bot
  state. A deleted work-bot config stays absent and is not re-enabled.
- The complete n8n data volume and, for HTTPS deployments, Caddy data/config
  volumes including certificates and renewal state.
- The saved Git revision. New-format snapshots include file checksums covering
  every config/data file and archive. The bootstrap restores that source revision
  before installation, so the bridge/helpers match the snapshot.

This restores only data still present at backup time. Logs already pruned by n8n,
external iCloud calendar contents and the remote servers themselves aren't local
backup data. Custom OS packages, other apps on the VPS and host firewall/DNS setup
are not part of this stack backup.

## Simplest option: personal OneDrive

Use `sudo n8n-live cloud-backup setup` once on the existing VPS. It guides Microsoft
sign-in/MFA, accepts a OneDrive folder link/path, encrypts with your recovery
password and verifies a first full upload. It then backs up daily at midnight UK
time, waiting for running workflows. Keep the recovery password outside the VPS.
See the README's automatic OneDrive backup section for commands and retention.

For a reset or a new Ubuntu 24.04 VPS:

```bash
curl -fsSL https://raw.githubusercontent.com/waqaarhussain/n8n/main/bootstrap.sh -o /tmp/n8n-restore.sh && sudo bash /tmp/n8n-restore.sh --restore-onedrive
```

Sign in, provide the same folder and recovery password. The latest completed
snapshot is found automatically and checked before install. Stop the old copy
before confirming restore, and review/publish weekly VPS maintenance afterwards.
Your OneDrive login may occasionally need reconnecting when Microsoft revokes
access. Manual backup/restore remains available below.

## Make and copy the backup

On the existing n8n VPS, first install this backup/restore update:

```bash
sudo n8n-live update
sudo n8n-live backup --leave-stopped
```

The backup briefly stops n8n, the bridge, HTTPS proxy and running Telegram workers,
and leaves application services stopped for the final migration snapshot. Use
`sudo n8n-live backup` without that flag for a normal backup that restarts services. It preserves the currently installed
engine digest. It refuses uncommitted tracked source edits so the saved Git
revision can reproduce the application code. No saved credentials are printed.

The final `Backup:` line gives a directory such as:
`/opt/waqaar-n8n/backups/20261211T170000000000000Z`.
Copy that **whole directory**, not just `n8n.dump`. For example, run on the NEW VPS,
replacing the old-server address and actual backup directory:

```bash
sudo install -d -m 700 /root/n8n-migration
sudo scp -pr root@OLD_SERVER_IP:/opt/waqaar-n8n/backups/YOUR_BACKUP_DIRECTORY /root/n8n-migration/
```

Use your existing SSH authentication. Keep a second off-server copy if the old VPS
will be wiped. The final snapshot leaves the old applications and Telegram workers
stopped, so new processing can't alter state while you transfer the directory.
Keep the old VPS stopped or shut it down during cutover; a reboot can restart its
still-enabled services. Only the new copy should listen to IMAP or poll Telegram.

## Restore to a fresh Ubuntu 24.04 VPS

The target must have no existing project `.env`, private `config`/`data` contents or
`waqaar-n8n_*` Docker data volumes. Restore refuses existing data rather than
merging or overwriting it. Don't run a fresh credential wizard first.

```bash
curl -fsSL https://raw.githubusercontent.com/waqaarhussain/n8n/main/bootstrap.sh -o /tmp/n8n-bootstrap.sh
sudo bash /tmp/n8n-bootstrap.sh --restore /root/n8n-migration/YOUR_BACKUP_DIRECTORY
```

The bootstrap validates the snapshot, checks out its recorded source revision,
installs Docker/Compose and the project helpers, restores all private config/data,
loads PostgreSQL and the n8n/Caddy volumes, and starts the saved engine version.
A 3.5.6 snapshot restores 3.5.6; it doesn't jump to a later `stable` release.
The n8n owner account and password are restored, so sign in normally rather than
creating another owner or reimporting over saved workflows.

The web-address prompt asks for the NEW public IP/hostname. Supply the current
address even when the rest of the settings should stay identical. For a domain,
update DNS to the new VPS; ensure 80/443 reach it. Caddy can request a certificate
for a changed address using the restored proxy state.

Restore unpublishes only **VPS weekly updates** before n8n starts until you verify
the host SSH target. A replacement VPS can have a different IP/password even when
you keep the same public hostname. Update the
matching SSH credential's host/password in n8n and the matching n8n-host entry's
`host` in `config/vps.json`; preserve its ID/credential ID and `is_n8n_host: true`.
Then run `vps`, choose Change for updated details or Rebuild to prepare saved servers, and republish
weekly maintenance. Other saved VPSs keep their existing SSH keys and host pins.
Both old/new IPs remain protected from Telegram reboot selection.

## Verify after cutover

```bash
cd "$(cat /etc/waqaar-n8n.path)"
sudo docker compose exec -T n8n n8n --version
sudo n8n-live status
sudo n8n-live telegram-status
sudo n8n-live check-icloud
sudo n8n-live check-mail
```

Sign in using the restored n8n account. Check workflow publication state, forward
one real school email and check the result. Send `reboot` to the existing VPS bot
and verify display names and the n8n-host exclusion, then send `cancel` without
rebooting anything. Don't run weekly package maintenance just to test restoration.
Keep the old VPS stopped until the restored copy passes these checks.

New-format checksums are verified before restore. Older snapshot directories
without `backup-format` can restore their original pinned engine and complete
private data using the current installer, but don't automatically select an older
Git revision. Prefer making a new full backup after updating for an exact source
copy. If a restore stops partway, retain both the original snapshot and target
files and inspect the failure before retrying; it deliberately refuses a second
restore over a populated database.
