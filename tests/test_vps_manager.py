"""Management operations never contact a real VPS or run package updates."""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import vps


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    monkeypatch.setattr(vps, 'CONFIG', tmp_path/'vps.json')
    monkeypatch.setattr(vps, 'KEYS', tmp_path/'keys')
    monkeypatch.setattr(vps, 'self_addresses', lambda: {'127.0.0.1', '192.0.2.10'})
    server = dict(id='000000000001', host='192.0.2.1', port=22, name='Example VPS',
                  credential_id='Original', credential_name='Original SSH', is_n8n_host=False,
                  reboot_ready=True, reboot_key_version=vps.KEY_VERSION, host_key='ssh-ed25519 YWJj')
    settings = {'servers': [server], 'telegram_reboot_enabled': True}
    old = dict(host=server['host'], port=22, username='root', password='original-secret')
    monkeypatch.setattr(vps, 'credential', lambda _: old.copy())
    monkeypatch.setattr(vps.getpass, 'getpass', lambda _: '')
    imports = MagicMock()
    monkeypatch.setattr(vps, 'import_value', imports)
    def setup(item, data):
        item.update(reboot_ready=True, reboot_key_version=vps.KEY_VERSION)
    monkeypatch.setattr(vps, 'setup_key', MagicMock(side_effect=setup))
    docker = MagicMock(return_value=MagicMock(stdout=json.dumps({'host_key': 'ssh-ed25519 YWJj'})))
    monkeypatch.setattr(vps, 'docker', docker)
    vps.save(settings)
    return settings, server, imports, docker


def inputs(monkeypatch, values):
    sequence = iter(values)
    monkeypatch.setattr('builtins.input', lambda _: next(sequence))


def test_add_creates_encrypted_native_credential_and_private_inventory(manager, monkeypatch):
    settings, _, imports, _ = manager
    inputs(monkeypatch, ['192.0.2.2', 'Second VPS', '', '', 'n'])
    monkeypatch.setattr(vps.getpass, 'getpass', lambda _: 'new-secret')
    assert vps.edit_server(settings)
    saved = vps.load()['servers'][-1]
    assert saved['host'] == '192.0.2.2' and saved['username'] == 'root'
    assert saved['reboot_ready']
    assert imports.call_args.args[1] == 'credentials'
    assert imports.call_args.args[0][0]['data']['password'] == 'new-secret'
    assert 'secret' not in vps.CONFIG.read_text()
    assert vps.CONFIG.stat().st_mode & 0o777 == 0o600


def test_password_change_keeps_server_and_host_pin_and_does_not_overwrite_shared_credential(manager, monkeypatch):
    settings, server, imports, _ = manager
    inputs(monkeypatch, ['', '', '', '', 'n'])
    monkeypatch.setattr(vps.getpass, 'getpass', lambda _: 'replacement-secret')
    assert vps.edit_server(settings, server)
    updated = vps.load()['servers'][0]
    assert updated['id'] == server['id'] and updated['host_key'] == server['host_key']
    assert updated['credential_id'] != 'Original'
    assert imports.call_args.args[0][0]['data']['password'] == 'replacement-secret'
    vps.setup_key.assert_called_once()


def test_empty_changes_and_cancel_do_not_write(manager, monkeypatch):
    settings, server, imports, _ = manager
    before = vps.CONFIG.read_text()
    inputs(monkeypatch, ['', '', '', '', 'n'])
    assert not vps.edit_server(settings, server)
    imports.assert_not_called()
    inputs(monkeypatch, ['2', '', '3', '', '0'])
    assert not vps.manage(settings)
    assert vps.CONFIG.read_text() == before


def test_target_change_invalidates_previous_telegram_identity(manager, monkeypatch):
    settings, server, _, _ = manager
    inputs(monkeypatch, ['192.0.2.2', '', '', '', 'n'])
    assert vps.edit_server(settings, server)
    updated = vps.load()['servers'][0]
    assert updated['id'] != server['id']
    assert 'host_key' not in vps.setup_key.call_args.args[0]
    assert server['id'] not in {s['id'] for s in vps.eligible()}


def test_nonroot_username_checked_with_sudo_and_reboot_disabled(manager, monkeypatch):
    settings, server, imports, docker = manager
    inputs(monkeypatch, ['', '', '', 'operator', 'n'])
    assert vps.edit_server(settings, server)
    updated = vps.load()['servers'][0]
    assert updated['id'] != server['id'] and not updated['reboot_ready']
    request = json.loads(docker.call_args.kwargs['input'])
    assert request['verify_only'] and request['expected_key'] == server['host_key']
    assert request['credential']['username'] == 'operator'
    vps.setup_key.assert_not_called()
    workflow = vps.build_workflow([updated])
    command = next(n for n in workflow['nodes'] if n['type'] == 'n8n-nodes-base.ssh')['parameters']['command']
    assert command.startswith('sudo -n /bin/bash -c ')
    assert vps.eligible() == []


def test_failed_ssh_verification_keeps_old_inventory_and_credential(manager, monkeypatch):
    settings, server, imports, _ = manager
    inputs(monkeypatch, ['', 'Renamed', '', '', 'n'])
    vps.setup_key.side_effect = vps.SetupError('SSH_AUTHENTICATION')
    before = vps.CONFIG.read_text()
    with pytest.raises(vps.SetupError):
        vps.edit_server(settings, server)
    assert vps.CONFIG.read_text() == before and settings['servers'] == [server]
    imports.assert_not_called()


def test_delete_last_server_removes_reboot_access_and_builds_empty_workflow(manager, monkeypatch):
    settings, server, imports, _ = manager
    inputs(monkeypatch, ['3', '1', 'n', '3', '1', 'y'])
    assert vps.manage(settings)
    assert vps.load()['servers'] == [] and vps.eligible() == []
    imports.assert_not_called()  # shared native credentials are retained
    workflow = vps.build_workflow([])
    assert not any(n['type'] == 'n8n-nodes-base.ssh' for n in workflow['nodes'])
    assert None not in workflow['connections']
    inputs(monkeypatch, ['0'])
    migrate = MagicMock()
    monkeypatch.setattr(vps, 'migrate', migrate)
    vps.main()
    migrate.assert_not_called()  # cannot resurrect a deleted inventory


def test_n8n_host_protection_survives_edit_and_delete(manager, monkeypatch):
    settings, server, _, _ = manager
    server['is_n8n_host'] = True
    vps.save(settings)
    inputs(monkeypatch, ['2', '1', '192.0.2.20', '', '', '', '0'])
    vps.main()
    saved = vps.load()
    assert {'192.0.2.1', '192.0.2.20'} <= set(saved['protected_hosts'])
    assert saved['servers'][0]['is_n8n_host']
    inputs(monkeypatch, ['3', '1', 'y'])
    vps.main()
    assert '192.0.2.1' in vps.load()['protected_hosts']


@pytest.mark.parametrize('values', [
    ['192.0.2.1', 'Duplicate', '', '', 'n'],
    ['192.0.2.2', 'Example VPS'],
    ['192.0.2.2', 'Other', '0'],
    ['192.0.2.2', 'Other', '', 'invalid user'],
])
def test_invalid_edit_does_not_mutate_saved_configuration(manager, monkeypatch, values):
    settings, _, imports, _ = manager
    before = vps.CONFIG.read_text()
    inputs(monkeypatch, values)
    with pytest.raises(ValueError):
        vps.edit_server(settings)
    imports.assert_not_called()
    assert vps.CONFIG.read_text() == before


def test_menu_rebuild_and_exit(manager, monkeypatch):
    inputs(monkeypatch, ['invalid', '4'])
    assert vps.manage(manager[0])
    inputs(monkeypatch, ['0'])
    assert not vps.manage(manager[0])



def test_saved_vps_listing_is_read_only_and_uses_update_order(manager, capsys):
    settings, server, imports, _ = manager
    server['is_n8n_host'] = True
    settings['servers'].append(dict(server, id='000000000002', name='Other VPS',
                                    host='192.0.2.2', is_n8n_host=False))
    vps.save(settings)
    before = vps.CONFIG.read_bytes()
    vps.list_saved()
    output = capsys.readouterr().out
    assert output.index('Other VPS') < output.index('Example VPS')
    assert '192.0.2.1:22 | ID 000000000001 [n8n host]' in output
    assert 'original-secret' not in output
    assert vps.CONFIG.read_bytes() == before
    imports.assert_not_called()


@pytest.mark.parametrize('username', ['root', 'operator'])
def test_rebuild_keeps_n8n_restart_mode_list_only(manager, username):
    _, remote, _, _ = manager
    host = dict(remote, id='000000000002', name='Controller', host='192.0.2.10',
                username=username, is_n8n_host=True)
    added = dict(remote, id='000000000003', name='New VPS', host='192.0.2.3')
    # Adding a server regenerates the workflow from the original template.
    for servers in ([host, remote], [host, remote, added]):
        workflow = vps.build_workflow(servers)
        ssh_nodes = [n for n in workflow['nodes'] if n['type'] == 'n8n-nodes-base.ssh']
        assert ssh_nodes[-1]['id'] == 'ssh-' + host['id']
        for node in ssh_nodes[:-1]:
            command = node['parameters']['command']
            assert 'NEEDRESTART_MODE=a' in command
            assert 'NEEDRESTART_MODE=l' not in command
        command = ssh_nodes[-1]['parameters']['command']
        assert 'NEEDRESTART_MODE=l' in command
        assert 'NEEDRESTART_MODE=a' not in command
        assert command.startswith('sudo -n /bin/bash -c ') == (username == 'operator')
        assert workflow['nodes'][0]['parameters']['rule']['interval'][0]['expression'] == '0 0 * * 1'
        assert workflow['settings']['timezone'] == 'Europe/London'
        assert workflow['active'] is False
