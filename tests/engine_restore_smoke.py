"""Real engine/database/full-restore check on disposable CI-only Docker volumes."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import restore
import stats
import telegram
import onedrive_backup

IMAGE=os.environ['TEST_N8N_IMAGE']
assert os.environ.get('CI')=='true', 'Run only in a disposable CI runner.'
assert IMAGE.startswith('docker.n8n.io/n8nio/n8n:')
for suffix in restore.VOLUMES:
    exists=subprocess.run(['docker','volume','inspect','waqaar-n8n_'+suffix],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    assert exists.returncode==1, 'Refusing to touch pre-existing project volumes.'


def run(*args,**kwargs):
    return subprocess.run(list(args),check=True,**kwargs)


def compose(*args,**kwargs):
    return run('docker','compose',*args,**kwargs)


def sql(query):
    return compose('exec','-T','postgres','psql','-X','-qAt','-v','ON_ERROR_STOP=1','-U','n8n','-d','n8n',
                   input=query,text=True,stdout=subprocess.PIPE).stdout.strip()


def ready():
    for _ in range(90):
        result=subprocess.run(['docker','compose','exec','-T','n8n','node','-e',
            "fetch('http://127.0.0.1:5678/healthz/readiness').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if result.returncode==0:return
        time.sleep(1)
    compose('logs','--tail','80','n8n')
    raise AssertionError('Disposable engine did not become ready')


COMPOSE='''name: waqaar-n8n
services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: n8n
      POSTGRES_DB: n8n
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes: [postgres_data:/var/lib/postgresql/data]
    healthcheck:
      test: [CMD-SHELL, pg_isready -U n8n -d n8n]
      interval: 1s
      retries: 60
  n8n:
    image: ${N8N_IMAGE}
    environment:
      DB_TYPE: postgresdb
      DB_POSTGRESDB_HOST: postgres
      DB_POSTGRESDB_DATABASE: n8n
      DB_POSTGRESDB_USER: n8n
      DB_POSTGRESDB_PASSWORD: ${POSTGRES_PASSWORD}
      N8N_ENCRYPTION_KEY: ${N8N_ENCRYPTION_KEY}
      N8N_DIAGNOSTICS_ENABLED: 'false'
      N8N_VERSION_NOTIFICATIONS_ENABLED: 'false'
      N8N_SECURE_COOKIE: 'false'
    volumes: [n8n_data:/home/node/.n8n]
    depends_on:
      postgres:
        condition: service_healthy
  caddy:
    image: caddy:2-alpine
    profiles: [https]
    volumes: [caddy_data:/data, caddy_config:/config]
volumes:
  caddy_data:
  caddy_config:
  postgres_data:
  n8n_data:
'''

with tempfile.TemporaryDirectory() as temporary:
    base=Path(temporary);old=base/'old';new=base/'new';backup=base/'backup'
    old.mkdir();new.mkdir();backup.mkdir(mode=0o700)
    digest=run('docker','image','inspect',IMAGE,'--format','{{index .RepoDigests 0}}',text=True,stdout=subprocess.PIPE).stdout.strip()
    env='N8N_IMAGE='+digest+'\nPOSTGRES_PASSWORD=ci-only-password\nN8N_ENCRYPTION_KEY='+('a'*64)+'\nN8N_PUBLIC_URL=https://192.0.2.10\n'
    for target in (old,new):
        (target/'compose.yml').write_text(COMPOSE)
        (target/'scripts').mkdir();shutil.copyfile(ROOT/'scripts/stats.sql',target/'scripts/stats.sql')
    (old/'.env').write_text(env)
    os.chdir(old)
    try:
        compose('up','-d','n8n');ready()
        owner_script="""fetch('http://127.0.0.1:5678/rest/owner/setup', {
          method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({email:'owner@example.com',firstName:'Restore',lastName:'Test',password:'RestoreTestOnly928!'})
        }).then(async r=>{if(!r.ok)throw new Error('Owner setup HTTP '+r.status)}).catch(e=>{console.error(e.message);process.exit(1)})"""
        compose('exec','-T','n8n','node','-e',owner_script)
        workflow={'id':'RestoreSmokeWorkflow','name':'Restore smoke','nodes':[{'id':'manual','name':'Manual','type':'n8n-nodes-base.manualTrigger','typeVersion':1,'parameters':{},'position':[0,0]}],'connections':{},'settings':{},'active':False}
        credential=[{'id':'RestoreSmokeCredential','name':'Restore test SSH','type':'sshPassword','data':{'host':'192.0.2.1','port':22,'username':'root','password':'ssh-test-only'}}]
        for filename,payload,kind in (('workflow.json',workflow,'workflow'),('credential.json',credential,'credentials')):
            compose('exec','-T','n8n','sh','-c','cat > /tmp/'+filename,input=json.dumps(payload),text=True)
            compose('exec','-T','n8n','n8n','import:'+kind,'--input=/tmp/'+filename)
        maintenance={**workflow,'id':'VpsWeeklyUpdatesV1','name':'Maintenance restore smoke',
                     'nodes':[{'id':'schedule','name':'Inert yearly test','type':'n8n-nodes-base.scheduleTrigger',
                               'typeVersion':1.2,'position':[0,0],
                               'parameters':{'rule':{'interval':[{'field':'cronExpression','expression':'0 0 1 1 *'}]}}}]}
        compose('exec','-T','n8n','sh','-c','cat > /tmp/maintenance.json',input=json.dumps(maintenance),text=True)
        compose('exec','-T','n8n','n8n','import:workflow','--input=/tmp/maintenance.json')
        compose('exec','-T','n8n','n8n','publish:workflow','--id=VpsWeeklyUpdatesV1')
        password=sql('SELECT password FROM "user" WHERE email=\'owner@example.com\';')
        assert password.startswith('$2'), 'Owner password must be a real stored hash'
        # Read the real schema and install the guarded stats extension, rather
        # than testing only a schema fixture from an older n8n version.
        stats.sql=sql;stats.install()
        telegram.verify_schema()
        onedrive_backup.idle_wait()
        assert any(r['name']=='Restore smoke' for r in telegram.workflows())
        (backup/'env').write_text(env)
        (backup/'commit').write_text(run('git','-c','safe.directory='+str(ROOT),'-C',str(ROOT),'rev-parse','HEAD',stdout=subprocess.PIPE,text=True).stdout)
        (backup/'backup-format').write_text('1\n')
        run('git','-c','safe.directory='+str(ROOT),'-C',str(ROOT),'bundle','create',str(backup/'source.bundle'),'HEAD')
        run('git','-c','safe.directory='+str(ROOT),'-C',str(ROOT),'bundle','verify',str(backup/'source.bundle'))
        (backup/'config/vps-keys').mkdir(parents=True)
        (backup/'config/settings.json').write_text('{"smoke_test":true}')
        (backup/'config/telegram.json').write_text('{"token":"ci-test-only","chat_id":"123"}')
        (backup/'config/vps.json').write_text('{"servers":[],"telegram_reboot_enabled":true}')
        (backup/'config/vps-keys/server').write_text('ci-test-private-key')
        (backup/'config/vps-keys/server.known_hosts').write_text('ci-test-host-pin')
        (backup/'data').mkdir()
        for name in ('state.sqlite3','telegram.sqlite3'):
            with sqlite3.connect(backup/'data'/name) as db:
                db.execute('CREATE TABLE restore_marker(value TEXT)');db.execute("INSERT INTO restore_marker VALUES ('preserved')")
        compose('stop','n8n')
        with (backup/'n8n.dump').open('wb') as stream:
            compose('exec','-T','postgres','pg_dump','-U','n8n','-d','n8n','-Fc',stdout=stream)
        compose('run','-T','--rm','--no-deps','--user','0','--entrypoint','sh','-v',str(backup)+':/backup',
                'n8n','-c','tar czf /backup/n8n-data.tgz -C /home/node/.n8n .')
        compose('--profile','https','run','-T','--rm','--no-deps','--entrypoint','sh','-v',str(backup)+':/backup',
                'caddy','-c','printf certificate-test > /data/restore-cert-marker; printf config-test > /config/restore-config-marker; tar czf /backup/caddy-data.tgz -C / data config')
        restore.manifest(backup);restore.validate(backup)
        compose('--profile','https','down','-v','--remove-orphans')
        os.chdir(new)
        restore.stage(backup)
        restore.restore_database(backup)
        # A migration pauses the old host's maintenance target before startup.
        restore.rehost(backup)
        markers=compose('--profile','https','run','-T','--rm','--no-deps','--entrypoint','sh',
            'caddy','-c','cat /data/restore-cert-marker /config/restore-config-marker',stdout=subprocess.PIPE,text=True).stdout
        assert markers=='certificate-testconfig-test'
        compose('up','-d','n8n');ready()
        compose('exec','-T','n8n','n8n','export:workflow','--id=VpsWeeklyUpdatesV1','--output=/tmp/maintenance-check.json')
        exported_workflow=json.loads(compose('exec','-T','n8n','cat','/tmp/maintenance-check.json',stdout=subprocess.PIPE,text=True).stdout)
        assert exported_workflow[0]['active'] is False
        assert sql('SELECT password FROM "user" WHERE email=\'owner@example.com\';')==password
        assert sql('SELECT name FROM workflow_entity WHERE id=\'RestoreSmokeWorkflow\';')=='Restore smoke'
        compose('exec','-T','n8n','n8n','export:credentials','--all','--decrypted','--output=/tmp/restore-check.json')
        exported=json.loads(compose('exec','-T','n8n','cat','/tmp/restore-check.json',stdout=subprocess.PIPE,text=True).stdout)
        assert exported[0]['data']==credential[0]['data'], 'Saved encryption key must decrypt the original credential'
        for relative in ('config/telegram.json','config/vps-keys/server','config/vps-keys/server.known_hosts'):
            assert Path(relative).read_bytes()==(backup/relative).read_bytes()
        assert json.loads(Path('config/vps.json').read_text())['telegram_reboot_enabled'] is True
        for name in ('state.sqlite3','telegram.sqlite3'):
            with sqlite3.connect(Path('data')/name) as db:
                assert db.execute('SELECT value FROM restore_marker').fetchone()[0]=='preserved'
        stats.install();telegram.verify_schema()
        print('Real n8n full restore passed: owner password, encrypted credential, workflow, actual helper schema, bot settings, SSH keys/host pins, HTTPS proxy state, maintenance pause and SQLite state.')
    finally:
        compose('--profile','https','down','-v','--remove-orphans')
        os.chdir(ROOT)
