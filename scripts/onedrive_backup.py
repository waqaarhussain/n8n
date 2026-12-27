"""Encrypted full-stack OneDrive backups. Microsoft tokens never leave the VPS.

Cloud work has its own lock. The existing backup helper retains the maintenance
lock and produces the consistent database/config/volume snapshot. Only verified
uploads receive a completion marker; discovery and retention use those markers.
"""
import argparse
import base64
import configparser
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import getpass
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request
from zoneinfo import ZoneInfo

import restore

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path('config/onedrive-backup.json')
RCLONE = Path('config/onedrive-backup/rclone.conf')
STATE = Path('data/onedrive-backup.json')
LOCK = Path('/var/lock/waqaar-n8n-cloud.lock')
UNITS = Path('/etc/systemd/system')
REMOTE = 'n8n_backup:'
NAMESPACE = 'n8n-stack-v1'
NAME = re.compile(r'snapshot-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}')
CONNECT = 'https://raw.githubusercontent.com/waqaarhussain/onedrive-backup/main/scripts/onedrive-connect.ps1'
SERVICE = '''[Unit]
Description=Encrypted n8n full-stack OneDrive backup
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/n8n-live cloud-backup run --scheduled
UMask=0077
TimeoutStartSec=8h
Restart=on-failure
RestartSec=300
'''
TIMER = '''[Unit]
Description=Daily midnight UK n8n OneDrive backup

[Timer]
OnCalendar=*-*-* 00:00:00 Europe/London
Persistent=true
AccuracySec=1s
Unit=n8n-onedrive-backup.service

[Install]
WantedBy=timers.target
'''


class BackupError(ValueError):
    """Only fixed non-secret messages belong in this exception."""


def run(*args, **kwargs):
    options = dict(check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3600)
    options.update(kwargs)
    return subprocess.run(list(map(str, args)), **options)


def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp-' + secrets.token_hex(6))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else ({} if default is None else default)


@contextmanager
def cloud_lock():
    with LOCK.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError('Another OneDrive backup/setup is already running') from None
        yield


def rc(config, *args, **kwargs):
    return run('rclone', '--config', config, '--log-level', 'ERROR',
               '--retries', '3', '--low-level-retries', '3', *args, **kwargs)


def ensure_rclone():
    if not shutil.which('rclone'):
        print('Installing the Ubuntu rclone package...', flush=True)
        run('apt-get', 'update', timeout=600)
        run('apt-get', 'install', '-y', 'rclone', timeout=600)


def graph(token, path):
    # Never follow a redirect carrying the bearer token to another host.
    from urllib.request import HTTPRedirectHandler, build_opener
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    request = Request('https://graph.microsoft.com/v1.0' + path,
                      headers={'Authorization': 'Bearer ' + token['access_token']})
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        return json.load(response)


def folder_target(token, value):
    drive = graph(token, '/me/drive')
    if drive.get('driveType') != 'personal':
        raise BackupError('Sign in with your personal OneDrive account')
    target = {'drive_id': drive['id'], 'drive_type': 'personal'}
    if value.startswith('https://'):
        url = urlsplit(value)
        if url.hostname not in {'1drv.ms', 'onedrive.live.com', 'onedrive.com'} or url.username or url.password:
            raise BackupError('Use a personal OneDrive folder link or a folder path')
        encoded = 'u!' + base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')
        item = graph(token, '/shares/' + encoded + '/driveItem')
        if 'folder' not in item or item.get('parentReference', {}).get('driveId', '').lower() != drive['id'].lower():
            raise BackupError('Choose a folder owned by the signed-in personal OneDrive account')
        target['root_folder_id'] = item['id']
        return target, '', item['name']
    path = PurePosixPath(value.strip('/'))
    if (not value.strip('/') or value.startswith('/') or ':' in value or '\\' in value
            or '..' in path.parts or any(ord(c) < 32 for c in value)):
        raise BackupError('Use a relative folder path inside OneDrive')
    return target, path.as_posix(), path.as_posix()


def write_connection(path, token, target, folder, password):
    # Obscuring protects against accidental display, not theft of this file.
    # The entire file is root-private and is itself inside the encrypted backup.
    obscured = run('rclone', 'obscure', '-', input=password + '\n').stdout.strip()
    config = configparser.RawConfigParser()
    config['n8n_onedrive'] = {'type': 'onedrive', 'token': json.dumps(token), **target}
    config['n8n_backup'] = {'type': 'crypt', 'remote': 'n8n_onedrive:' + '/'.join(filter(None, (folder, NAMESPACE))),
                          'password': obscured, 'filename_encryption': 'off', 'directory_name_encryption': 'false'}
    import io
    stream = io.StringIO()
    config.write(stream)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    private_write(path, stream.getvalue())


def recovery_password(recovering=False):
    if not recovering:
        print('Choose a recovery password. If this folder already contains backups, reuse their original password.')
    while True:
        password = getpass.getpass('Recovery password (hidden): ' if recovering else 'Choose a recovery password (hidden): ')
        if not password or '\n' in password or '\r' in password:
            print('Enter a non-empty password on one line. Your Microsoft sign-in is still available.')
            continue
        if not recovering and getpass.getpass('Repeat recovery password (hidden): ') != password:
            print('Passwords did not match. Try again; your Microsoft sign-in is still available.')
            continue
        return password


def connect(path, recovering=False):
    print('On your Windows PC, open a SEPARATE PowerShell window and run:\n')
    version = re.search(r'[0-9]+\.[0-9]+\.[0-9]+', run('rclone', 'version').stdout).group()
    print("& ([scriptblock]::Create((irm '" + CONNECT + "'))) -RcloneVersion '" + version + "'\n")
    print('Copy using the terminal copy action (often Ctrl+Shift+C), not Ctrl+C, which cancels this command.')
    print('Sign into your personal Microsoft account and approve MFA. The helper copies a connection token.')
    print('Paste that token ONLY into the hidden prompt below, never into chat.')
    raw = getpass.getpass('OneDrive connection token (hidden): ')
    token = json.loads(raw)
    if not all(isinstance(token.get(k), str) and token[k] for k in ('access_token', 'refresh_token')):
        raise BackupError('The copied connection token is incomplete; rerun the Windows helper')
    value = input('OneDrive folder link or path: ').strip()
    target, folder, label = folder_target(token, value)
    password = recovery_password(recovering)
    write_connection(path, token, target, folder, password)
    return {'format': 1, 'enabled': True, 'folder_label': label, 'retention': 30}


def completions(config):
    entries = json.loads(rc(config, 'lsjson', REMOTE, '--files-only').stdout)
    names = [entry['Name'][:-5] for entry in entries
             if entry.get('IsDir') is False and entry['Name'].endswith('.json') and NAME.fullmatch(entry['Name'][:-5])]
    return sorted(names, reverse=True)


def marker(config, name):
    if not NAME.fullmatch(name):
        raise BackupError('Invalid backup identity')
    text = rc(config, 'cat', REMOTE + name + '.json', '--count', '16385').stdout
    if len(text) > 16384:
        raise BackupError('Invalid completed backup metadata')
    value = json.loads(text)
    if (value.get('format') != 1 or value.get('archive') != name + '.tar'
            or not re.fullmatch('[0-9a-f]{64}', value.get('sha256', ''))
            or type(value.get('size')) is not int or value['size'] <= 0):
        raise BackupError('Invalid completed backup metadata')
    return value


def probe(config):
    # Read an existing marker first: a mistaken password must never create a
    # second incompatible encryption key in a folder with real backups.
    rc(config, 'mkdir', REMOTE)
    existing = completions(config)
    if existing:
        marker(config, existing[0])
    name = 'connection-test-' + secrets.token_hex(12)
    payload = secrets.token_hex(32)
    try:
        rc(config, 'rcat', REMOTE + name, input=payload)
        if rc(config, 'cat', REMOTE + name).stdout != payload:
            raise BackupError('OneDrive encryption verification failed')
    finally:
        rc(config, 'deletefile', REMOTE + name)


def install_timer(restore_pending=False):
    (UNITS/'n8n-onedrive-backup.service').write_text(SERVICE)
    (UNITS/'n8n-onedrive-backup.timer').write_text(TIMER)
    run('systemctl', 'daemon-reload')
    enabled = read_json(CONFIG).get('enabled', False) and RCLONE.is_file() and not restore_pending
    run('systemctl', 'enable' if enabled else 'disable', '--now', 'n8n-onedrive-backup.timer')


def setup():
    ensure_rclone()
    RCLONE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.connect-', dir=RCLONE.parent) as temporary:
        candidate = Path(temporary)/'rclone.conf'
        settings = connect(candidate)
        probe(candidate)
        # Persist only after OAuth, folder ownership, password and read/write checks.
        private_write(RCLONE, candidate.read_text())
        private_write(CONFIG, json.dumps(settings, indent=2) + '\n')
    install_timer()
    print('Connected. Backups run daily at 00:00 Europe/London; Monday maintenance is allowed to finish first.')
    print('Keep the recovery password in your password manager, outside this VPS. It is needed after a reset.')
    print('Making and verifying the first full backup now...', flush=True)
    backup()


def idle_wait(scheduled=False, clock=time.time, sleeper=time.sleep):
    local = datetime.now(ZoneInfo('Europe/London'))
    # Let the Monday 00:00 scheduled trigger dispatch before deciding n8n is idle.
    if scheduled and local.weekday() == 0 and local.hour == 0 and local.minute < 2:
        print('Allowing Monday midnight maintenance to start...', flush=True)
        sleeper(120 - local.minute*60 - local.second)
    deadline = clock() + 6*3600
    announced = False
    while True:
        count = run('docker', 'compose', 'exec', '-T', 'postgres', 'psql', '-X', '-qAt',
                    '-v', 'ON_ERROR_STOP=1', '-U', 'n8n', '-d', 'n8n', '-c',
                    "SELECT count(*) FROM execution_entity WHERE status IN ('new','running') AND \"deletedAt\" IS NULL;",
                    stdin=subprocess.DEVNULL, timeout=30).stdout.strip()
        if count == '0':
            return
        if not count.isdigit():
            raise BackupError('Could not check whether n8n is busy')
        if clock() >= deadline:
            raise BackupError('n8n stayed busy for six hours; backup will retry later')
        if not announced:
            print('Waiting for running n8n workflows to finish before taking the snapshot...', flush=True)
            announced = True
        sleeper(30)


def snapshot():
    result = run('/usr/local/bin/n8n-live', 'backup', timeout=1800, stdin=subprocess.DEVNULL)
    matches = re.findall(r'^Backup: (.+) \(contains credentials; keep private\)\.$', result.stdout, re.M)
    if len(matches) != 1:
        raise BackupError('The local snapshot did not finish; no cloud backup was published')
    folder = Path(matches[0]).resolve(strict=True)
    if folder.parent != (Path.cwd()/'backups').resolve() or not re.fullmatch(r'[0-9]{8}T[0-9]{6,15}Z', folder.name):
        raise BackupError('Invalid local snapshot location')
    restore.validate(folder)
    if not (folder/'source.bundle').is_file():
        raise BackupError('Update n8n-live before creating a full cloud backup; its code bundle is missing')
    return folder


def pack(folder, archive):
    restore.validate(folder)
    with tarfile.open(archive, 'w') as output:
        output.add(folder, arcname='snapshot', recursive=True)
    archive.chmod(0o600)


def download(config, name, directory):
    record = marker(config, name)
    archive = directory/(name + '.tar')
    rc(config, 'copyto', REMOTE + record['archive'], archive)
    if archive.stat().st_size != record['size'] or restore.file_hash(archive) != record['sha256']:
        raise BackupError('Downloaded backup checksum failed; nothing restored')
    return archive


def unpack(archive, destination):
    # Never extract symlinks, hardlinks, devices or paths outside snapshot/.
    with tarfile.open(archive, 'r:') as source:
        seen = set()
        for item in source:
            name = PurePosixPath(item.name)
            if (not name.parts or name.parts[0] != 'snapshot' or '..' in name.parts
                    or name.is_absolute() or not (item.isfile() or item.isdir()) or name in seen):
                raise BackupError('Unsafe cloud backup archive; nothing restored')
            seen.add(name)
        source.extractall(destination, filter='data')
    return restore.validate(destination/'snapshot')


def prune(config, keep):
    if type(keep) is not int or not 2 <= keep <= 365:
        raise BackupError('Retention must keep between 2 and 365 completed backups')
    # Only this application's completed snapshots in its own namespace. Never sync
    # or purge the user's OneDrive folder, and never prune before upload verification.
    for name in completions(config)[keep:]:
        marker(config, name)
        rc(config, 'deletefile', REMOTE + name + '.json')
        rc(config, 'deletefile', REMOTE + name + '.tar')


def backup(scheduled=False):
    settings = read_json(CONFIG)
    if not settings.get('enabled') or not RCLONE.is_file():
        raise BackupError('OneDrive backup is not connected/enabled; run cloud-backup setup')
    ensure_rclone()
    phase = 'checking OneDrive'
    state = read_json(STATE)
    try:
        # Fail before service interruption if authorization or the saved key is bad.
        probe(RCLONE)
        phase = 'waiting for workflows'
        idle_wait(scheduled)
        phase = 'creating local snapshot'
        folder = snapshot()
        phase = 'uploading encrypted snapshot'
        name = 'snapshot-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + secrets.token_hex(6)
        with tempfile.TemporaryDirectory(prefix='.cloud-', dir='backups') as temporary:
            directory = Path(temporary)
            archive = directory/(name + '.tar')
            pack(folder, archive)
            record = {'format': 1, 'archive': archive.name, 'sha256': restore.file_hash(archive),
                      'size': archive.stat().st_size, 'created_at': datetime.now(timezone.utc).isoformat()}
            rc(RCLONE, 'copyto', archive, REMOTE + archive.name)
            phase = 'verifying encrypted upload'
            verified = directory/'verified.tar'
            rc(RCLONE, 'copyto', REMOTE + archive.name, verified)
            if verified.stat().st_size != record['size'] or restore.file_hash(verified) != record['sha256']:
                raise BackupError('Cloud upload verification failed; the previous backup is retained')
            rc(RCLONE, 'rcat', REMOTE + name + '.json', input=json.dumps(record))
            if marker(RCLONE, name) != record:
                raise BackupError('Cloud completion metadata verification failed')
        # Keep two locally-created cloud snapshots, without touching manual backups.
        owned = state.get('local_snapshots', []) + [folder.name]
        for old in owned[:-2]:
            if re.fullmatch(r'[0-9]{8}T[0-9]{6,15}Z', old):
                shutil.rmtree(Path('backups')/old, ignore_errors=True)
        state.update(last_success=datetime.now(timezone.utc).isoformat(), latest=name,
                     last_error='', local_snapshots=owned[-2:])
        private_write(STATE, json.dumps(state, indent=2) + '\n')
        phase = 'retaining dated backups'
        prune(RCLONE, settings.get('retention', 30))
        print('Full encrypted backup uploaded and downloaded again to verify it. Latest: ' + name)
        print('Keeping the newest 30 completed cloud backups and two automatic local snapshots.')
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError):
        state.update(last_attempt=datetime.now(timezone.utc).isoformat(), last_error=phase)
        private_write(STATE, json.dumps(state, indent=2) + '\n')
        raise BackupError('OneDrive backup failed while ' + phase + '. Previous completed backups are kept. Run cloud-backup status; reconnect with setup if Microsoft requires sign-in.') from None


def recover():
    # Refuse an installed target before connecting, writing config or downloading.
    restore.fresh_target(Path.cwd())
    ensure_rclone()
    with tempfile.TemporaryDirectory(prefix='n8n-onedrive-restore-') as temporary:
        directory = Path(temporary)
        connection = directory/'connection/rclone.conf'
        settings = connect(connection, recovering=True)
        names = completions(connection)
        if not names:
            raise BackupError('No completed backups found in this folder')
        print('Downloading and verifying latest completed backup: ' + names[0], flush=True)
        archive = download(connection, names[0], directory)
        folder = unpack(archive, directory/'extracted')
        print('Stop/shut down the old n8n VPS before continuing, so only one copy processes mail and Telegram.')
        if input('Old copy stopped or wiped? Type RESTORE to continue: ').strip() != 'RESTORE':
            raise BackupError('Restore cancelled; nothing installed')
        # bootstrap uses the snapshot's bundled Git revision. Keep this fresh
        # authorization outside the snapshot until its full restore has succeeded.
        run('bash', ROOT/'bootstrap.sh', '--restore', folder, timeout=3600,
            stdout=None, stderr=None)
        RCLONE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        RCLONE.parent.chmod(0o700)
        private_write(RCLONE, connection.read_text())
        settings['enabled'] = True
        private_write(CONFIG, json.dumps(settings, indent=2) + '\n')
        install_timer()
        print('Restored full n8n setup and reconnected daily OneDrive backups.')
        print('Run vps to review the new host SSH details, then publish VPS weekly updates again.')


def reset_connection():
    # Serialize with backup/setup via cloud_lock before disabling future runs.
    # Clear only this feature's active Microsoft token/encryption configuration.
    # Never delete n8n credentials, historical snapshots or any OneDrive files.
    run('systemctl', 'disable', '--now', 'n8n-onedrive-backup.timer')
    run('systemctl', 'stop', 'n8n-onedrive-backup.service')
    RCLONE.unlink(missing_ok=True)
    CONFIG.unlink(missing_ok=True)
    try:
        RCLONE.parent.rmdir()
    except OSError:
        pass
    print('Local OneDrive connection cleared. Daily cloud backups are disabled until setup completes again.')
    print('Existing local/cloud backups are kept. Run: sudo n8n-live cloud-backup setup')


def status():
    settings = read_json(CONFIG)
    state = read_json(STATE)
    print('OneDrive backup: ' + ('ON' if settings.get('enabled') else 'OFF / not connected'))
    print('Schedule: daily 00:00 Europe/London; busy workflows are allowed to finish')
    print('Folder: ' + settings.get('folder_label', '(not connected)'))
    print('Last verified upload: ' + state.get('last_success', '(none)'))
    print('Last error stage: ' + (state.get('last_error') or '(none)'))
    print('Logs: sudo journalctl -u n8n-onedrive-backup.service -n 30 --no-pager')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('setup', 'run', 'now', 'status', 'disable', 'enable', 'install', 'restore', 'reset'))
    parser.add_argument('--scheduled', action='store_true')
    parser.add_argument('--restore-pending', action='store_true')
    if len(sys.argv) == 1:
        print('OneDrive backups: 1) Setup/connect  2) Back up now  3) Status  4) Disable  5) Clear OneDrive connection  0) Exit')
        action = {'1': 'setup', '2': 'now', '3': 'status', '4': 'disable', '5': 'reset'}.get(input('Choose action: ').strip())
        if not action:
            return
        sys.argv.append(action)
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(ROOT)
    try:
        if args.action == 'status':
            status()
            return
        if args.action == 'install':
            install_timer(args.restore_pending)
            return
        with cloud_lock():
            if args.action == 'setup': setup()
            elif args.action in ('run', 'now'): backup(args.scheduled)
            elif args.action == 'restore': recover()
            elif args.action == 'reset': reset_connection()
            else:
                settings = read_json(CONFIG)
                if args.action == 'enable' and not RCLONE.is_file():
                    raise BackupError('Run cloud-backup setup first')
                settings['enabled'] = args.action == 'enable'
                private_write(CONFIG, json.dumps(settings, indent=2) + '\n')
                install_timer()
                status()
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError, KeyError) as error:
        message = str(error) if isinstance(error, BackupError) else 'OneDrive backup/setup failed. No secrets printed. Check the connection, folder and recovery password, then retry.'
        raise SystemExit(message) from None


def cli():
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('\nCancelled. Existing backups and any saved connection were kept. Rerun setup when ready.', file=sys.stderr)
        return 130
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
