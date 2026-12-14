import importlib.util
from pathlib import Path


def test_helper_menu_number_continues_selected_flow(monkeypatch):
    path = Path(__file__).resolve().parents[1]/'scripts/helper-menu.py'
    spec = importlib.util.spec_from_file_location('helper_menu', path)
    menu = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(menu)
    inputs = iter(['bad', str(next(i for i, (command, _) in enumerate(menu.OPTIONS, 1) if command == 'stats'))])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    assert menu.choose() == 'stats'
    monkeypatch.setattr('builtins.input', lambda _: '0')
    assert menu.choose() is None
    commands = {command for command, _ in menu.OPTIONS}
    assert {'stats', 'stats-reset', 'school-import', 'telegram', 'update', 'check-icloud'} <= commands


def test_shortcut_install_is_idempotent_and_preserves_other_commands(tmp_path):
    path = Path(__file__).resolve().parents[1]/'scripts/install-helper.py'
    spec = importlib.util.spec_from_file_location('install_helper', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = tmp_path/'n8n-live'
    target.write_text('target')
    shortcut = tmp_path/'school-import'
    module.install_shortcut(shortcut, target, 'fallback')
    module.install_shortcut(shortcut, target, 'fallback')
    assert shortcut.resolve() == target
    shortcut.unlink()
    shortcut.write_text('another project')
    module.install_shortcut(shortcut, target, 'fallback')
    assert shortcut.read_text() == 'another project'


def test_vps_shortcut_and_legacy_alias_are_installed(monkeypatch):
    path = Path(__file__).resolve().parents[1]/'scripts/install-helper.py'
    spec = importlib.util.spec_from_file_location('install_helper_vps', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    installed = {}
    monkeypatch.setattr(module, 'install_shortcut', lambda shortcut, target, fallback:
                        installed.update({shortcut.name: (target, fallback)}))
    module.main()
    assert installed['vps'] == (Path('/usr/local/bin/n8n-live'), 'sudo n8n-live vps')
    assert 'vps-manage' in installed
    runner = (path.parent/'n8n-live').read_text()
    assert '[[ $(basename "$0") == vps ]] && cmd=vps' in runner
    assert 'vps|vps-manage) backup; python3 scripts/vps.py' in runner
