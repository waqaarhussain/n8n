"""Bounded, persisted work-task agent. The model never receives database access."""
import json
import re
import sqlite3
import subprocess
import time

import work_tasks as tasks
from telegram_errors import TelegramError


def init(db):
    tasks.init(db)
    db.execute('''CREATE TABLE IF NOT EXISTS work_agent_requests (
      id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, message_id INTEGER NOT NULL,
      text TEXT NOT NULL, messages TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
      next_attempt REAL NOT NULL DEFAULT 0, steps INTEGER NOT NULL DEFAULT 0,
      UNIQUE(chat_id,message_id))''')
    if 'error_code' not in {r[1] for r in db.execute('PRAGMA table_info(work_agent_requests)')}:
        db.execute("ALTER TABLE work_agent_requests ADD COLUMN error_code TEXT NOT NULL DEFAULT ''")
    db.commit()


def handle(db, settings, update, api, now=None):
    message = update.get('message') or {}
    raw = message.get('text','').strip()
    text = raw.casefold()
    # The owner gate also runs in work_bot.poll. Keep this boundary safe alone.
    if (message.get('chat',{}).get('type')!='private'
        or str(message.get('chat',{}).get('id'))!=str(settings['chat_id'])
        or str(message.get('from',{}).get('id'))!=str(settings['chat_id'])
        or message.get('from',{}).get('is_bot')
        or any(message.get(k) for k in ('forward_origin','forward_date','via_bot'))): return False
    if (not raw or text.startswith('/') or text in {'tasks','todo','completed','help','reboot','cancel'}
        or re.fullmatch(r'[0-9]+(?:\s*,\s*[0-9]+)*',text)
        or re.fullmatch(r'(done|reopen)(?:\s+[0-9,\s]*)?',text)): return False
    if len(raw)>4000:
        tasks.send(settings,api,'Please split your message into chunks of up to 4,000 characters.')
        return True
    init(db)
    # Only completed exchanges enter conversational context. All tool work is
    # persisted separately; retries resume it without replaying mutations.
    previous = db.execute("SELECT text,messages FROM work_agent_requests WHERE chat_id=? AND state='done' ORDER BY id DESC LIMIT 3",
                          (str(settings['chat_id']),)).fetchall()
    history=[]
    for row in reversed(previous):
        history += [{'role':'user','content':row['text']},{'role':'assistant','content':json.loads(row['messages'])[-1]['content']}]
    history.append({'role':'user','content':raw})
    added=db.execute('INSERT OR IGNORE INTO work_agent_requests(chat_id,message_id,text,messages) VALUES (?,?,?,?)',
                     (str(settings['chat_id']),message['message_id'],raw,json.dumps(history))).rowcount
    db.commit()
    if added:
        # Immediate acknowledgement without incorrectly claiming tasks were added.
        tasks.send(settings,api,'On it…')
    return True


class AgentError(Exception):
    def __init__(self, code):
        self.code=code
        super().__init__(code)


def step(messages):
    result=subprocess.run(['docker','compose','exec','-T','school-bridge','python','task_extract.py'],
        input=json.dumps({'mode':'agent','messages':messages}),text=True,check=False,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=55)
    if result.returncode:
        found=re.search(r'^WORK_AI_ERROR:(HTTP_[1-5][0-9]{2}|API_TIMEOUT|API_CONNECTION|INVALID_RESPONSE|BRIDGE_ERROR)$',result.stderr or '',re.MULTILINE)
        raise AgentError(found.group(1) if found else 'BRIDGE_EXECUTION')
    return json.loads(result.stdout)


def numbered(rows):
    counters={False:0,True:0}
    result=[]
    for row in rows:
        item=dict(row)
        state=bool(item['completed']);counters[state]+=1
        item['number']=counters[state]
        result.append(item)
    return result


def prepare_reply(db, owner, messages, answer):
    view=answer.get('list_view','none')
    current=messages[max(i for i,m in enumerate(messages) if m.get('role')=='user')+1:]
    changed=any(m.get('role')=='tool' and (json.loads(m['content']).get('saved') or json.loads(m['content']).get('changed_ids')) for m in current)
    if changed: view='active'
    if view not in {'active','completed'}:
        return [{'text':answer['content']}]
    completed=view=='completed'
    rows=tasks.checklist(db,owner,completed)
    ids=[r['id'] for r in rows]
    # The application owns all list numbering, including model replies.
    # Discard accidental model-written numbered lines rather than leaking IDs.
    prose='\n'.join(line for line in answer['content'].splitlines()
                    if not re.match(r'^\s*(?:\[\d+\]|\d+[.)])',line)).strip()
    parts=[]
    for offset in range(0,max(1,len(rows)),8):
        text=tasks.render(rows[offset:offset+8], 'Completed tasks' if completed else 'Your work checklist',
                          offset=offset,completed=completed)
        if offset==0 and prose: text=prose+'\n\n'+text
        parts.append({'text':text,'ids':ids,'completed':completed})
    return parts


def execute(db, owner, request, name, args, read=False):
    if name=='list_tasks':
        if set(args)!={'include_completed'} or type(args['include_completed']) is not bool: raise ValueError()
        rows=db.execute('SELECT id,title,source,completed FROM work_tasks WHERE chat_id=? AND (? OR completed=0) ORDER BY id',
                        (owner,args['include_completed'])).fetchall()
        if len(rows)>200: raise ValueError('Use numbered list for large archives')
        return {'tasks':numbered(rows)}
    if not read: raise ValueError('Read tasks before changing them')
    if name=='add_tasks':
        if set(args)!={'tasks'} or not isinstance(args['tasks'],list) or not 1<=len(args['tasks'])<=30: raise ValueError()
        for draft in args['tasks']:
            if (set(draft)!={'title','source'} or not isinstance(draft['title'],str)
                or not 1<=len(draft['title'].strip())<=180 or not isinstance(draft['source'],str)
                or not draft['source'].strip() or draft['source'] not in request['text']): raise ValueError()
        for draft in args['tasks']:
            db.execute('INSERT OR IGNORE INTO work_tasks(chat_id,input_id,title,source,source_key) VALUES (?,?,?,?,?)',
                (owner,-request['id'],re.sub(r'\s+',' ',draft['title']).strip(),draft['source'],tasks.key(draft['source'])))
        return {'saved':True,'tasks':numbered(tasks.checklist(db,owner))}
    if name in {'complete_tasks','reopen_tasks'}:
        if (set(args)!={'ids','source'} or not isinstance(args['source'],str)
            or not args['source'].strip() or args['source'] not in request['text']
            or not isinstance(args['ids'],list) or not 1<=len(args['ids'])<=30
            or any(type(i) is not int for i in args['ids'])): raise ValueError()
        ids=sorted(set(args['ids']))
        rows=db.execute('SELECT id FROM work_tasks WHERE chat_id=? AND id IN ('+','.join('?' for _ in ids)+')',(owner,*ids)).fetchall()
        if len(rows)!=len(ids): raise ValueError('Unknown task')
        db.executemany('UPDATE work_tasks SET completed=? WHERE chat_id=? AND id=?',
            [(int(name=='complete_tasks'),owner,i) for i in ids])
        return {'changed_ids':ids,'completed':name=='complete_tasks'}
    raise ValueError('Unknown tool')


def prefetch(db, owner, request_id):
    # Perform the mandatory owner-scoped read locally, before spending an AI
    # request. Tool results remain untrusted data in the model's input.
    opened=execute(db,owner,{},'list_tasks',{'include_completed':False})
    completed=db.execute('SELECT id,title,source,completed,ROW_NUMBER() OVER (ORDER BY id) AS number FROM work_tasks WHERE chat_id=? AND completed=1 ORDER BY id DESC LIMIT 20',(owner,)).fetchall()
    opened['recent_completed_tasks']=[dict(r) for r in sorted(completed,key=lambda r:r['id'])]
    opened['completed_archive_may_have_more']=True
    call_id='local_snapshot_'+str(request_id)
    return [{'role':'assistant','content':None,'tool_calls':[{
        'id':call_id,'type':'function','function':{'name':'list_tasks','arguments':'{"include_completed":false}'}}]},
        {'role':'tool','tool_call_id':call_id,'content':json.dumps(opened)}]


def drain(db, settings, api):
    # Continue runnable tool steps without an idle poll delay between them.
    # tick persists each step before returning, including delivery retries.
    for _ in range(9):
        if not tick(db,settings,api): break


def tick(db, settings, api, now=None, respond=None):
    now=time.time() if now is None else now
    init(db)
    # FIFO: a follow-up must not overtake the request it refers to.
    row=db.execute("SELECT * FROM work_agent_requests WHERE chat_id=? AND state!='done' ORDER BY id LIMIT 1",
                   (str(settings['chat_id']),)).fetchone()
    if not row or row['next_attempt']>now: return
    messages=json.loads(row['messages'])
    if row['steps']==0 and row['state']!='ready':
        previous=db.execute("SELECT text,messages FROM work_agent_requests WHERE chat_id=? AND state='done' AND id<? ORDER BY id DESC LIMIT 3",(str(settings['chat_id']),row['id'])).fetchall()
        messages=[]
        for previous_row in reversed(previous):
            messages += [{'role':'user','content':previous_row['text']},{'role':'assistant','content':json.loads(previous_row['messages'])[-1]['content']}]
        messages.append({'role':'user','content':row['text']})
    if row['state']!='ready':
        db.execute('UPDATE work_agent_requests SET next_attempt=? WHERE id=?',(now+90,row['id']));db.commit()
        try:
            if row['steps']==0:
                messages += prefetch(db,str(settings['chat_id']),row['id'])
            if row['steps']>=8: raise ValueError('Step limit')
            answer=(respond or step)(messages)
            if answer.get('role')!='assistant': raise ValueError()
            calls=answer.get('tool_calls') or []
            if calls:
                if len(calls)!=1: raise ValueError()
                call=calls[0];args=json.loads(call['function']['arguments'])
                read=any(m.get('role')=='tool' and json.loads(m['content']).get('tasks') is not None for m in messages)
                db.execute('BEGIN IMMEDIATE')
                db.execute('SAVEPOINT agent_tool')
                try:
                    result=execute(db,str(settings['chat_id']),row,call['function']['name'],args,read)
                    db.execute('RELEASE agent_tool')
                except (ValueError,TypeError,KeyError,sqlite3.IntegrityError):
                    db.execute('ROLLBACK TO agent_tool');db.execute('RELEASE agent_tool')
                    result={'error':'Nothing changed. Invalid, unknown or conflicting tasks; ask the owner to clarify.'}
                messages += [answer,{'role':'tool','tool_call_id':call['id'],'content':json.dumps(result)}]
                # Tool mutations and their results commit together. A process
                # crash cannot replay a change whose result was not persisted.
                db.execute('UPDATE work_agent_requests SET messages=?,steps=steps+1,next_attempt=0 WHERE id=?',(json.dumps(messages),row['id']))
                db.commit()
                return True
            if not isinstance(answer.get('content'),str) or not 1<=len(answer['content'].strip())<=3500: raise ValueError()
            answer['delivery_parts']=prepare_reply(db,str(settings['chat_id']),messages,answer)
            messages.append(answer)
        except Exception as error:
            db.rollback()
            code=error.code if isinstance(error,AgentError) else 'REQUEST_FAILED'
            print('Work agent unavailable ('+code+').',flush=True)
            db.execute('UPDATE work_agent_requests SET error_code=? WHERE id=?',(code,row['id']))
            # Never turn questions into tasks when the provider is unavailable.
            messages.append({'role':'assistant','content':'I couldn’t finish that AI request. Your existing tasks are safe. Send tasks to view the current list, or try your message again.'})
        db.execute("UPDATE work_agent_requests SET messages=?,state='ready',next_attempt=0 WHERE id=?",(json.dumps(messages),row['id']));db.commit()
    try:
        for part in messages[-1].get('delivery_parts',[{'text':messages[-1]['content']}]):
            result=tasks.send(settings,api,part['text'])
            if 'ids' in part:
                tasks.remember_view(db,settings['chat_id'],result,part['ids'],part['completed'])
    except TelegramError as error:
        db.execute('UPDATE work_agent_requests SET next_attempt=? WHERE id=?',(now+max(30,error.retry_after),row['id']));db.commit()
        return
    db.execute("UPDATE work_agent_requests SET state='done' WHERE id=?",(row['id'],));db.commit()
    return True
