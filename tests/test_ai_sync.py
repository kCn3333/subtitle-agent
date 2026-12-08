from conftest import complete_ai
import asyncio
import json
import sqlite3

import httpx
import pytest

from app.services.ai_sync import (AiSyncError, ApiSettings, ApiSettingsStore, chat_request,
                                  read_cues, segments, validate_result)
from tests.helpers import cue_file, wait_status


def test_preserves_text_and_reorders_response_by_id(tmp_path):
    path=cue_file(tmp_path/'pl.srt')
    with path.open('a') as handle:
        handle.write('\n7\n00:00:03,000 --> 00:00:04,000\nDruga.\n')
    cues=read_cues(path,'pl')
    assert [cue.cue_id for cue in cues]==['pl:1','pl:2']
    result=validate_result({'segments':[{'id':'pl:2','start_ms':5000,'end_ms':6000},
                                     {'id':'pl:1','start_ms':2000,'end_ms':3000}]},cues,10000)
    assert [cue.raw_text for cue in result]==[cue.raw_text for cue in cues]
    assert result[0].raw_text=='  Zażółć <i>gęślą</i>\n- Druga kwestia.  '
    assert result[0].start_ms==2000
    assert segments(cues)[0]['text']==cues[0].raw_text


@pytest.mark.parametrize('rows',[
    [],[{'id':'pl:1','start_ms':1,'end_ms':2}]*2,
    [{'id':'en:1','start_ms':1,'end_ms':2}],
    [{'id':'pl:1','start_ms':True,'end_ms':2}],
    [{'id':'pl:1','start_ms':1.5,'end_ms':2}],
    [{'id':'pl:1','start_ms':-1,'end_ms':2}],
    [{'id':'pl:1','start_ms':2,'end_ms':2}],
    [{'id':'pl:1','start_ms':3,'end_ms':2}],
    [{'id':'pl:1','start_ms':1,'end_ms':10001}],
    [{'id':'pl:1','start_ms':1,'end_ms':2,'text':'Replacement'}],
])
def test_rejects_invalid_complete_contract(tmp_path,rows):
    with pytest.raises(AiSyncError):
        validate_result({'segments':rows},read_cues(cue_file(tmp_path/'pl.srt'),'pl'),10000)


@pytest.mark.parametrize('content',['broken', '1\n00:99:01,000 --> 00:00:02,000\nHi',
                                     '1\n00:00:02,000 --> 00:00:01,000\nHi'])
def test_never_silently_drops_bad_input(tmp_path,content):
    path=tmp_path/'bad.srt';path.write_text(content)
    with pytest.raises(AiSyncError):read_cues(path,'pl')


def test_settings_persist_mask_and_clear_key(tmp_path):
    store=ApiSettingsStore(tmp_path/'settings.db')
    first=store.save(ApiSettings(api_url='http://localhost:8000/v1/',model='local',api_key='test-secret'))
    assert 'test-secret' not in str(first) and 'api_key' not in first.public()
    assert ApiSettingsStore(store.db_path).get().api_key.get_secret_value()=='test-secret'
    store.save(ApiSettings(api_url='http://localhost/v1',model='other'))
    assert store.get().api_key.get_secret_value()=='test-secret'
    store.save(ApiSettings(api_key=''))
    assert not store.get().public()['api_key_set']


@pytest.mark.anyio
async def test_chat_completions_payload_no_auth_and_usage():
    def respond(request):
        assert request.url.path=='/v1/chat/completions'
        assert 'authorization' not in request.headers
        body=json.loads(request.content)
        assert set(body)=={'model','messages','stream'}
        assert json.loads(body['messages'][1]['content'])=={'data':'Żółć'}
        return httpx.Response(200,json={'choices':[{'message':{'content':'```json\n{"ok":true}\n```'},'finish_reason':'stop'}],
                                       'usage':{'prompt_tokens':2,'completion_tokens':3,'total_tokens':5}})
    result,elapsed,usage=await chat_request(ApiSettings(api_url='http://local/v1',model='test'),'Instruction',
                                          {'data':'Żółć'},httpx.MockTransport(respond))
    assert result=={'ok':True} and elapsed>=0 and usage['total_tokens']==5


@pytest.mark.anyio
@pytest.mark.parametrize('response',[
    httpx.Response(401,json={'error':'private API error with secret'}),
    httpx.Response(302,headers={'location':'http://elsewhere/v1/chat/completions'}),
    httpx.Response(200,json={'choices':[{'message':{'content':'{"ok":true}'},'finish_reason':'length'}]}),
    httpx.Response(200,json={'choices':[{'message':{'content':'not JSON'}}]}),
    httpx.Response(200,json={'choices':[]}),
    httpx.Response(200,json={'choices':[{'message':{'content':'[]'}}]}),
])
async def test_remote_errors_do_not_expose_secrets(response):
    def respond(request):
        assert request.headers['authorization']=='Bearer test-secret'
        return response
    with pytest.raises(AiSyncError) as failure:
        await chat_request(ApiSettings(api_url='http://local/v1/chat/completions',model='test',api_key='test-secret'),
                           'Instruction',{},httpx.MockTransport(respond))
    assert 'secret' not in str(failure.value)


@pytest.mark.anyio
async def test_total_timeout():
    async def respond(request):
        await asyncio.sleep(2)
        return httpx.Response(200,json={})
    with pytest.raises(AiSyncError,match='timeout'):
        await chat_request(ApiSettings(api_url='http://local/v1',model='test',timeout_seconds=1),
                           'Instruction',{},httpx.MockTransport(respond))


def test_settings_and_connection_api(client,monkeypatch):
    settings_page=client.get('/ai')
    assert settings_page.status_code==200
    assert ' Ustawienia AI</h2>' in settings_page.text
    assert client.put('/api/settings/ai',json={'api_url':'http://local/v1','model':'test','api_key':'test-secret'}).json()['api_key_set']
    assert 'test-secret' not in client.get('/api/settings/ai').text
    page=client.get('/').text
    assert '<span id="ai-panel-title">Synchronizacja przez AI</span></h2>' in page
    assert '<p class="ai-model">test</p>' in page
    assert 'test-secret' not in page
    async def fake(settings,instruction,data):return {'ok':True},.125,{'total_tokens':8}
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    assert complete_ai(client,'/api/settings/ai/test').json()['elapsed_seconds']==.125


def test_sync_uses_prepared_ocr_and_preserves_polish(client,prepared_job,monkeypatch):
    job_id,directory=prepared_job
    original=read_cues(directory/'polish'/'original.pl.srt','pl')[0].raw_text
    async def fake(settings,instruction,data):
        assert data['english'][0]['text']=='English reference.'
        assert data['polish'][0]['id']=='pl:1' and data['polish'][0]['text']==original
        return {'segments':[{'id':'pl:1','start_ms':5000,'end_ms':6500}]},1.25,None
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    response=complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'})
    assert response.status_code==200,response.text
    assert response.json()['elapsed_seconds']==1.25
    assert read_cues(directory/'ai-sync.pl.srt','pl')[0].raw_text==original
    assert client.get(f'/api/tasks/{job_id}/ai-sync/download').status_code==200
    assert client.get(f'/api/tasks/{job_id}/ai-sync').json()['result']['cue_count']==1
    # Rebuild/source mutation must invalidate a saved result.
    (directory/'manifest.json').write_text('{}')
    assert client.get(f'/api/tasks/{job_id}/ai-sync/download').status_code==404


def test_invalid_answer_produces_no_srt(client,prepared_job,monkeypatch):
    job_id,directory=prepared_job
    async def fake(*args):return {'segments':[]},.5,None
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    response=complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'})
    assert response.status_code==502 and 'Niepełna' in response.json()['detail']['message']
    assert not (directory/'ai-sync.pl.srt').exists()
    assert client.get(f'/api/tasks/{job_id}/ai-sync/download').status_code==404


def test_changed_reference_and_unsafe_polish_are_rejected(client,prepared_job):
    job_id,_=prepared_job
    for file,reference in [('polish/original.pl.srt','embedded:13'),('../private.srt','embedded:4')]:
        response=complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':file,'reference_source_id':reference})
        assert response.status_code==422


@pytest.mark.parametrize("mode",["PREPARE_SYNC","PREPARE_TRANSLATION"])
def test_pipeline_prepares_inputs_for_new_api(client,media_file,monkeypatch,mode):
    from app.services.subtitle_extraction import SubtitleExtractionResult
    async def probe(path,timeout):
        return {'path':str(path),'name':path.name,'sizeBytes':1,'durationSeconds':100,
                'embeddedSubtitles':[{'streamIndex':4,'subtitleOrder':0,'codec':'subrip','language':'eng',
                                     'title':'English','type':'text','default':True}], 'audioTracks':[]}
    async def extract(reference,media,target,timeout):
        prepared=cue_file(target/'selected.eng.srt','English reference.')
        original=target/'selected.original.srt';original.write_bytes(prepared.read_bytes())
        return SubtitleExtractionResult([original,prepared],[])
    async def fake(settings,instruction,data):
        if mode=='PREPARE_TRANSLATION':
            assert 'polish' not in data
            return {'segments':[{'id':cue['id'],'text':'Przetłumaczona kwestia.'} for cue in data['english']]},.2,None
        return {'segments':[{'id':cue['id'],'start_ms':3000,'end_ms':4500} for cue in data['polish']]},.2,None
    monkeypatch.setattr('app.services.job_manager.probe_media',probe)
    monkeypatch.setattr('app.services.job_manager.extract_embedded',extract)
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    cue_file(media_file.with_suffix('.pl.srt'))
    job_id=complete_ai(client,'/api/tasks',json={'mediaPath':str(media_file),'mode':mode}).json()['jobId']
    job = wait_status(client, f'/api/tasks/{job_id}', {'WORKPACK_READY', 'WORKPACK_INCOMPLETE', 'FAILED'})
    assert job['status']=='WORKPACK_READY',job
    payload={'reference_source_id':'embedded:4'}
    endpoint='ai-translate' if mode=='PREPARE_TRANSLATION' else 'ai-sync'
    if mode=='PREPARE_SYNC':payload['polish_file']=job['report']['polishCandidates'][0]['archiveName']
    response=complete_ai(client,f'/api/tasks/{job_id}/{endpoint}',json=payload)
    assert response.status_code==200,response.text
    assert client.get(f'/api/tasks/{job_id}/{endpoint}/download').status_code==200


# Pairwise coverage: each effort is tested with both providers and both values
# of each optional setting. Across efforts, all provider/format/limit pairs occur.
# Avoid the full 8 x 2 x 2 x 2 integration matrix and its repeated app startup.
@pytest.mark.parametrize('effort,response_format,api_url,output_limit', [
    pytest.param(
        effort,
        'json_object' if (index + provider) % 2 else None,
        'https://openrouter.ai/api/v1' if provider else 'http://local/v1',
        131072 if (index // 2 + provider) % 2 else None,
        id=f"{effort}-{'openrouter' if provider else 'generic'}",
    )
    for index, effort in enumerate([None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
    for provider in range(2)
])
def test_reasoning_effort_in_connection_test_and_sync(client,prepared_job,monkeypatch,effort,response_format,api_url,output_limit):
    job_id,_=prepared_job
    calls=[]
    def respond(request):
        body=json.loads(request.content)
        if effort is None:
            assert 'reasoning_effort' not in body and 'reasoning' not in body
        elif api_url.startswith('https://openrouter.ai/'):
            assert body['reasoning']=={'effort':effort}
            assert 'reasoning_effort' not in body
        else:
            assert body['reasoning_effort']==effort
            assert 'reasoning' not in body
        if output_limit is None:
            assert 'max_tokens' not in body
        else:
            assert body['max_tokens']==output_limit
        if response_format is None:
            assert 'response_format' not in body
        else:
            assert body['response_format']=={'type':'json_object'}
        calls.append(body)
        data=json.loads(body['messages'][1]['content'])
        content={'ok':True} if data.get('test') else {'segments':[{'id':'pl:1','start_ms':3000,'end_ms':4500}]}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(content)},'finish_reason':'stop'}]})
    async def request_with_transport(settings,instruction,data):
        return await chat_request(settings,instruction,data,httpx.MockTransport(respond))
    monkeypatch.setattr('app.api.ai_sync.chat_request',request_with_transport)
    settings={'api_url':api_url,'model':'test','reasoning_effort':effort,'response_format':response_format,'max_output_tokens':output_limit}
    assert client.put('/api/settings/ai',json=settings).json()['reasoning_effort']==effort
    assert client.get('/api/settings/ai').json()['reasoning_effort']==effort
    assert client.get('/api/settings/ai').json()['response_format']==response_format
    assert complete_ai(client,'/api/settings/ai/test').status_code==200
    response=complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'})
    assert response.status_code==200,response.text
    assert len(calls)==2
    # Switching back must stop sending the optional parameter.
    assert client.put('/api/settings/ai',json={**settings,'reasoning_effort':None,'max_output_tokens':None}).status_code==200
    assert client.get('/api/settings/ai').json()['reasoning_effort'] is None
    assert client.get('/api/settings/ai').json()['max_output_tokens'] is None


def test_legacy_settings_default_reasoning_effort(tmp_path):
    store=ApiSettingsStore(tmp_path/'settings.db')
    with sqlite3.connect(store.db_path) as db:
        db.execute('INSERT INTO ai_api_settings VALUES (1,?)',
                   (json.dumps({'api_url':'http://local/v1','model':'test','timeout_seconds':120}),))
    assert ApiSettingsStore(store.db_path).get().reasoning_effort is None
    assert ApiSettingsStore(store.db_path).get().response_format is None
    store.save(ApiSettings(reasoning_effort='none'))
    assert ApiSettingsStore(store.db_path).get().reasoning_effort=='none'


@pytest.mark.anyio
@pytest.mark.parametrize('envelope,expected',[
    ({'choices':[{'message':{'content':None,'reasoning_content':'private reasoning'},'finish_reason':'stop'}]},'pustą treść'),
    ({'choices':[{'message':{'content':'I need to analyze private dialogue.'},'finish_reason':'stop'}]},'tekst zamiast'),
    ({'choices':[{'message':{'content':'{"segments":['},'finish_reason':'stop'}]},'niepoprawny JSON'),
    ({'choices':[]},'choices[0]'),
    ({'choices':[{'message':{'content':[]}}]},'nie jest tekstem'),
])
async def test_format_errors_are_distinct_and_include_elapsed_without_content(envelope,expected):
    with pytest.raises(AiSyncError) as failure:
        await chat_request(ApiSettings(api_url='http://local/v1',model='test'),
                           'Instruction',{},httpx.MockTransport(lambda request:httpx.Response(200,json=envelope)))
    assert expected in str(failure.value)
    assert 'Czas żądania:' in str(failure.value)
    assert 'private' not in str(failure.value)


def test_ai_console_preserves_invalid_model_reply(client,prepared_job,monkeypatch):
    job_id,_=prepared_job
    reply='I cannot synchronize this film. <script>alert(1)</script>'
    envelope={'choices':[{'message':{'content':reply,'reasoning_content':'Model reasoning'},'finish_reason':'stop'}],
              'usage':{'total_tokens':123}}
    async def fake(settings,instruction,data):
        return await chat_request(settings,instruction,data,httpx.MockTransport(lambda request:httpx.Response(200,json=envelope)))
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    client.put('/api/settings/ai',json={'api_url':'http://local/v1','model':'test'})
    response=complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'})
    assert response.status_code==502
    entries=client.get('/api/settings/ai/console').json()['entries']
    assert [entry['level'] for entry in entries]==['INFO','INFO','RESPONSE','INFO','ERROR','SUMMARY']
    assert all(entry['job_id']==job_id and entry['operation']=='SYNC' for entry in entries)
    assert reply in entries[2]['message'] and 'Model reasoning' in entries[2]['message']
    assert 'finish_reason' in entries[2]['message'] and '123' in entries[2]['message']
    assert 'tekst zamiast' in entries[-2]['message']
    assert client.delete('/api/settings/ai/console').json()=={'ok':True}
    assert client.get('/api/settings/ai/console').json()['entries']==[]


def test_ai_console_records_test_and_redacts_api_key(client,monkeypatch):
    key='secret-console-token'
    client.put('/api/settings/ai',json={'api_url':'http://local/v1','model':'test','api_key':key})
    async def fake(settings,instruction,data):
        return await chat_request(settings,instruction,data,httpx.MockTransport(
            lambda request:httpx.Response(401,json={'error':f'Invalid bearer {key}'})))
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    assert complete_ai(client,'/api/settings/ai/test').status_code==502
    response=client.get('/api/settings/ai/console')
    assert key not in response.text and 'UKRYTY KLUCZ API' in response.text
    assert all(row['operation']=='TEST' and row['job_id'] is None for row in response.json()['entries'])
    assert 'HTTP 401' in response.text
    page=client.get('/ai').text
    assert 'Konsola AI' in page and 'id="ai-console"' in page


def test_ai_console_is_bounded_and_persistent(tmp_path):
    from app.services.ai_console import AiConsoleStore, MAX_CHARS, capture, emit
    path=tmp_path/'console.db';store=AiConsoleStore(path)
    key='secret"Ż\n'
    with capture(store,ApiSettings(api_key=key),'TEST'):
        emit('RESPONSE',json.dumps({'error':key},ensure_ascii=True))
        emit('RESPONSE','x'*(MAX_CHARS+500))
    entries=AiConsoleStore(path).read()
    assert 'UKRYTY KLUCZ API' in entries[1]['message']
    assert 'ODPOWIEDŹ SKRÓCONA' in entries[2]['message']
    for index in range(110):store.append('TEST',None,'INFO',str(index))
    entries=AiConsoleStore(path).read()
    assert len(entries)==100 and entries[0]['message']=='10' and entries[-1]['message']=='109'


@pytest.mark.parametrize('value',[0,-1,2000001,1.5,True,'100'])
def test_rejects_invalid_output_limit(client,value):
    assert client.put('/api/settings/ai',json={'max_output_tokens':value}).status_code==422

def test_rejects_unknown_reasoning_effort(client):
    assert client.put('/api/settings/ai',json={'reasoning_effort':'automatic'}).status_code==422


@pytest.mark.parametrize('reply,accepted', [
    ({'ok':True},True),
    ({'ok':True,'message':'Connection successful!','status':'🟢 Online'},True),
    ({'ok':False},False),
    ({'ok':1},False),
    ({'ok':'true'},False),
    ({'status':'Online'},False),
])
def test_connection_accepts_extra_fields_but_requires_boolean_true(client,monkeypatch,reply,accepted):
    async def fake(settings,instruction,data):
        return reply,2.752,{'total_tokens':81,'cost':0.00001876,'cost_currency':'USD'}
    monkeypatch.setattr('app.api.ai_sync.chat_request',fake)
    response=complete_ai(client,'/api/settings/ai/test')
    assert response.status_code==(200 if accepted else 502)
    body=response.json() if accepted else response.json()['detail']
    assert body['elapsed_seconds']==2.752
    assert body['usage']['cost']==0.00001876
    if accepted:
        assert body['ok'] is True

@pytest.mark.parametrize('reason', ['wrong_language', 'partial_candidate', 'alignment_uncertain'])
@pytest.mark.parametrize('reference_language', ['en', 'ref'])
def test_valid_review_is_distinct_from_invented_timings(tmp_path, reason, reference_language):
    from app.services.ai_sync import AiSyncNeedsReview, SYNC_INSTRUCTION
    polish = read_cues(cue_file(tmp_path/'pl.srt'), 'pl')
    reference = read_cues(cue_file(tmp_path/'ref.srt'), reference_language)
    review = {'status': 'needs_review', 'reason': reason, 'candidate_id': 'pl:1', 'reference_id': f'{reference_language}:1'}
    with pytest.raises(AiSyncNeedsReview) as failure:
        validate_result(review, polish, 10000, reference)
    assert failure.value.review == review
    assert 'pl:1' in str(failure.value) and f'{reference_language}:1' in str(failure.value)
    assert 'Unchanged timings are valid' in SYNC_INSTRUCTION
    assert 'In the segments response, return every Polish ID' in SYNC_INSTRUCTION
    original = segments(polish)[0]
    unchanged = validate_result({'segments': [{key: original[key] for key in ('id','start_ms','end_ms')}]}, polish, 10000, reference)
    assert unchanged == polish


@pytest.mark.parametrize('change', [
    {'reason':'unknown'}, {'reason':[]}, {'candidate_id':'pl:999'}, {'reference_id':'ref:999'},
    {'candidate_id':True}, {'reference_id':12}, {'candidate_id':''}, {'segments':[]},
])
def test_review_rejects_invalid_codes_ids_and_mixed_contract(tmp_path, change):
    from app.services.ai_sync import AiSyncNeedsReview
    polish = read_cues(cue_file(tmp_path/'pl.srt'), 'pl')
    reference = read_cues(cue_file(tmp_path/'en.srt'), 'en')
    review = {'status':'needs_review','reason':'alignment_uncertain','candidate_id':'pl:1','reference_id':'en:1',**change}
    with pytest.raises(AiSyncError) as failure:
        validate_result(review, polish, 10000, reference)
    assert not isinstance(failure.value, AiSyncNeedsReview)


def test_review_allows_explicitly_unavailable_ids(tmp_path):
    from app.services.ai_sync import AiSyncNeedsReview
    with pytest.raises(AiSyncNeedsReview):
        validate_result({'status':'needs_review','reason':'alignment_uncertain','candidate_id':None,'reference_id':None},
                        read_cues(cue_file(tmp_path/'pl.srt'),'pl'),10000,[])


@pytest.mark.parametrize('reason', ['wrong_language','partial_candidate','alignment_uncertain'])
def test_review_is_durable_and_does_not_produce_srt(client, prepared_job, monkeypatch, reason):
    job_id, directory = prepared_job
    review = {'status':'needs_review','reason':reason,'candidate_id':'pl:1','reference_id':'en:1'}
    async def refuse(*args):return review,.75,{'total_tokens':13}
    monkeypatch.setattr('app.api.ai_sync.chat_request',refuse)
    response = complete_ai(client,f'/api/tasks/{job_id}/ai-sync',json={'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'})
    assert response.status_code == 422
    assert response.json()['detail'].items() >= review.items()
    assert response.json()['detail']['usage'] == {'total_tokens':13}
    state = client.get(f'/api/tasks/{job_id}/ai-status').json()
    assert state['status'] == 'needs_review'
    with sqlite3.connect(client.app.state.settings.data_root/'subtitle-agent.db') as db:
        stored = json.loads(db.execute('SELECT data FROM ai_operations WHERE id=?',(state['operation_id'],)).fetchone()[0])
    assert stored['status'] == 'needs_review' and stored['error']['reason'] == reason
    assert not (directory/'ai-sync.pl.srt').exists()
    assert not (directory/'ai-sync.json').exists()
    assert client.get(f'/api/tasks/{job_id}/ai-sync/download').status_code == 404


@pytest.mark.parametrize('failure', ['review','invalid','transport','cancel','write','archive','capture','publish'])
def test_failed_retry_preserves_last_successful_srt_and_metadata(client, prepared_job, monkeypatch, failure):
    from pathlib import Path
    job_id, directory = prepared_job
    endpoint = f'/api/tasks/{job_id}/ai-sync'
    payload = {'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'}
    async def success(*args):return {'segments':[{'id':'pl:1','start_ms':5000,'end_ms':6500}]},.5,None
    monkeypatch.setattr('app.api.ai_sync.chat_request',success)
    assert complete_ai(client,endpoint,json=payload).status_code == 200
    original = {name:(directory/name).read_bytes() for name in ('ai-sync.pl.srt','ai-sync.json')}
    async def retry(*args):
        if failure == 'review':return {'status':'needs_review','reason':'alignment_uncertain','candidate_id':'pl:1','reference_id':'en:1'},.2,None
        if failure == 'invalid':return {'segments':[]},.2,None
        if failure == 'transport':raise AiSyncError('Przerwane połączenie')
        if failure == 'cancel':raise asyncio.CancelledError()
        return {'segments':[{'id':'pl:1','start_ms':7000,'end_ms':7500}]},.2,None
    monkeypatch.setattr('app.api.ai_sync.chat_request',retry)
    if failure == 'write':
        def broken_write(cues,target):
            target.write_text('partial output');raise OSError('write failure')
        monkeypatch.setattr('app.api.ai_sync.write_preview',broken_write)
    if failure == 'archive':monkeypatch.setattr(client.app.state.jobs.archive,'record',lambda *args:None)
    if failure == 'capture':
        def broken_capture(*args):raise OSError('archive capture failure')
        monkeypatch.setattr(client.app.state.jobs.archive,'capture',broken_capture)
    if failure == 'publish':
        replace = Path.replace
        def broken_publish(source,target):
            if source.name == 'ai-sync.json':raise OSError('metadata publication failure')
            return replace(source,target)
        monkeypatch.setattr(Path,'replace',broken_publish)
    response = complete_ai(client,endpoint,json=payload)
    assert response.status_code in (422,500,502,503)
    assert {name:(directory/name).read_bytes() for name in original} == original
    assert not list(directory.glob('.ai-sync-*'))
    download = client.get(endpoint+'/download')
    assert download.status_code == 200 and download.content == original['ai-sync.pl.srt']
    assert client.get(endpoint).json()['result'] == json.loads(original['ai-sync.json'])


def test_unparseable_input_retry_keeps_previous_working_files(client, prepared_job, monkeypatch):
    from app.services.alignment import sha256
    job_id, directory = prepared_job
    endpoint = f'/api/tasks/{job_id}/ai-sync'
    payload = {'polish_file':'polish/original.pl.srt','reference_source_id':'embedded:4'}
    async def success(*args):return {'segments':[{'id':'pl:1','start_ms':5000,'end_ms':6500}]},.5,None
    monkeypatch.setattr('app.api.ai_sync.chat_request',success)
    assert complete_ai(client,endpoint,json=payload).status_code == 200
    original = {name:(directory/name).read_bytes() for name in ('ai-sync.pl.srt','ai-sync.json')}
    manifest = (directory/'manifest.json').read_bytes()
    source = directory/'polish/original.pl.srt'
    text = source.read_bytes()
    source.write_text('not a subtitle')
    changed = json.loads(manifest)
    changed['polish_candidates'][0]['sha256'] = sha256(source)
    (directory/'manifest.json').write_text(json.dumps(changed))
    async def never(*args):raise AssertionError('Malformed input must not reach AI')
    monkeypatch.setattr('app.api.ai_sync.chat_request',never)
    failure = complete_ai(client,endpoint,json=payload)
    assert failure.status_code == 422 and 'Nie wysłano — błąd napisów' in failure.text
    assert {name:(directory/name).read_bytes() for name in original} == original
    source.write_bytes(text);(directory/'manifest.json').write_bytes(manifest)
    download = client.get(endpoint+'/download')
    assert download.status_code == 200 and download.content == original['ai-sync.pl.srt']


def test_metadata_publication_failure_without_previous_result_leaves_no_partial_pair(tmp_path, monkeypatch):
    from pathlib import Path
    from app.api.ai_sync import publish_result
    staging = tmp_path/'stage';staging.mkdir()
    (staging/'ai-sync.pl.srt').write_text('validated SRT')
    (staging/'ai-sync.json').write_text('{}')
    replace = Path.replace
    def fail(source,target):
        if source.name == 'ai-sync.json':raise OSError('metadata write failure')
        return replace(source,target)
    monkeypatch.setattr(Path,'replace',fail)
    with pytest.raises(OSError):publish_result(tmp_path,staging,'ai-sync')
    assert not (tmp_path/'ai-sync.pl.srt').exists()
    assert not (tmp_path/'ai-sync.json').exists()


def test_ass_auto_fallback_and_explicit_choice(tmp_path):
    from app.api.ai_sync import choose_polish
    from app.services.alignment import sha256
    from app.services.ai_sync import SubtitleInputError
    srt = tmp_path / 'candidate-001.pl.srt'
    srt.write_text('5\n00:02:10,880 --> 00:02:10,880\nPolski tekst.')
    ass = tmp_path / 'candidate-002.pl.ass'
    ass.write_text(r"""[Events]
Format: End, Start, Style, Text
Comment: 0:00:01.00,0:00:00.00,Default,komentarz
Dialogue: 0:00:02.00,0:00:01.00,Song,{\i1}Żółć, gęślą\Ndrugi wiersz
Dialogue: 0:00:02.00,0:00:01.00,Song,{\p1}m 2 4 l 6 8
Dialogue: 0:00:02.00,0:00:01.00,Song,{\move(1,2,3,4)}A
""")
    entries = [{'archiveName': path.name, 'sha256': sha256(path)} for path in (ass, srt)]
    picked, cues, reason = choose_polish(tmp_path, entries, None)
    assert picked == entries[0] and [cue.raw_text for cue in cues] == ['Żółć, gęślą\ndrugi wiersz']
    assert '00:02:10,880 → 00:02:10,880 · zerowy czas trwania' in reason
    with pytest.raises(SubtitleInputError, match='dostępna alternatywa: candidate-002.pl.ass'):
        choose_polish(tmp_path, entries, srt.name)


def test_response_budget_metadata_and_retry_header():
    from app.services.ai_health import model_output_limit
    from tests.test_directory_ai import provider_denial
    info = {'id': 'example', 'context_length': 1310720}
    assert model_output_limit(json.dumps({'data': [info]}), 'example') is None
    info['top_provider'] = {'max_completion_tokens': 32768}
    assert model_output_limit(json.dumps({'data': [info]}), 'example') == 32768
    refusal = provider_denial(headers={'Retry-After': '60'})
    assert (refusal.status, refusal.reason, refusal.retry_after, refusal.elapsed_seconds) == (402, 'in_flight_budget_exhausted', 60, .239)


def test_output_limit_is_checked_before_paid_request(client, prepared_job, monkeypatch):
    job_id, _ = prepared_job
    assert client.get('/api/settings/ai').json()['max_output_tokens'] == 16384
    calls = []
    async def health(settings):
        return {'max_output_tokens': 32768}
    async def never(*args):
        calls.append(args)
    monkeypatch.setattr(client.app.state.ai_health, 'check', health)
    monkeypatch.setattr('app.api.ai_sync.chat_request', never)
    client.put('/api/settings/ai', json={'max_output_tokens': 1310720})
    result = complete_ai(client, f'/api/tasks/{job_id}/ai-sync', json={'reference_source_id': 'embedded:4'})
    assert result.status_code == 422 and '32768' in result.text
    assert client.get('/api/settings/ai').json()['max_output_tokens'] == 1310720 and not calls


def test_single_file_manual_error_then_automatic_ass_result(client, prepared_job, monkeypatch):
    from app.services.alignment import sha256
    job, directory = prepared_job
    data = json.loads((directory / 'manifest.json').read_text())
    original = data['polish_candidates'][0]
    srt = directory / original['archiveName']
    srt.write_text('1\n00:00:02,000 --> 00:00:02,000\nTekst.')
    original['sha256'] = sha256(srt)
    ass = srt.with_suffix('.ass')
    ass.write_text('[Events]\nFormat: Start, End, Text\nDialogue: 0:00:01.00,0:00:02.00,Żółć, śnieg.\n')
    data['polish_candidates'].append({'archiveName': 'polish/original.pl.ass', 'sha256': sha256(ass)})
    (directory / 'manifest.json').write_text(json.dumps(data))
    calls = []
    async def reply(settings, prompt, data):
        calls.append(data['polish'][0]['text'])
        return {'segments': [{'id': 'pl:1', 'start_ms': 1000, 'end_ms': 2000}]}, .1, None
    monkeypatch.setattr('app.api.ai_sync.chat_request', reply)
    url = f'/api/tasks/{job}/ai-sync'
    selection = {'reference_source_id': 'embedded:4'}
    failed = complete_ai(client, url, json={**selection, 'polish_file': original['archiveName']})
    assert failed.status_code == 422 and 'dostępna alternatywa: original.pl.ass' in failed.text and not calls
    done = complete_ai(client, url, json=selection).json()
    assert done['inputs'][1]['name'] == 'polish/original.pl.ass'
    assert 'zerowy czas trwania' in done['selection_reason'] and calls == ['Żółć, śnieg.']
    assert 'Żółć, śnieg.' in client.get(url+'/download').text


def test_length_keeps_previous_single_srt_until_manual_retry(client, prepared_job, monkeypatch):
    from app.services.ai_sync import OutputLimitReached
    from tests.helpers import wait_operation
    job, directory = prepared_job
    calls = []
    async def health(settings):
        return {}
    async def reply(settings, prompt, data):
        calls.append(settings.max_output_tokens)
        if len(calls) == 2:
            raise OutputLimitReached('Odpowiedź osiągnęła limit tokenów', .2, {'total_tokens': 111})
        return {'segments': [{'id': 'pl:1', 'start_ms': 1000, 'end_ms': 2000}]}, .1, None
    monkeypatch.setattr(client.app.state.ai_health, 'check', health)
    monkeypatch.setattr('app.api.ai_sync.chat_request', reply)
    url = f'/api/tasks/{job}/ai-sync'
    payload = {'reference_source_id': 'embedded:4'}
    assert complete_ai(client, url, json=payload).is_success
    saved = [(directory / name).read_bytes() for name in ('ai-sync.pl.srt', 'ai-sync.json')]
    failed = wait_operation(client, client.post(url, json=payload).json()['operation_id'])
    assert failed['error']['message'] == 'Odpowiedź osiągnęła limit tokenów'
    assert saved == [(directory / name).read_bytes() for name in ('ai-sync.pl.srt', 'ai-sync.json')]
    assert calls == [16384, 16384]
    retried = client.post(f'/api/tasks/{job}/retry-film', json={
        'film_id': job, 'operation_id': failed['operation_id'], 'max_output_tokens': 32768})
    assert wait_operation(client, retried.json()['operation_id'])['status'] == 'completed'
    assert calls == [16384, 16384, 32768]
