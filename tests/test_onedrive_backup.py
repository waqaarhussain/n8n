"""No Microsoft login/network: fake Graph plus real local rclone encryption."""
import base64
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
from unittest.mock import MagicMock

import pytest
import onedrive_backup as cloud
from test_restore import make_backup


@pytest.fixture
def private(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cloud, 'CONFIG', tmp_path/'config/onedrive-backup.json')
    monkeypatch.setattr(cloud, 'RCLONE', tmp_path/'config/onedrive-backup/rclone.conf')
    monkeypatch.setattr(cloud, 'STATE', tmp_path/'data/onedrive-backup.json')
    monkeypatch.setattr(cloud, 'LOCK', tmp_path/'cloud.lock')
    monkeypatch.setattr(cloud, 'UNITS', tmp_path/'units')
    cloud.UNITS.mkdir()
    (tmp_path/'backups').mkdir()
    return tmp_path


@pytest.fixture
def encrypted(private):
    if not shutil.which('rclone'):
        pytest.skip('Install rclone to test actual encryption')
    remote = private/'remote'
    remote.mkdir()
    password = cloud.run('rclone', 'obscure', '-', input='a-long-example-recovery-password\n').stdout.strip()
    cloud.private_write(cloud.RCLONE, '[n8n_backup]\ntype = crypt\nremote = ' + str(remote) +
                        '\npassword = ' + password + '\nfilename_encryption = off\ndirectory_name_encryption = false\n')
    cloud.private_write(cloud.CONFIG, json.dumps({'enabled': True, 'retention': 30}))
    return remote


def test_personal_folder_link_resolved_through_graph_without_following_public_link(monkeypatch):
    calls = []
    link = 'https://1drv.ms/f/example?e=example'
    def graph(token, path):
        calls.append(path)
        if path == '/me/drive':
            return {'id': 'drive-example', 'driveType': 'personal'}
        return {'id': 'folder-example', 'name': 'Private backups', 'folder': {},
                'parentReference': {'driveId': 'DRIVE-EXAMPLE'}}
    monkeypatch.setattr(cloud, 'graph', graph)
    target, path, label = cloud.folder_target({'access_token': 'fake'}, link)
    assert path == '' and label == 'Private backups'
    assert target['root_folder_id'] == 'folder-example'
    assert calls[1] == '/shares/u!' + base64.urlsafe_b64encode(link.encode()).decode().rstrip('=') + '/driveItem'


@pytest.mark.parametrize('value', ['https://example.com/folder', '../private', '/root', 'other:remote', 'bad\\path', 'bad\npath'])
def test_invalid_folder_or_external_link_rejected(monkeypatch, value):
    monkeypatch.setattr(cloud, 'graph', lambda *a: {'id': 'owned', 'driveType': 'personal'})
    with pytest.raises(ValueError): cloud.folder_target({}, value)


def test_work_account_and_someone_elses_folder_rejected(monkeypatch):
    monkeypatch.setattr(cloud, 'graph', lambda *a: {'id': 'work', 'driveType': 'business'})
    with pytest.raises(cloud.BackupError): cloud.folder_target({}, 'Backups/n8n')
    monkeypatch.setattr(cloud, 'graph', lambda _, p:
                        {'id': 'owned', 'driveType': 'personal'} if p == '/me/drive' else
                        {'id': 'folder', 'folder': {}, 'parentReference': {'driveId': 'someone-else'}})
    with pytest.raises(cloud.BackupError): cloud.folder_target({}, 'https://1drv.ms/f/example')


def test_real_encryption_upload_verification_and_complete_restore(encrypted, private, monkeypatch):
    folder = make_backup(private/'backups/20261214T120000000000000Z')
    monkeypatch.setattr(cloud, 'ensure_rclone', lambda: None)
    monkeypatch.setattr(cloud, 'idle_wait', lambda *a: None)
    monkeypatch.setattr(cloud, 'snapshot', lambda: folder)
    cloud.backup()
    names = cloud.completions(cloud.RCLONE)
    assert len(names) == 1
    raw = (encrypted/(names[0]+'.tar.bin')).read_bytes()
    assert b'school-test' not in raw and b'test-bot' not in raw and b'test-key' not in raw
    directory = private/'download';directory.mkdir()
    archive = cloud.download(cloud.RCLONE, names[0], directory)
    restored = cloud.unpack(archive, private/'extracted')
    assert (restored/'config/telegram.json').read_bytes() == (folder/'config/telegram.json').read_bytes()
    assert (restored/'config/vps-keys/server').read_bytes() == (folder/'config/vps-keys/server').read_bytes()
    assert (restored/'data/state.sqlite3').read_bytes() == (folder/'data/state.sqlite3').read_bytes()
    assert cloud.read_json(cloud.STATE)['last_success']
    assert all(p.stat().st_mode & 0o077 == 0 for p in (cloud.RCLONE, cloud.CONFIG, cloud.STATE))


def test_incomplete_upload_never_becomes_latest_or_deletes_previous(encrypted, private, monkeypatch):
    folder = make_backup(private/'backups/20261214T120000000000000Z')
    monkeypatch.setattr(cloud, 'ensure_rclone', lambda: None)
    monkeypatch.setattr(cloud, 'idle_wait', lambda *a: None)
    monkeypatch.setattr(cloud, 'snapshot', lambda: folder)
    cloud.backup()
    before = cloud.completions(cloud.RCLONE)
    original = cloud.rc
    def fail(config, *args, **kwargs):
        if args[0] == 'copyto' and str(args[1]).startswith(cloud.REMOTE):
            raise subprocess.CalledProcessError(1, ['private-token'], stderr='private-secret')
        return original(config, *args, **kwargs)
    monkeypatch.setattr(cloud, 'rc', fail)
    with pytest.raises(cloud.BackupError) as error:
        cloud.backup()
    assert 'private-token' not in str(error.value) and 'private-secret' not in str(error.value)
    assert cloud.completions(cloud.RCLONE) == before
    assert cloud.read_json(cloud.STATE)['last_error'] == 'verifying encrypted upload'


def test_wrong_password_and_tampering_are_rejected(encrypted, private):
    name = 'snapshot-20261214T120000000000Z-000000000001'
    record = {'format': 1, 'archive': name+'.tar', 'size': 100, 'sha256': 'a'*64}
    cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+name+'.json', input=json.dumps(record))
    wrong = private/'wrong.conf'
    password = cloud.run('rclone', 'obscure', '-', input='incorrect-password-long-enough\n').stdout.strip()
    original = cloud.RCLONE.read_text()
    import re
    wrong.write_text(re.sub(r'^password = .*$', 'password = '+password, original, flags=re.M))
    with pytest.raises(subprocess.CalledProcessError): cloud.probe(wrong)
    marker = encrypted/(name+'.json.bin')
    raw = bytearray(marker.read_bytes());raw[-1] ^= 1;marker.write_bytes(raw)
    with pytest.raises(subprocess.CalledProcessError): cloud.marker(cloud.RCLONE, name)


def test_retention_only_removes_completed_snapshots_in_own_namespace(encrypted):
    names = ['snapshot-20261214T120000000000Z-'+f'{i:012x}' for i in range(1, 5)]
    for name in names:
        record = {'format': 1, 'archive': name+'.tar', 'size': 1, 'sha256': 'a'*64}
        cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+name+'.json', input=json.dumps(record))
        cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+name+'.tar', input='a')
    cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+'unrelated-note', input='leave this alone')
    cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+'incomplete.tar', input='not completed')
    cloud.prune(cloud.RCLONE, 2)
    assert cloud.completions(cloud.RCLONE) == sorted(names, reverse=True)[:2]
    assert (encrypted/'unrelated-note.bin').exists() and (encrypted/'incomplete.tar.bin').exists()
    with pytest.raises(cloud.BackupError): cloud.prune(cloud.RCLONE, 0)


@pytest.mark.parametrize('name,kind,link', [('../escape', tarfile.REGTYPE, ''), ('snapshot/link', tarfile.SYMTYPE, '/etc/passwd'), ('snapshot/link', tarfile.LNKTYPE, 'snapshot/env')])
def test_cloud_archive_cannot_escape_staging(private, name, kind, link):
    archive = private/'bad.tar'
    with tarfile.open(archive, 'w') as output:
        member = tarfile.TarInfo(name);member.type=kind;member.linkname=link
        output.addfile(member)
    with pytest.raises(cloud.BackupError): cloud.unpack(archive, private/'extract')
    assert not (private/'escape').exists()


def test_backup_waits_for_running_workflows(private, monkeypatch):
    responses = iter(['2', '1', '0'])
    monkeypatch.setattr(cloud, 'run', lambda *a, **k: MagicMock(stdout=next(responses)))
    sleeps = []
    cloud.idle_wait(sleeper=sleeps.append)
    assert sleeps == [30, 30]


def test_busy_database_failure_never_stops_services(private, monkeypatch):
    monkeypatch.setattr(cloud, 'run', MagicMock(side_effect=OSError('private-details')))
    with pytest.raises(OSError): cloud.idle_wait()


def test_schedule_uk_timezone_and_restore_does_not_enable_timer_early(private, monkeypatch):
    cloud.private_write(cloud.CONFIG, '{"enabled":true}')
    cloud.private_write(cloud.RCLONE, 'fake')
    calls = MagicMock()
    monkeypatch.setattr(cloud, 'run', calls)
    cloud.install_timer(restore_pending=True)
    assert calls.call_args.args == ('systemctl', 'disable', '--now', 'n8n-onedrive-backup.timer')
    assert 'Europe/London' in (cloud.UNITS/'n8n-onedrive-backup.timer').read_text()
    cloud.install_timer()
    assert calls.call_args.args == ('systemctl', 'enable', '--now', 'n8n-onedrive-backup.timer')


def test_restore_refuses_existing_target_before_asking_for_tokens(private, monkeypatch):
    monkeypatch.setattr(cloud.restore, 'fresh_target', MagicMock(side_effect=ValueError('existing installation')))
    auth = MagicMock();monkeypatch.setattr(cloud, 'connect', auth)
    with pytest.raises(ValueError): cloud.recover()
    auth.assert_not_called()


def test_snapshot_error_never_publishes_complete_marker(encrypted, monkeypatch):
    monkeypatch.setattr(cloud, 'ensure_rclone', lambda: None)
    monkeypatch.setattr(cloud, 'idle_wait', lambda *a: None)
    monkeypatch.setattr(cloud, 'snapshot', MagicMock(side_effect=ValueError('private-database-details')))
    with pytest.raises(cloud.BackupError) as error: cloud.backup()
    assert 'private-database-details' not in str(error.value)
    assert cloud.completions(cloud.RCLONE) == []


def test_cloud_lock_prevents_concurrent_runs(private):
    with cloud.cloud_lock():
        with pytest.raises(cloud.BackupError):
            with cloud.cloud_lock(): pass


def test_recovery_handoff_preserves_snapshot_and_replaces_old_cloud_auth(encrypted, private, monkeypatch):
    folder = make_backup(private/'backups/20261214T120000000000000Z')
    monkeypatch.setattr(cloud, 'ensure_rclone', lambda: None)
    monkeypatch.setattr(cloud, 'idle_wait', lambda *a: None)
    monkeypatch.setattr(cloud, 'snapshot', lambda: folder)
    cloud.backup()
    monkeypatch.setattr(cloud.restore, 'fresh_target', lambda _: None)
    def connect(path, recovering):
        assert recovering
        path.parent.mkdir(parents=True)
        path.write_text(cloud.RCLONE.read_text()+'\n# fresh-authorization\n')
        return {'format': 1, 'enabled': True, 'retention': 30}
    monkeypatch.setattr(cloud, 'connect', connect)
    monkeypatch.setattr('builtins.input', lambda _: 'RESTORE')
    original = cloud.run
    handoffs = []
    def run(*args, **kwargs):
        if args[0] == 'bash':
            handoffs.append(args)
            assert args[2] == '--restore'
            assert (args[3]/'config/vps-keys/server').read_text() == 'test-key'
            assert (args[3]/'config/telegram.json').read_text() == '{"token":"test-bot"}'
            return subprocess.CompletedProcess([], 0)
        return original(*args, **kwargs)
    monkeypatch.setattr(cloud, 'run', run)
    install = MagicMock();monkeypatch.setattr(cloud, 'install_timer', install)
    cloud.recover()
    assert len(handoffs) == 1 and '# fresh-authorization' in cloud.RCLONE.read_text()
    install.assert_called_once()


def test_corrupt_download_does_not_call_restore_bootstrap(encrypted, private, monkeypatch):
    name = 'snapshot-20261214T120000000000Z-000000000001'
    record = {'format': 1, 'archive': name+'.tar', 'size': 8, 'sha256': 'a'*64}
    cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+name+'.json', input=json.dumps(record))
    cloud.rc(cloud.RCLONE, 'rcat', cloud.REMOTE+name+'.tar', input='tampered')
    with pytest.raises(cloud.BackupError, match='checksum'):
        cloud.download(cloud.RCLONE, name, private)


def test_monday_midnight_waits_for_weekly_trigger_before_polling(private, monkeypatch):
    from datetime import datetime
    class Monday(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 14, 0, 0, 30, tzinfo=tz)
    monkeypatch.setattr(cloud, 'datetime', Monday)
    monkeypatch.setattr(cloud, 'run', lambda *a, **k: MagicMock(stdout='0'))
    sleeps = []
    cloud.idle_wait(scheduled=True, sleeper=sleeps.append)
    assert sleeps == [90]


def test_reconfig_with_bad_key_does_not_replace_working_config(private, monkeypatch):
    cloud.private_write(cloud.RCLONE, 'original-working-config')
    cloud.private_write(cloud.CONFIG, '{"enabled":true}')
    monkeypatch.setattr(cloud, 'ensure_rclone', lambda: None)
    def connect(path):
        path.write_text('wrong-key')
        return {'enabled': True}
    monkeypatch.setattr(cloud, 'connect', connect)
    monkeypatch.setattr(cloud, 'probe', MagicMock(side_effect=ValueError('bad password')))
    with pytest.raises(ValueError): cloud.setup()
    assert cloud.RCLONE.read_text() == 'original-working-config'
    assert cloud.CONFIG.read_text() == '{"enabled":true}'


@pytest.mark.parametrize('error', [KeyboardInterrupt, EOFError])
def test_cancel_exits_cleanly_without_traceback_or_changes(private, monkeypatch, capsys, error):
    cloud.private_write(cloud.CONFIG, '{"enabled":true}')
    cloud.private_write(cloud.RCLONE, 'existing-secret-config')
    monkeypatch.setattr(cloud, 'main', MagicMock(side_effect=error))
    assert cloud.cli() == 130
    output = capsys.readouterr().err
    assert 'Cancelled.' in output and 'Traceback' not in output
    assert 'secret' not in output
    assert cloud.RCLONE.read_text() == 'existing-secret-config'
    assert cloud.CONFIG.read_text() == '{"enabled":true}'


def test_short_recovery_password_is_accepted(monkeypatch):
    answers = iter(['a', 'a'])
    monkeypatch.setattr(cloud.getpass, 'getpass', lambda _: next(answers))
    assert cloud.recovery_password() == 'a'


def test_empty_and_mismatched_passwords_retry_without_restarting_signin(monkeypatch, capsys):
    answers = iter(['', 'one', 'two', 'ok', 'ok'])
    monkeypatch.setattr(cloud.getpass, 'getpass', lambda _: next(answers))
    assert cloud.recovery_password() == 'ok'
    assert 'sign-in is still available' in capsys.readouterr().out


def test_restore_accepts_original_short_password_and_retries_empty(monkeypatch):
    answers = iter(['', 'old'])
    monkeypatch.setattr(cloud.getpass, 'getpass', lambda _: next(answers))
    assert cloud.recovery_password(recovering=True) == 'old'


def test_reset_only_clears_active_onedrive_config_and_disables_timer(private, monkeypatch):
    cloud.private_write(cloud.CONFIG, '{"enabled":true}')
    cloud.private_write(cloud.RCLONE, 'private-microsoft-token')
    cloud.private_write(cloud.STATE, '{"last_success":"old-backup"}')
    unrelated = private/'config/settings.json'
    cloud.private_write(unrelated, '{"private":"icloud-and-openai"}')
    snapshot = private/'backups/manual-snapshot';snapshot.mkdir()
    (snapshot/'n8n.dump').write_bytes(b'preserve-backup')
    command = MagicMock();monkeypatch.setattr(cloud, 'run', command)
    cloud.reset_connection()
    assert [call.args for call in command.call_args_list] == [
        ('systemctl', 'disable', '--now', 'n8n-onedrive-backup.timer'),
        ('systemctl', 'stop', 'n8n-onedrive-backup.service'),
    ]
    assert not cloud.CONFIG.exists() and not cloud.RCLONE.exists()
    assert cloud.STATE.exists() and unrelated.exists()
    assert (snapshot/'n8n.dump').read_bytes() == b'preserve-backup'
    cloud.reset_connection()  # safe to repeat an already-fresh connection reset


def test_connect_keeps_microsoft_token_while_retrying_password(private, monkeypatch):
    token = {'access_token': 'fake-access', 'refresh_token': 'fake-refresh'}
    answers = iter([json.dumps(token), '', 'x', 'wrong', 'x', 'x'])
    monkeypatch.setattr(cloud.getpass, 'getpass', lambda _: next(answers))
    monkeypatch.setattr('builtins.input', lambda _: 'Backups/n8n')
    monkeypatch.setattr(cloud, 'run', lambda *a: MagicMock(stdout='rclone v1.60.1'))
    folder = MagicMock(return_value=({'drive_id': 'example', 'drive_type': 'personal'}, 'Backups/n8n', 'n8n'))
    monkeypatch.setattr(cloud, 'folder_target', folder)
    write = MagicMock();monkeypatch.setattr(cloud, 'write_connection', write)
    settings = cloud.connect(private/'candidate.conf')
    folder.assert_called_once_with(token, 'Backups/n8n')
    assert write.call_args.args[-1] == 'x'
    assert settings['enabled']
