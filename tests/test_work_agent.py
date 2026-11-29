import json
import sqlite3
import httpx
import subprocess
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


def provider_response(output):
    return {'status':'completed','output':output}


def response_call():
    return {'type':'function_call','id':'fc_1','call_id':'call_1',
            'name':'list_tasks','arguments':json.dumps({'include_completed':False})}


def response_text(text, list_view="none"):
    return {'type':'message','id':'msg_1','role':'assistant','status':'completed',
            'content':[{'type':'output_text','text':json.dumps({'reply':text,'list_view':list_view}),'annotations':[]}]}


def test_responses_roundtrip_preserves_reasoning_calls_and_private_tool_results(state,monkeypatch):
    db,api=state;seed(db)
    reasoning={'type':'reasoning','id':'rs_1','summary':[],'encrypted_content':'encrypted-private-state'}
    requests=[]
    def transport(request):
        assert request.url.path=='/v1/responses', 'GPT-6.1 tool calls require Responses'
        payload=json.loads(request.content);requests.append(payload)
        assert payload['model']=='gpt-6.1-sol' and payload['store'] is False
        assert payload['reasoning']=={'effort':'low'}
        assert payload['include']==['reasoning.encrypted_content']
        assert payload['parallel_tool_calls'] is False
        assert {t['name'] for t in payload['tools']}=={'list_tasks','add_tasks','complete_tasks','reopen_tasks'}
        assert all('function' not in t and t['strict'] is True for t in payload['tools'])
        if len(requests)==1:
            assert payload['tool_choice']=='auto'
            assert json.loads(payload['input'][-1]['output'])['tasks'][0]['title']=='Supplier spreadsheet'
            return httpx.Response(200,json=provider_response([reasoning,response_call()]))
        assert payload['tool_choice']=='auto'
        assert payload['input'][-3:-1]==[reasoning,response_call()]
        result=payload['input'][-1]
        assert result['type']=='function_call_output' and result['call_id']=='call_1'
        assert json.loads(result['output'])['tasks'][0]['title']=='Supplier spreadsheet'
        return httpx.Response(200,json=provider_response([response_text('Complete the supplier spreadsheet for Alex.')]))
    real_client=httpx.Client
    monkeypatch.setattr(bridge.httpx,'Client',lambda **kwargs:real_client(transport=httpx.MockTransport(transport),**kwargs))
    agent.handle(db,SETTINGS,message('What reminders have I got?'),api)
    respond=lambda messages:bridge.agent_step({'ai':{'api_key':'private','model':'school-model'}},messages)
    agent.tick(db,SETTINGS,api,100,respond);agent.tick(db,SETTINGS,api,100,respond)
    assert len(requests)==2
    assert api.call_args.args[2]['text']=='Complete the supplier spreadsheet for Alex.'
    assert len(tasks.checklist(db,'123'))==1


def test_legacy_tool_messages_can_resume_on_responses(monkeypatch):
    response=MagicMock();response.json.return_value=provider_response([response_text('There are no tasks.')])
    client=MagicMock();client.__enter__.return_value.post.return_value=response
    monkeypatch.setattr(bridge.httpx,'Client',MagicMock(return_value=client))
    messages=[{'role':'user','content':'My tasks?'},call('list_tasks',{'include_completed':False}),
              {'role':'tool','tool_call_id':'call1','content':'{"tasks":[]}'}]
    assert bridge.agent_step({'ai':{'api_key':'private'}},messages)['content']=='There are no tasks.'
    payload=client.__enter__.return_value.post.call_args.kwargs['json']
    assert payload['input'][-2]['type']=='function_call'
    assert payload['input'][-1]['call_id']=='call1'


@pytest.mark.parametrize('output',[
    [{'type':'function_call','id':'fc1','call_id':'c1','name':'reboot','arguments':'{}'}],
    [response_call(),response_call()],
    [{'type':'message','content':[{'type':'refusal','refusal':'No'}]}],
])
def test_invalid_responses_never_reach_tools(monkeypatch,output):
    response=MagicMock();response.json.return_value=provider_response(output)
    client=MagicMock();client.__enter__.return_value.post.return_value=response
    monkeypatch.setattr(bridge.httpx,'Client',MagicMock(return_value=client))
    with pytest.raises(ValueError):bridge.agent_step({'ai':{'api_key':'private'}},[{'role':'user','content':'Hi'}])


def test_bridge_diagnostics_are_allowlisted_and_never_echo_raw_stderr(monkeypatch):
    result=subprocess.CompletedProcess([],1,stdout='',stderr='private token and notes\nWORK_AI_ERROR:HTTP_400\n')
    monkeypatch.setattr(agent.subprocess,'run',lambda *args,**kwargs:result)
    with pytest.raises(agent.AgentError,match='^HTTP_400$'):agent.step([{'role':'user','content':'Hi'}])
    result.stderr='private token and notes'
    with pytest.raises(agent.AgentError,match='^BRIDGE_EXECUTION$'):agent.step([])


def test_safe_failure_code_in_status_and_log_without_raw_exception(state,capsys):
    db,api=state
    agent.handle(db,SETTINGS,message('My tasks?'),api)
    run(db,api,agent.AgentError('HTTP_401'))
    assert db.execute('SELECT error_code FROM work_agent_requests').fetchone()[0]=='HTTP_401'
    assert 'Work agent unavailable (HTTP_401).' in capsys.readouterr().out


def test_provider_http_error_classification_never_prints_body():
    request=httpx.Request('POST','https://api.openai.com/v1/responses')
    response=httpx.Response(400,request=request,text='private content')
    error=httpx.HTTPStatusError('private message',request=request,response=response)
    assert bridge.error_code(error)=='HTTP_400'
    assert bridge.error_code(httpx.ReadTimeout('private'))=='API_TIMEOUT'
    assert bridge.error_code(ValueError('private'))=='INVALID_RESPONSE'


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



def test_plain_list_question_finishes_in_one_model_call_with_fresh_owner_snapshot(state,monkeypatch):
    db,api=state
    agent.handle(db,SETTINGS,message('What reminders have I got?'),api)
    # A queued request sees changes made after receipt, not old conversation data.
    seed(db);seed(db,'999')
    requests=[]
    def transport(request):
        payload=json.loads(request.content);requests.append(payload)
        assert payload['tool_choice']=='auto'
        snapshot=json.loads(payload['input'][-1]['output'])
        assert len(snapshot['tasks'])==1 and snapshot['tasks'][0]['id']==1
        return httpx.Response(200,json=provider_response([response_text('Here is your current work.', 'active')]))
    real_client=httpx.Client
    monkeypatch.setattr(bridge.httpx,'Client',lambda **kwargs:real_client(transport=httpx.MockTransport(transport),**kwargs))
    monkeypatch.setattr(agent,'step',lambda messages:bridge.agent_step({'ai':{'api_key':'private'}},messages))
    agent.drain(db,SETTINGS,api)
    assert len(requests)==1
    assert db.execute('SELECT state FROM work_agent_requests').fetchone()[0]=='done'
    assert '1. ☐ Supplier spreadsheet' in api.call_args.args[2]['text']


def test_mutation_uses_prefetched_read_and_drains_without_idle_delays(state,monkeypatch):
    db,api=state;seed(db)
    agent.handle(db,SETTINGS,message('I finished the spreadsheet'),api)
    responses=MagicMock(side_effect=[
        call('complete_tasks',{'ids':[1],'source':'I finished the spreadsheet'}),
        {'role':'assistant','content':'Completed the spreadsheet.'}])
    monkeypatch.setattr(agent,'step',responses)
    agent.drain(db,SETTINGS,api)
    assert responses.call_count==2
    assert not tasks.checklist(db,'123')
    assert db.execute('SELECT state FROM work_agent_requests').fetchone()[0]=='done'


def test_prefetch_keeps_completed_separate_and_scoped_to_owner(state):
    db,api=state;seed(db);seed(db,'999')
    db.execute('UPDATE work_tasks SET completed=1 WHERE chat_id=?',('123',));db.commit()
    snapshot=json.loads(agent.prefetch(db,'123',1)[-1]['content'])
    assert snapshot['tasks']==[]
    assert [r['id'] for r in snapshot['recent_completed_tasks']]==[1]


def test_drain_stops_on_delivery_retry_without_repeating_model_or_mutation(state,monkeypatch):
    db,api=state;seed(db)
    agent.handle(db,SETTINGS,message('I finished the spreadsheet'),api)
    responses=MagicMock(side_effect=[call('complete_tasks',{'ids':[1],'source':'I finished the spreadsheet'}),
                                    {'role':'assistant','content':'Completed.'}])
    monkeypatch.setattr(agent,'step',responses)
    api.side_effect=TelegramError(429,retry_after=60)
    agent.drain(db,SETTINGS,api)
    assert responses.call_count==2 and not tasks.checklist(db,'123')
    assert db.execute('SELECT state FROM work_agent_requests').fetchone()[0]=='ready'
    agent.drain(db,SETTINGS,api)
    assert responses.call_count==2


def test_agent_list_uses_canonical_numbers_and_numeric_command_maps_delivered_reply(state):
    db,api=state
    for i in (3,6,7):
        db.execute('INSERT INTO work_tasks(id,chat_id,input_id,title,source,source_key) VALUES (?,\'123\',1,?,?,?)',
                   (i,'Action '+str(i),'Action '+str(i),'action '+str(i)))
    db.commit()
    agent.handle(db,SETTINGS,message('What is on my list?'),api)
    run(db,api,{'role':'assistant','content':'Your work is below.\n[3] WRONG OLD NUMBER', 'list_view':'active'})
    text=api.call_args.args[2]['text']
    assert '1. ☐ Action 3' in text and '2. ☐ Action 6' in text and '3. ☐ Action 7' in text
    assert 'WRONG OLD NUMBER' not in text
    tasks.handle(db,SETTINGS,message('done 2',2),api)
    assert [r['id'] for r in tasks.checklist(db,'123')]==[3,7]


def test_agent_snapshot_exposes_separate_number_and_internal_id_and_mutation_reshuffles(state):
    db,api=state
    db.execute("INSERT INTO work_tasks(id,chat_id,input_id,title,source,source_key) VALUES (6,'123',1,'Supplier spreadsheet','supplier spreadsheet','supplier spreadsheet')");db.commit()
    snapshot=json.loads(agent.prefetch(db,'123',1)[-1]['content'])
    assert snapshot['tasks'][0]['id']==6 and snapshot['tasks'][0]['number']==1
    agent.handle(db,SETTINGS,message('I finished number 1'),api)
    run(db,api,call('complete_tasks',{'ids':[6],'source':'I finished number 1'}),
        {'role':'assistant','content':'Completed the spreadsheet.','list_view':'none'})
    assert not tasks.checklist(db,'123')
    assert 'Nothing outstanding' in api.call_args.args[2]['text']


def test_completed_snapshot_number_matches_full_archive_not_recent_slice(state):
    db,api=state
    for i in range(1,26):
        db.execute("INSERT INTO work_tasks(id,chat_id,input_id,title,source,source_key,completed) VALUES (?,'123',1,?,?,?,1)",(i,str(i),str(i),str(i)))
    db.commit()
    rows=json.loads(agent.prefetch(db,'123',1)[-1]['content'])['recent_completed_tasks']
    assert len(rows)==20 and rows[0]['id']==6 and rows[0]['number']==6


def test_agent_structured_reply_schema_limits_model_to_summary_and_view():
    schema=bridge.AgentReply.model_json_schema()
    assert schema['additionalProperties'] is False
    assert set(schema['required'])=={'reply','list_view'}
    assert schema['properties']['list_view']['enum']==['active','completed','none']
