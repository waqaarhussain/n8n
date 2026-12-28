"""Private multi-VPS inventory, workflow generation and restricted reboot keys."""
import ast
from copy import deepcopy
import shlex
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.parse import urlsplit

CONFIG = Path('config/vps.json')
KEYS = Path('config/vps-keys')
WORKFLOW_ID = 'VpsWeeklyUpdatesV1'
# This dedicated key cannot execute arbitrary commands or forward connections.
KEY_VERSION = 2
FORCED_COMMAND = 'case "$SSH_ORIGINAL_COMMAND" in status) cat /proc/sys/kernel/random/boot_id;; reboot) flock -n /var/lock/n8n-weekly-apt.lock sh -c \'test ! -e /run/n8n-reboot-pending && touch /run/n8n-reboot-pending && /sbin/shutdown -r now\';; *) exit 126;; esac'


def run(*args, **kwargs):
    return subprocess.run(list(args), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=kwargs.pop('timeout', 120), **kwargs)


def docker(*args, **kwargs):
    return run('docker', 'compose', *args, **kwargs)


def load():
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else {'servers': [], 'telegram_reboot_enabled': False}


def save(value):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    temporary = CONFIG.with_suffix('.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
    temporary.replace(CONFIG)


def address(value):
    parsed = ipaddress.ip_address(value)
    return str(getattr(parsed, 'ipv4_mapped', None) or parsed)


def self_addresses():
    """Refresh protection from editor URL and local interfaces, not Ubuntu hostname."""
    addresses = {'127.0.0.1', '::1'}
    if Path('.env').exists():
        values = dict(line.split('=', 1) for line in Path('.env').read_text().splitlines()
                      if line and not line.startswith('#') and '=' in line)
        host = urlsplit(values.get('N8N_PUBLIC_URL', '')).hostname
        if host:
            addresses.add(host)
    try:
        for interface in json.loads(run('ip', '-j', 'address', 'show', timeout=5).stdout):
            addresses.update(x['local'] for x in interface.get('addr_info', []) if 'local' in x)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    normalized = set()
    for value in addresses:
        try: normalized.add(address(value))
        except ValueError: normalized.add(value)
    return normalized


def protected(server, settings=None):
    settings = load() if settings is None else settings
    return (server.get('is_n8n_host', False) or address(server['host']) in self_addresses()
            or address(server['host']) in {address(h) for h in settings.get('protected_hosts', [])})


def eligible(settings=None):
    settings = load() if settings is None else settings
    return [s for s in settings['servers'] if s.get('reboot_ready') and s.get('reboot_key_version') == KEY_VERSION and not protected(s, settings)]


def credential(identity):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity):
        raise ValueError('Invalid saved credential identity')
    path = '/tmp/waqaar-vps-' + secrets.token_hex(12) + '.json'
    try:
        docker('exec', '-T', 'n8n', 'sh', '-c',
               'umask 077; n8n export:credentials --id=' + identity + ' --decrypted --output=' + path)
        result = json.loads(docker('exec', '-T', 'n8n', 'cat', path).stdout)
        if len(result) != 1 or result[0].get('type') != 'sshPassword':
            raise ValueError('Expected one saved password SSH credential')
        return result[0]['data']
    finally:
        docker('exec', '-T', 'n8n', 'rm', '-f', path)


def import_value(value, kind):
    path = '/tmp/waqaar-vps-' + secrets.token_hex(12) + '.json'
    try:
        docker('exec', '-T', 'n8n', 'sh', '-c', 'umask 077; cat > ' + path, input=json.dumps(value))
        docker('exec', '-T', 'n8n', 'n8n', 'import:' + kind, '--input=' + path)
    finally:
        docker('exec', '-T', 'n8n', 'rm', '-f', path)


class SetupError(ValueError):
    """A fixed, non-secret diagnostic safe to show on the terminal."""


def setup_key(server, data):
    if protected(server):
        raise ValueError('The n8n host cannot receive a Telegram reboot key')
    if address(data['host']) != address(server['host']) or int(data.get('port', 22)) != int(server.get('port', 22)) or data.get('username') != 'root':
        raise ValueError('Saved SSH credential target differs from the VPS inventory')
    KEYS.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(KEYS, 0o700)
    key = KEYS/server['id']
    if not key.exists():
        run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key), '-C', 'n8n-reboot-only')
    os.chmod(key, 0o600)
    payload = {'credential': data, 'public_key': key.with_suffix('.pub').read_text().strip(),
               'forced_command': FORCED_COMMAND, 'expected_key': server.get('host_key', '')}
    try:
        # n8n's IMAP preload logs a startup banner to stdout. This isolated helper
        # must return JSON only; changing its env does not affect the n8n process.
        output = docker('exec', '-T', '-e', 'NODE_OPTIONS=', 'n8n', 'node', '-e', Path('scripts/vps-ssh-setup.cjs').read_text(),
                        input=json.dumps(payload), timeout=45)
    except subprocess.CalledProcessError as error:
        # Never echo arbitrary remote/CLI output, which may contain credentials.
        try:
            code = json.loads(error.stdout or '{}').get('setup_error')
        except (ValueError, AttributeError):
            code = None
        if code in {'SSH_AUTHENTICATION', 'SSH_CONNECT', 'SSH_HOST_KEY', 'SSH_ROOT_CHECK', 'SSH_KEY_INSTALL'}:
            raise SetupError(code) from None
        raise
    result = json.loads(output.stdout)
    host_key = result['host_key']
    if not re.fullmatch(r'[A-Za-z0-9@._+-]+ [A-Za-z0-9+/=]+', host_key):
        raise ValueError('Invalid SSH host key')
    server['host_key'] = host_key
    server['reboot_ready'] = True
    server['reboot_key_version'] = KEY_VERSION
    known = KEYS/(server['id'] + '.known_hosts')
    label = server['host'] if int(server.get('port', 22)) == 22 else '[' + server['host'] + ']:' + str(server['port'])
    known.write_text(label + ' ' + host_key + '\n')
    known.chmod(0o600)
    print('Restricted reboot key installed for: ' + server['name'] + ' (SSH host key pinned).')


def ssh_control(server_id, command):
    if command not in {"reboot", "status"}:
        raise ValueError("Unsupported reboot control command")
    settings = load()
    server = next((s for s in settings['servers'] if s['id'] == server_id), None)
    if not settings.get('telegram_reboot_enabled') or server is None or protected(server, settings) or not server.get('reboot_ready') or server.get('reboot_key_version') != KEY_VERSION:
        raise ValueError('Server is not permitted for Telegram reboot')
    if not re.fullmatch(r'[a-f0-9]{12}', server_id):
        raise ValueError('Invalid server identity')
    key, known = KEYS/server_id, KEYS/(server_id+'.known_hosts')
    if not key.is_file() or not known.is_file():
        raise ValueError('Reboot key is unavailable; use the VPS manager')
    # Remote authorized_keys forces FORCED_COMMAND even if this argument is changed.
    return run('ssh', '-i', str(key), '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
        '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(known),
        '-o', 'ConnectTimeout=5', '-p', str(server.get('port', 22)),
        'root@' + server['host'], command, timeout=12)


def reboot(server_id):
    return ssh_control(server_id, 'reboot')


def boot_id(server_id):
    value = ssh_control(server_id, 'status').stdout.strip()
    if not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', value):
        raise ValueError('Invalid remote boot identity')
    return value


def migrate(settings):
    if settings['servers']:
        return
    raw = docker('exec', '-T', 'postgres', 'psql', '-X', '-qAt', '-U', 'n8n', '-d', 'n8n',
                 '-c', "SELECT row_to_json(w) FROM (SELECT nodes FROM workflow_entity WHERE id='VpsWeeklyUpdatesV1') w;").stdout.strip()
    if not raw:
        return
    nodes = json.loads(raw)['nodes']
    ssh = next(n for n in nodes if n['type'] == 'n8n-nodes-base.ssh')
    cred_id = ssh['credentials']['sshPassword']['id']
    data = credential(cred_id)
    # Legacy display name was a JSON string constant in this task-owned node.
    code = next(n for n in nodes if n.get('name') == 'VPS display name')['parameters']['jsCode']
    match = re.search(r'vps_name:\s*("(?:\\.|[^"\\])*"|\'[^\']*\')', code)
    name = ast.literal_eval(match.group(1)) if match else input('Existing VPS display name: ').strip()
    server = {'id': secrets.token_hex(6), 'host': address(data['host']),
              'port': int(data.get('port', 22)), 'name': name, 'credential_id': cred_id,
              'credential_name': ssh['credentials']['sshPassword'].get('name', 'Weekly VPS SSH'),
              'is_n8n_host': False, 'reboot_ready': False}
    server['is_n8n_host'] = protected(server, settings)
    settings['servers'].append(server)
    save(settings)
    print('Kept existing VPS: ' + name)


def choose_server(settings):
    value = input('Server number [Enter cancels]: ').strip()
    if not value:
        return None
    if not value.isdigit() or not 1 <= int(value) <= len(settings['servers']):
        raise SetupError('Choose a listed server number')
    return settings['servers'][int(value)-1]


def edit_server(settings, original=None):
    """Validate a candidate before replacing the saved inventory or credentials."""
    old = credential(original['credential_id']) if original else {}
    def field(label, current):
        return input(label + (' [' + str(current) + ']' if current else '') + ': ').strip() or current
    host = field('VPS IP' if original else 'VPS IP [Enter cancels]', original['host'] if original else '')
    if not host:
        return False
    host = address(host)
    name = field('Display name', original['name'] if original else '')
    if (not name or len(name) > 100 or any(not c.isprintable() for c in name)
            or any(s is not original and s['name'].casefold() == name.casefold() for s in settings['servers'])):
        raise SetupError('Use a unique display name of 1 to 100 printable characters')
    if any(s is not original and address(s['host']) == host for s in settings['servers']):
        raise SetupError('That IP is already saved; choose Change for its existing entry')
    port = int(field('SSH port', original.get('port', 22) if original else 22))
    if not 1 <= port <= 65535:
        raise SetupError('SSH port must be between 1 and 65535')
    username = field('SSH username', old.get('username', 'root'))
    if not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_.-]{0,63}[$]?', username):
        raise SetupError('Use a valid SSH username')
    is_self = bool(original and protected(original, settings)) or host in self_addresses() or host in settings.get('protected_hosts', [])
    if not is_self:
        is_self = input('Is this the n8n host? [y/N]: ').strip().lower() == 'y'
    password = getpass.getpass('SSH password (hidden)' + (' [Enter keeps saved password]' if original else '') + ': ')
    password = password or old.get('password', '')
    if not password:
        raise SetupError('SSH password is required')
    data = {**old, 'host': host, 'port': port, 'username': username, 'password': password}
    target_changed = bool(original and (host != original['host'] or port != original.get('port', 22)
                                       or username != old.get('username', 'root')))
    sid = secrets.token_hex(6) if original is None or target_changed else original['id']
    server = deepcopy(original) if original and not target_changed else {}
    # Every credential edit gets its own identity, so unrelated workflows using
    # the original credential are never silently redirected to another server.
    cid = 'WeeklyVps_' + secrets.token_hex(6)
    if original and host == original['host'] and port == original.get('port', 22) and original.get('host_key'):
        server['host_key'] = original['host_key']
    server.update(id=sid, host=host, port=port, username=username, name=name,
                  credential_id=cid, credential_name='Weekly VPS ' + name,
                  is_n8n_host=is_self, reboot_ready=False)
    if original and data == old and name == original['name'] and is_self == original.get('is_n8n_host', False):
        print('No changes made.')
        return False
    if username == 'root' and not is_self:
        setup_key(server, data)
    else:
        # Non-root maintenance requires existing passwordless sudo. We never
        # grant sudo or install a root reboot key using a non-root credential.
        result = docker('exec', '-T', '-e', 'NODE_OPTIONS=', 'n8n', 'node', '-e',
                        Path('scripts/vps-ssh-setup.cjs').read_text(),
                        input=json.dumps({'credential': data, 'verify_only': True,
                                          'expected_key': server.get('host_key', '')}), timeout=45)
        server['host_key'] = json.loads(result.stdout)['host_key']
        if username != 'root':
            print('Weekly updates use sudo -n. Telegram reboot is unavailable for this non-root login.')
    import_value([{'id': cid, 'name': server['credential_name'], 'type': 'sshPassword', 'data': data}], 'credentials')
    if original:
        settings['servers'][settings['servers'].index(original)] = server
    else:
        settings['servers'].append(server)
    if is_self:
        hosts = settings.setdefault('protected_hosts', [])
        if host not in hosts:
            hosts.append(host)
    save(settings)
    print('Saved: ' + name)
    return True


def list_saved():
    if not CONFIG.exists():
        print('No saved multi-VPS inventory. Open the VPS manager to check the existing workflow.')
        return
    servers = sorted(load()['servers'], key=lambda s: bool(s.get('is_n8n_host')))
    print('Saved VPS inventory (weekly execution order after rebuild):')
    for i, server in enumerate(servers, 1):
        label = ' [n8n host]' if server.get('is_n8n_host') else ''
        print(f"{i}. {server['name']} | {server['host']}:{server.get('port', 22)} | ID {server['id']}{label}")
    if not servers:
        print('No servers saved.')


def manage(settings):
    while True:
        print('\nSaved VPS servers:')
        for number, server in enumerate(settings['servers'], 1):
            suffix = ' (n8n host; reboot blocked)' if protected(server, settings) else ''
            print(f"{number}. {server['name']} | {server['host']}:{server.get('port', 22)}{suffix}")
        print('\n1) Add\n2) Change\n3) Delete\n4) Rebuild weekly workflow / prepare saved servers\n0) Exit')
        choice = input('Choose action: ').strip()
        if choice in ('', '0'):
            return False
        if choice == '1':
            if edit_server(settings):
                return True
        elif choice == '2':
            server = choose_server(settings)
            if server and edit_server(settings, server):
                return True
        elif choice == '3':
            server = choose_server(settings)
            if server and input('Delete ' + server['name'] + ' from weekly updates and Telegram? [y/N]: ').strip().lower() == 'y':
                settings['servers'].remove(server)
                # Keep host protection and encrypted credentials: other workflows
                # may still use those credentials. Removing inventory disables
                # both new and previously opened Telegram reboot selections.
                save(settings)
                print('Removed: ' + server['name'])
                return True
        elif choice == '4':
            return True
        else:
            print('Choose a listed action.')


def build_workflow(servers):
    template = json.loads(Path('workflows/vps-weekly-updates.json').read_text())
    workflow = {**template, 'active':False, 'nodes':template['nodes'][:2], 'connections':{},
                'settings':{**template['settings'], 'saveExecutionProgress':True}}
    # Budget 50 minutes per VPS (45-minute remote wait, 46-minute client
    # deadline, connection/setup overhead); four hours for the usual small fleet.
    budget = max(14400, len(servers) * 3000 + 600)
    if budget > 86400:
        raise SetupError('Too many servers for one bounded maintenance workflow.')
    workflow['settings']['executionTimeout'] = budget
    # Running the host last reduces interruption to other maintenance work.
    ordered = sorted(servers, key=lambda s: bool(s.get('is_n8n_host')))
    results = []
    def link(a, b): workflow['connections'][a] = {'main':[[{'node':b, 'type':'main', 'index':0}]]}
    previous = None
    for i, server in enumerate(ordered):
        node_name = 'VPS name '+server['id']
        ssh_name = 'Update '+server['name']+' ['+server['id']+']'
        result_name = 'Result '+server['id']
        x = 240+i*720
        workflow['nodes'].append({'id':'name-'+server['id'], 'name':node_name, 'type':'n8n-nodes-base.code', 'typeVersion':2,
            'position':[x,0], 'parameters':{'jsCode':'return [{json: {vps_name: '+json.dumps(server['name'])+'}}];'}})
        ssh = json.loads(json.dumps(template['nodes'][3]))
        ssh.update(id='ssh-'+server['id'], name=ssh_name, position=[x+240,0], onError='continueRegularOutput', alwaysOutputData=True)
        # Keep the workflow's own host from restarting its services during apt.
        # Other VPSs retain the template's automatic service restart policy.
        if server.get('is_n8n_host'):
            ssh['parameters']['command'] = ssh['parameters']['command'].replace(
                'NEEDRESTART_MODE=a', 'NEEDRESTART_MODE=l', 1)
        if server.get('username', 'root') != 'root':
            ssh['parameters']['command'] = 'sudo -n /bin/bash -c ' + shlex.quote(ssh['parameters']['command'])
        ssh['credentials'] = {'sshPassword':{'id':server['credential_id'], 'name':server['credential_name']}}
        workflow['nodes'].append(ssh)
        code = """const r = $input.first()?.json || {};
const markers = String(r.stdout || '').match(/^N8N_REBOOT_REQUIRED=([01])$/gm) || [];
const ok = r.code === 0 && markers.length === 1;
return [{json:{maintenance_version:1, vps_name:NAME, update_status:ok?'success':'failed',
reboot_required:ok && markers[0].endsWith('1'),
 failure_reason:ok?null:([124,137].includes(r.code)?'timeout_unconfirmed':(r.error?'ssh_error':'package_or_result_error'))}}];""".replace('NAME', json.dumps(server['name']))
        workflow['nodes'].append({'id':'result-'+server['id'], 'name':result_name,'type':'n8n-nodes-base.code','typeVersion':2,
            'position':[x+480,0], 'parameters':{'jsCode':code}})
        link(node_name, ssh_name); link(ssh_name, result_name)
        if previous: link(previous, node_name)
        else:
            link(template['nodes'][0]['name'], node_name); link(template['nodes'][1]['name'], node_name)
        previous = result_name
        results.append(result_name)
    summary = {'id':'summary','name':'VPS reboot summary','type':'n8n-nodes-base.code','typeVersion':2,
        'position':[240+len(ordered)*720,0], 'parameters':{'jsCode':'return ['+','.join('$('+json.dumps(n)+').first()' for n in results)+'];'}}
    workflow['nodes'].append(summary)
    if previous:
        link(previous, summary['name'])
    else:
        for trigger in template['nodes'][:2]:
            link(trigger['name'], summary['name'])
    check = {'id':'check','name':'Any update failed?','type':'n8n-nodes-base.if','typeVersion':2.2,'position':[summary['position'][0]+240,0],
        'parameters':{'conditions':{'options':{'caseSensitive':True,'leftValue':'','typeValidation':'strict','version':2},
        'conditions':[{'id':'failed','leftValue':"={{ $('VPS reboot summary').all().some(i => i.json.update_status !== 'success') }}",'rightValue':True,
        'operator':{'type':'boolean','operation':'true','singleValue':True}}], 'combinator':'and'},'options':{}}}
    workflow['nodes'].append(check); link(summary['name'], check['name'])
    workflow['nodes'].append({'id':'failed','name':'Review VPS updates','type':'n8n-nodes-base.stopAndError','typeVersion':1,
        'position':[check['position'][0]+240,-100],'parameters':{'errorMessage':'One or more VPS updates failed. Inspect each SSH/result node; other servers were still attempted.'}})
    workflow['connections'][check['name']] = {'main':[[{'node':'Review VPS updates','type':'main','index':0}],[]]}
    # Preserve the native daily/weekly schedule settings in the existing template.
    return workflow


def main(keys_only=False):
    os.umask(0o077)
    stage = 'loading saved inventory'
    try:
        settings = load()
        stage = 'reading existing workflow'
        if not CONFIG.exists():
            migrate(settings)
        # Persist protection through edits/deletion even for older inventories
        # that recorded only the per-server flag.
        hosts = settings.setdefault('protected_hosts', [])
        for server in settings['servers']:
            if protected(server, settings) and server['host'] not in hosts:
                hosts.append(server['host'])
        stage = 'managing saved servers'
        if not keys_only and not manage(settings):
            return
        for server in settings['servers']:
            label = json.dumps(server['name'], ensure_ascii=True)
            stage = 'checking protection for ' + label
            if protected(server, settings) or server.get('username', 'root') != 'root':
                if protected(server, settings):
                    server['is_n8n_host'] = True
                server['reboot_ready'] = False
            elif not server.get('reboot_ready') or server.get('reboot_key_version') != KEY_VERSION or not (KEYS/server['id']).is_file() or not (KEYS/(server['id']+'.known_hosts')).is_file():
                stage = 'exporting saved SSH credential for ' + label
                print('Preparing reboot access for ' + label + '...', flush=True)
                data = credential(server['credential_id'])
                stage = 'installing restricted reboot key for ' + label
                setup_key(server, data)
            stage = 'saving inventory for ' + label
            save(settings)
        if keys_only:
            print('Reboot controls upgraded. Weekly workflow and schedule unchanged. No servers were rebooted.')
            return
        stage = 'importing weekly workflow'
        import_value(build_workflow(settings['servers']), 'workflow')
        stage = 'enabling reboot controls'
        settings['telegram_reboot_enabled'] = True
        save(settings)
        print('Imported INACTIVE: VPS weekly updates. Publish it again for Mondays 00:00 UK.')
        print('Saved display names are used in Telegram. Send reboot to select one or more eligible servers.')
        print('The n8n host updates last and cannot be rebooted through Telegram. No upgrades or reboots were run by setup.')
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, StopIteration, EOFError) as error:
        # Exception text and captured CLI output can include secrets.
        detail = type(error).__name__
        if isinstance(error, subprocess.CalledProcessError):
            detail += ' exit=' + str(error.returncode)
        if isinstance(error, SetupError):
            detail = str(error)
        raise SystemExit('VPS setup failed while ' + stage + ' (' + detail + '). '
                         'Saved inventory is kept. Share this message; no secret values are included.') from None


if __name__ == '__main__':
    if sys.argv[1:] == ['--list']:
        list_saved()
    else:
        main(keys_only=sys.argv[1:] == ['--keys-only'])

