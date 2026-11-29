import json
import sqlite3
from unittest.mock import MagicMock

import pytest
import work_agent as agent
import work_tasks as tasks
import task_extract as bridge
from telegram_errors import TelegramError

SETTINGS={'chat_id':'123','token':'private'}


def message(text, identity=1, owner=123):
    return {'message':{'message_id':identity,'text':text,'chat':{'id':owner,'type':'private'},'from':{'id':owner}}}


def call(name,args):
    return {'role':'assistant','content':None,'tool_calls':[{'id':'call1','type':'function','function':{'name':name,'arguments':json.dumps(args)}}]}


@pytest.fixture
def state():
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    agent.init(db)
    api=MagicMock(return_value={'message_id':8})
    return db,api


def run(db,api,*answers):
    respond=MagicMock(side_effect=answers)
    for _ in answers:agent.tick(db,SETTINGS,api,100,respond)
    return respond


def seed(db,owner='123'):
    db.execute('INSERT INTO work_tasks(chat_id,input_id,title,source,source_key) VALUES (?,1,?,?,?)',(owner,'Supplier spreadsheet','fill spreadsheet for Alex','fill spreadsheet for alex'));db.commit()


def test_natural_question_reads_real_tasks_without_saving_notes(state):
    db,api=state;seed(db);seed(db,'999')
    agent.handle(db,SETTINGS,message('What reminders have I got?'),api)
    api.assert_called_once();assert api.call_args.args[2]['text']=='On it…'
    run(db,api,call('list_tasks',{'include_completed':False}),{'role':'assistant','content':'1. Complete the supplier spreadsheet for Alex.'})
    request=db.execute('SELECT * FROM work_agent_requests').fetchone()
    messages=json.loads(request['messages']);result=json.loads(messages[-2]['content'])
    assert len(result['tasks'])==1
    assert db.execute('SELECT count(*) FROM task_inputs').fetchone()[0]==0
    assert len(tasks.checklist(db,'123'))==1 and request['state']=='done'


def test_add_and_retry_deliver_once_without_replaying_tools(state):
    db,api=state
    update=message('fill spreadsheet for Alex')
    agent.handle(db,SETTINGS,update,api);agent.handle(db,SETTINGS,update,api)
    assert db.execute('SELECT count(*) FROM work_agent_requests').fetchone()[0]==1
    run(db,api,call('list_tasks',{'include_completed':False}),call('add_tasks',{'tasks':[{'title':'Complete spreadsheet for Alex','source':'fill spreadsheet for Alex'}]}))
    api.side_effect=TelegramError(429,retry_after=30)
    run(db,api,{'role':'assistant','content':'Saved the spreadsheet task.'})
    assert db.execute('SELECT state FROM work_agent_requests').fetchone()[0]=='ready'
    api.side_effect=None
    respond=MagicMock(side_effect=AssertionError('Provider must not be called again'))
    agent.tick(db,SETTINGS,api,200,respond)
    assert len(tasks.checklist(db,'123'))==1
    assert db.execute('SELECT state FROM work_agent_requests').fetchone()[0]=='done'


def test_invalid_tool_rolls_back_entire_batch_and_owner_isolation(state):
    db,api=state;seed(db);seed(db,'999')
    row={'id':1,'text':'done with spreadsheet'}
    with pytest.raises(ValueError):agent.execute(db,'123',row,'complete_tasks',{'ids':[1,2],'source':row['text']},True)
    assert len(tasks.checklist(db,'123'))==1
    with pytest.raises(ValueError):agent.execute(db,'123',row,'complete_tasks',{'ids':[1],'source':row['text']},False)
    with pytest.raises(ValueError):agent.execute(db,'123',row,'add_tasks',{'tasks':[{'title':'Invented','source':'not supplied'}]},True)
    assert not agent.handle(db,SETTINGS,message('secret',owner=999),api)


def test_completion_and_reopen_by_agent_require_current_evidence(state):
    db,api=state;seed(db)
    row={'id':1,'text':'I finished the spreadsheet'}
    agent.execute(db,'123',row,'complete_tasks',{'ids':[1],'source':row['text']},True);db.commit()
    assert not tasks.checklist(db,'123')
    assert agent.execute(db,'123',row,'list_tasks',{'include_completed':False})=={'tasks':[]}
    assert len(agent.execute(db,'123',row,'list_tasks',{'include_completed':True})['tasks'])==1
    row['text']='reopen the spreadsheet'
    agent.execute(db,'123',row,'reopen_tasks',{'ids':[1],'source':row['text']},True);db.commit()
    assert len(tasks.checklist(db,'123'))==1


def test_provider_failure_does_not_create_question_as_task(state):
    db,api=state
    agent.handle(db,SETTINGS,message('What is left?'),api)
    run(db,api,RuntimeError('provider private error'))
    assert not tasks.checklist(db,'123')
    assert 'couldn’t finish' in api.call_args.args[2]['text']
    assert 'private error' not in api.call_args.args[2]['text']


def test_queued_followup_receives_previous_answer_and_no_provider_for_shortcuts(state):
    db,api=state
    agent.handle(db,SETTINGS,message('Hello'),api)
    agent.handle(db,SETTINGS,message('What did you say?',2),api)
    run(db,api,{'role':'assistant','content':'Hello, send your work actions.'})
    respond=run(db,api,{'role':'assistant','content':'I asked for your work actions.'})
    assert any(m.get('content')=='Hello, send your work actions.' for m in respond.call_args.args[0])
    for text in ('tasks','done 1,2','reopen 1','reboot','1,2','/pause'):
        assert not agent.handle(db,SETTINGS,message(text,3),api)


def test_agent_provider_uses_pinned_model_existing_key_and_tools(monkeypatch):
    response=MagicMock();response.json.return_value={'choices':[{'message':call('list_tasks',{'include_completed':False})}]}
    client=MagicMock();client.__enter__.return_value.post.return_value=response
    monkeypatch.setattr(bridge.httpx,'Client',MagicMock(return_value=client))
    assert bridge.agent_step({'ai':{'api_key':'private','model':'school-model'}},[{'role':'user','content':'My tasks?'}])['tool_calls']
    args=client.__enter__.return_value.post.call_args.kwargs
    assert args['headers']['Authorization']=='Bearer private'
    assert args['json']['model']=='gpt-6.1-sol'
    assert args['json']['parallel_tool_calls'] is False
    assert {t['function']['name'] for t in args['json']['tools']}=={'list_tasks','add_tasks','complete_tasks','reopen_tasks'}


def test_bad_multi_add_rolls_back_all_and_ambiguous_reply_changes_nothing(state):
    db,api=state
    agent.handle(db,SETTINGS,message('supplier update'),api)
    run(db,api,call('list_tasks',{'include_completed':False}),
        call('add_tasks',{'tasks':[{'title':'Supplier update','source':'supplier update'},{'title':'Invented','source':'unknown'}]}),
        {'role':'assistant','content':'Which supplier update do you mean?'})
    assert not tasks.checklist(db,'123')
    assert 'Nothing changed' in db.execute('SELECT messages FROM work_agent_requests').fetchone()[0]


def test_tool_change_and_progress_are_one_transaction_even_if_save_fails(state):
    db,api=state
    agent.handle(db,SETTINGS,message('supplier update'),api)
    run(db,api,call('list_tasks',{'include_completed':False}))
    db.execute("""CREATE TRIGGER reject_progress BEFORE UPDATE OF messages ON work_agent_requests
        WHEN NEW.steps > OLD.steps BEGIN SELECT RAISE(ABORT,'simulated disk failure'); END""");db.commit()
    run(db,api,call('add_tasks',{'tasks':[{'title':'Supplier update','source':'supplier update'}]}))
    assert not tasks.checklist(db,'123')
    assert 'couldn’t finish' in api.call_args.args[2]['text']
