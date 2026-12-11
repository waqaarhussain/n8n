"""Full-stack backup validation and restore, restricted to a fresh Docker target."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
from urllib.parse import urlsplit

REQUIRED=('env','n8n.dump','n8n-data.tgz','config/settings.json','data/state.sqlite3','commit')
VOLUMES=('postgres_data','n8n_data','caddy_data','caddy_config')


def command(*args, **kwargs):
    return subprocess.run(list(args),check=True,**kwargs)


def compose(*args, **kwargs):
    return command('docker','compose',*args,**kwargs)


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def manifest(folder):
    files=sorted(p for p in folder.rglob('*') if p.is_file() and p.name!='SHA256SUMS')
    lines=[file_hash(p)+'  '+p.relative_to(folder).as_posix() for p in files]
    (folder/'SHA256SUMS').write_text('\n'.join(lines)+'\n')
    (folder/'SHA256SUMS').chmod(0o600)


def archive_safe(path, caddy=False):
    with tarfile.open(path,'r:gz') as archive:
        for member in archive:
            name=PurePosixPath(member.name)
            if (caddy and (not name.parts or name.parts[0] not in {'data','config'})):
                raise ValueError('Unexpected HTTPS archive path')
            if name.is_absolute() or '..' in name.parts or member.isdev() or member.isfifo():
                raise ValueError('Unsafe archive member')
            if member.issym() or member.islnk():
                link=PurePosixPath(member.linkname)
                if link.is_absolute() or '..' in link.parts:
                    raise ValueError('Unsafe archive link')


def validate(folder):
    folder=folder.resolve(strict=True)
    for relative in REQUIRED:
        if not (folder/relative).is_file(): raise ValueError('Incomplete backup')
    if any(p.is_symlink() for p in folder.rglob('*')): raise ValueError('Backup contains symlinks')
    values=dict(line.split('=',1) for line in (folder/'env').read_text().splitlines()
                if line and not line.startswith('#') and '=' in line)
    for key in ('N8N_IMAGE','N8N_ENCRYPTION_KEY','POSTGRES_PASSWORD'):
        if not values.get(key): raise ValueError('Missing saved environment setting')
    if not re.fullmatch(r'docker\.n8n\.io/n8nio/n8n@sha256:[0-9a-f]{64}',values['N8N_IMAGE']):
        raise ValueError('Backup must contain its original pinned n8n image digest')
    if not re.fullmatch(r'[0-9a-f]{40}',(folder/'commit').read_text().strip()): raise ValueError('Invalid saved revision')
    json.loads((folder/'config/settings.json').read_text())
    sums=folder/'SHA256SUMS'
    if (folder/'backup-format').exists() and not sums.is_file(): raise ValueError('Missing backup checksums')
    if sums.exists():
        recorded=set()
        for line in sums.read_text().splitlines():
            digest,relative=line.split('  ',1)
            name=PurePosixPath(relative)
            if name.is_absolute() or '..' in name.parts or not re.fullmatch(r'[0-9a-f]{64}',digest): raise ValueError('Invalid checksum entry')
            path=folder/relative
            if not path.is_file() or file_hash(path)!=digest: raise ValueError('Backup checksum mismatch')
            recorded.add(relative)
        actual={p.relative_to(folder).as_posix() for p in folder.rglob('*') if p.is_file() and p!=sums}
        if actual!=recorded: raise ValueError('Backup checksum list is incomplete')
    archive_safe(folder/'n8n-data.tgz')
    if (folder/'caddy-data.tgz').exists(): archive_safe(folder/'caddy-data.tgz',caddy=True)
    return folder


def fresh_target(root):
    if (root/'.env').exists() or (root/'.env').is_symlink(): raise ValueError('Restore requires a fresh target, not an existing installation')
    for relative in ('config','data'):
        path=root/relative
        if path.is_symlink() or (path.exists() and any(path.iterdir())): raise ValueError('Target already contains private data')
    for suffix in VOLUMES:
        result=subprocess.run(['docker','volume','inspect','waqaar-n8n_'+suffix],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if result.returncode==0: raise ValueError('Target already has Docker data volumes')
        if result.returncode!=1: raise ValueError('Could not inspect target volumes')


def stage(folder, root=None):
    root=Path.cwd() if root is None else root
    folder=validate(folder)
    fresh_target(root)
    shutil.copyfile(folder/'env',root/'.env');(root/'.env').chmod(0o600)
    for name in ('config','data'):
        shutil.copytree(folder/name,root/name,dirs_exist_ok=True)
    os.chown(root/'config',0,1000);(root/'config').chmod(0o750)
    for path in (root/'config').rglob('*'):
        os.chown(path,0,0);path.chmod(0o700 if path.is_dir() else 0o600)
    os.chown(root/'config/settings.json',0,1000);(root/'config/settings.json').chmod(0o640)
    for path in [root/'data',*(root/'data').rglob('*')]:
        os.chown(path,1000,1000);path.chmod(0o700 if path.is_dir() else 0o600)
    print('Staged the complete private config/data and original engine/encryption settings.')


def restore_database(folder):
    folder=validate(folder)
    # Never start n8n against a blank DB or let a setup wizard overwrite restored credentials.
    compose('pull','n8n',stdin=subprocess.DEVNULL)
    compose('up','-d','--wait','--wait-timeout','180','postgres',stdin=subprocess.DEVNULL)
    result=compose('exec','-T','postgres','psql','-X','-qAt','-v','ON_ERROR_STOP=1','-U','n8n','-d','n8n',
                   '-c',"SELECT count(*) FROM information_schema.tables WHERE table_schema='public';",
                   stdout=subprocess.PIPE,text=True,stdin=subprocess.DEVNULL)
    if result.stdout.strip()!='0': raise ValueError('PostgreSQL target is not empty; nothing overwritten')
    with (folder/'n8n.dump').open('rb') as stream:
        compose('exec','-T','postgres','pg_restore','-U','n8n','-d','n8n','--exit-on-error','--no-owner',stdin=stream,stderr=subprocess.PIPE)
    compose('run','-T','--rm','--no-deps','--user','0','--entrypoint','sh','-v',str(folder)+':/restore:ro',
            'n8n','-c','set -e; tar xzf /restore/n8n-data.tgz -C /home/node/.n8n; chown -R 1000:1000 /home/node/.n8n',stdin=subprocess.DEVNULL)
    if (folder/'caddy-data.tgz').exists():
        compose('--profile','https','run','-T','--rm','--no-deps','--user','0','--entrypoint','sh',
                '-v',str(folder)+':/restore:ro','caddy','-c','tar xzf /restore/caddy-data.tgz -C /',stdin=subprocess.DEVNULL)
    print('Restored n8n database, volume and any saved HTTPS proxy state.')



def rehost(folder):
    def values(path):
        return dict(line.split('=',1) for line in path.read_text().splitlines()
                    if line and not line.startswith('#') and '=' in line)
    old=values(folder/'env').get('N8N_PUBLIC_URL','')
    new=values(Path('.env')).get('N8N_PUBLIC_URL','')
    if old==new: return
    # A copied weekly workflow still points at the old host's SSH credential.
    # Pause it before n8n starts; don't update the old server by accident.
    result=compose('exec','-T','postgres','psql','-X','-qAt','-v','ON_ERROR_STOP=1','-U','n8n','-d','n8n',
                   '-c',"SELECT count(*) FROM workflow_entity WHERE id='VpsWeeklyUpdatesV1';",
                   stdout=subprocess.PIPE,text=True,stdin=subprocess.DEVNULL)
    if result.stdout.strip()!='0':
        compose('run','-T','--rm','--no-deps','n8n','n8n','unpublish:workflow','--id=VpsWeeklyUpdatesV1',stdin=subprocess.DEVNULL)
        print('Web address changed: weekly VPS maintenance paused. Update the saved n8n-host SSH target/inventory and republish it.')
    inventory=Path('config/vps.json')
    if inventory.exists():
        saved=json.loads(inventory.read_text())
        protected=set(saved.get('protected_hosts',[]))
        protected.update(h for h in (urlsplit(old).hostname,urlsplit(new).hostname) if h)
        # protected_hosts stores IPs only; hostnames are already handled by self detection.
        import ipaddress
        saved['protected_hosts']=[]
        for host in sorted(protected):
            try: saved['protected_hosts'].append(str(ipaddress.ip_address(host)))
            except ValueError: pass
        inventory.write_text(json.dumps(saved,indent=2)+'\n');inventory.chmod(0o600)

def main():
    os.umask(0o077)
    try:
        if len(sys.argv)!=3 or sys.argv[1] not in {'manifest','validate','stage','database','rehost'}:
            raise ValueError('Usage: restore.py {manifest|validate|stage|database|rehost} BACKUP_DIRECTORY')
        mode,folder=sys.argv[1],Path(sys.argv[2])
        if mode=='manifest': manifest(folder)
        elif mode=='validate': validate(folder);print('Backup checks passed.')
        elif mode=='stage': stage(folder)
        elif mode=='database': restore_database(folder)
        else: rehost(folder)
    except (ValueError,OSError,tarfile.TarError,subprocess.SubprocessError):
        raise SystemExit('Backup/restore failed. Check backup completeness, checksums and fresh-target requirements. No secret values printed.') from None


if __name__=='__main__': main()
