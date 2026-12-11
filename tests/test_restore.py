import io
import json
from pathlib import Path
import subprocess
import tarfile
from unittest.mock import MagicMock

import pytest
import restore
import environment


def make_backup(root):
    root.mkdir()
    (root/'config/vps-keys').mkdir(parents=True)
    (root/'data').mkdir()
    (root/'env').write_text('N8N_IMAGE=docker.n8n.io/n8nio/n8n@sha256:'+('a'*64)+'\nN8N_ENCRYPTION_KEY=test-key\nPOSTGRES_PASSWORD=test-password\n')
    (root/'commit').write_text('b'*40+'\n')
    (root/'backup-format').write_text('1\n')
    (root/'config/settings.json').write_text('{"private":"school-test"}')
    (root/'config/telegram.json').write_text('{"token":"test-bot"}')
    (root/'config/vps.json').write_text('{"servers":[]}')
    (root/'config/vps-keys/server').write_text('test-key')
    (root/'config/vps-keys/server.known_hosts').write_text('test-known-host')
    (root/'data/state.sqlite3').write_bytes(b'test-school-state')
    (root/'data/telegram.sqlite3').write_bytes(b'test-telegram-state')
    (root/'n8n.dump').write_bytes(b'test-dump')
    with tarfile.open(root/'n8n-data.tgz','w:gz') as archive:
        data=b'test-user-volume';member=tarfile.TarInfo('config');member.size=len(data)
        archive.addfile(member,io.BytesIO(data))
    restore.manifest(root)
    return root


def test_new_install_defaults_to_tested_release():
    assert environment.default_image()=='docker.n8n.io/n8nio/n8n:3.5.6'


def test_stage_preserves_all_config_keys_and_state_and_private_modes(tmp_path,monkeypatch):
    backup=make_backup(tmp_path/'backup');target=tmp_path/'target';target.mkdir()
    monkeypatch.setattr(restore.subprocess,'run',lambda *a,**kw:subprocess.CompletedProcess([],1))
    monkeypatch.setattr(restore.os,'chown',lambda *a:None)
    restore.stage(backup,target)
    for relative in ('config/telegram.json','config/vps.json','config/vps-keys/server',
                     'config/vps-keys/server.known_hosts','data/state.sqlite3','data/telegram.sqlite3'):
        assert (target/relative).read_bytes()==(backup/relative).read_bytes()
    assert (target/'.env').read_bytes()==(backup/'env').read_bytes()
    assert (target/'.env').stat().st_mode & 0o777==0o600
    assert (target/'config/vps-keys/server').stat().st_mode & 0o777==0o600
    assert (target/'config/settings.json').stat().st_mode & 0o777==0o640


@pytest.mark.parametrize('change',['missing','tampered','extra','symlink','unpinned'])
def test_bad_snapshot_rejected_before_staging(tmp_path,change):
    backup=make_backup(tmp_path/'backup')
    if change=='missing':(backup/'n8n.dump').unlink()
    if change=='tampered':(backup/'config/telegram.json').write_text('changed')
    if change=='extra':(backup/'config/extra.json').write_text('{}')
    if change=='symlink':(backup/'config/link').symlink_to('/etc/passwd')
    if change=='unpinned':(backup/'env').write_text('N8N_IMAGE=stable\n')
    with pytest.raises(ValueError):restore.validate(backup)


@pytest.mark.parametrize('name,kind,link',[('../escape',tarfile.REGTYPE,''),('/escape',tarfile.REGTYPE,''),('link',tarfile.SYMTYPE,'../../escape')])
def test_unsafe_archive_paths_rejected(tmp_path,name,kind,link):
    path=tmp_path/'bad.tgz'
    with tarfile.open(path,'w:gz') as archive:
        member=tarfile.TarInfo(name);member.type=kind;member.linkname=link
        archive.addfile(member)
    with pytest.raises(ValueError):restore.archive_safe(path)


def test_existing_environment_or_data_volume_is_never_overwritten(tmp_path,monkeypatch):
    (tmp_path/'.env').write_text('original')
    with pytest.raises(ValueError):restore.fresh_target(tmp_path)
    assert (tmp_path/'.env').read_text()=='original'
    (tmp_path/'.env').unlink()
    monkeypatch.setattr(restore.subprocess,'run',lambda *a,**kw:subprocess.CompletedProcess([],0))
    with pytest.raises(ValueError):restore.fresh_target(tmp_path)


def test_database_restore_refuses_nonempty_database(tmp_path,monkeypatch):
    backup=make_backup(tmp_path/'backup')
    commands=[]
    def compose(*args,**kwargs):
        commands.append(args)
        return subprocess.CompletedProcess([],0,stdout='1')
    monkeypatch.setattr(restore,'compose',compose)
    with pytest.raises(ValueError,match='not empty'):restore.restore_database(backup)
    assert not any('pg_restore' in args for args in commands)


def test_rehosting_unpublishes_only_weekly_maintenance_and_protects_both_addresses(tmp_path,monkeypatch):
    backup=make_backup(tmp_path/'backup')
    with (backup/'env').open('a') as stream:stream.write('N8N_PUBLIC_URL=https://192.0.2.10\n')
    (tmp_path/'.env').write_text('N8N_PUBLIC_URL=https://192.0.2.20\n')
    (tmp_path/'config').mkdir();(tmp_path/'config/vps.json').write_text('{"servers":[]}')
    monkeypatch.chdir(tmp_path)
    commands=[]
    def compose(*args,**kwargs):commands.append(args);return subprocess.CompletedProcess([],0,stdout='1')
    monkeypatch.setattr(restore,'compose',compose)
    restore.rehost(backup)
    assert any('unpublish:workflow' in args and '--id=VpsWeeklyUpdatesV1' in args for args in commands)
    assert set(json.loads((tmp_path/'config/vps.json').read_text())['protected_hosts'])=={'192.0.2.10','192.0.2.20'}
