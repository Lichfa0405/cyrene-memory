"""Independent actual host/runner/queue routes with synthetic SQLite and model substitutes."""
import asyncio
import json
import sqlite3
import sys
import time
import types
from pathlib import Path
import pytest
from storage import CyreneStorage
from reflection_authority import ReflectionAuthority, ReflectionAuthorityError
from thinker import build, reflection
from test_r2101_execution import Stub, OWNER, settings
from test_reflection_flow import Model

def make_records(path,linked=True):
    s=CyreneStorage(str(path))
    # Deliberate collision: raw 1 is unrelated, event 1 is unrelated.
    s.append_raw_log(OWNER,'user','unrelated raw')
    s.append_event('user','unrelated event',user_id=OWNER)
    s.append_event('user','extra event only',user_id=OWNER)
    if linked:
        event,_=s.append_chat_turn(OWNER,'synthetic-session','choose blue')
    else:
        s.append_raw_log(OWNER,'user','choose blue')
        # same author/text and close time, but distinct append calls not trusted.
        event=s.append_event('user','choose blue',user_id=OWNER,session='synthetic-session')
    return s,event

def cfg(event):
    c=settings()
    c['scopes']['selected'].update(since=1,until=10**10,projects={'x':[f'event:{event}']})
    c['reflection']={'enabled':True,'batches':{'sample':{'project':'x','scope_id':'selected','refs':[f'event:{event}']}}}
    return c

def business(path):
    with sqlite3.connect(path) as db:
        return {t:db.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in ('raw_logs','l0_profile','l1_working','l2_events','tasks')}

def test_Q02_trusted_mapping_distinct_ids_roundtrip(tmp_path):
    path=tmp_path/'cyrene_memory.db'; s,event=make_records(path)
    auth=ReflectionAuthority(path)
    assert event==3
    observed=auth.resolve_events(OWNER,[event])
    assert observed['raw_ids']==[2]
    assert observed['materials'][0]['content']=='choose blue'
    assert ReflectionAuthority(path).resolve_events(OWNER,[event])['raw_ids']==[2]
    # owner mismatch and unrelated numerically valid event ID rejected.
    for who,refs in [(OWNER,[1]),('wrong-owner',[event]),(OWNER,[2,event])]:
        with pytest.raises(ReflectionAuthorityError):auth.resolve_events(who,refs)

def test_Q02b_atomic_mapping_on_event_failure(tmp_path):
    path=tmp_path/'cyrene_memory.db';s=CyreneStorage(str(path))
    s.append_chat_turn(OWNER,'synthetic-session','valid')
    with sqlite3.connect(path) as db:
        before=tuple(db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in ('raw_logs','event_stream','reflection_raw_event_links'))
        db.execute("CREATE TRIGGER inject_failure BEFORE INSERT ON event_stream WHEN NEW.role='assistant' BEGIN SELECT RAISE(ABORT,'synthetic fault'); END")
    with pytest.raises(Exception):s.append_chat_turn(OWNER,'synthetic-session','another user','assistant fail')
    with sqlite3.connect(path) as db:
        after=tuple(db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in ('raw_logs','event_stream','reflection_raw_event_links'))
    assert before==after

def test_Q03_separate_identical_material_never_inferred(tmp_path):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path,False)
    auth=ReflectionAuthority(path)
    auth.initialize_mode(OWNER,'thinker_review')
    with pytest.raises(ReflectionAuthorityError):auth.resolve_events(OWNER,[event])
    async def run():
        model=Model([])
        app=build(tmp_path,OWNER,cfg(event),{'stub':model},reflection_authority=auth)
        try:
            before=business(path)
            with pytest.raises(ValueError):reflection.prepare(app,'sample')
            assert model.events==[] and business(path)==before
        finally:await app.close()
    asyncio.run(run())

@pytest.mark.parametrize('outcome,status',[('proposed','completed'),('no_change','completed'),('unknown','insufficient'),('invalid','failed')])
def test_Q13_thinker_actual_queue_readonly(tmp_path,outcome,status):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    auth=ReflectionAuthority(path);auth.initialize_mode(OWNER,'thinker_review')
    # Stub only model transport. Its actual output points at the trusted event.
    class StubModel(Stub):
        async def complete(self,messages,tools=None,**kwargs):
            assert tools is None
            self.events.append(messages)
            if outcome=='invalid':return {'content':'not JSON'}
            claim={'kind':'decision','statement':'choose blue','counter':[],
                   'support':[{'ref':f'event:{event}','quote':'blue'}]}
            return {'content':json.dumps({'outcome':outcome,'reason':'synthetic','claims':[claim] if outcome=='proposed' else []})}
    async def run():
        model=StubModel([])
        app=build(tmp_path,OWNER,cfg(event),{'stub':model},reflection_authority=auth)
        try:
            before=business(path)
            store=app.scheduler.store
            store.submit_reflection(reflection.prepare(app,'sample')[0])
            task=store.claim('qa-worker')
            assert task
            await app.execute_job(task,store,asyncio.Event())
            record=app.archive.read(task['run_id'])
            assert record['status']==status,record
            assert len(model.events)==1
            assert business(path)==before
            # Legacy cannot later consume this occupied source simply by switching mode.
            mode,epoch=auth.get_mode(OWNER);assert mode=='thinker_review'
            auth.switch_mode(OWNER,'legacy',epoch)
            raw=auth.observe_raw(OWNER,[2])
            mode,epoch=auth.get_mode(OWNER)
            with pytest.raises(ReflectionAuthorityError):auth.claim(OWNER,mode,epoch,'reconsume',[2],expected_manifest=raw['manifest'])
        finally:await app.close()
    asyncio.run(run())

def test_Q14_thinker_mode_change_after_transport(tmp_path):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    auth=ReflectionAuthority(path);auth.initialize_mode(OWNER,'thinker_review')
    class Switch(Stub):
        async def complete(self,messages,tools=None,**kwargs):
            self.events.append(messages)
            mode,epoch=ReflectionAuthority(path).get_mode(OWNER)
            ReflectionAuthority(path).switch_mode(OWNER,'legacy',epoch)
            return {'content':json.dumps({'outcome':'no_change','reason':'synthetic','claims':[]})}
    async def run():
        model=Switch([])
        app=build(tmp_path,OWNER,cfg(event),{'stub':model},reflection_authority=auth)
        try:
            before=business(path);store=app.scheduler.store
            store.submit_reflection(reflection.prepare(app,'sample')[0])
            job=store.claim('qa-worker');await app.execute_job(job,store,asyncio.Event())
            record=app.archive.read(job['run_id'])
            assert record['status'] not in ('completed','insufficient'),record
            assert len(model.events)==1 and business(path)==before
        finally: await app.close()
    asyncio.run(run())

def legacy_mod():
    sys.path.insert(0, str(Path(__file__).resolve().parent / "acceptance"))
    import stage3_acceptance as helpers
    helpers.install_astrbot_stubs()
    return helpers.load_plugin_module()

@pytest.mark.parametrize('response,consumed',[
    ('not JSON',False),('{"unrelated":[]}',False),('{"l0":[],"l2":[]}',True),
    ('{"l0":[{"category":"preference","key":"color","value":"blue"}],"l2":[]}',True)])
def test_Q10_actual_legacy_runner_schema(tmp_path,response,consumed):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    mod=legacy_mod();s=mod.CyreneStorage(str(path));auth=mod.ReflectionAuthority(str(path))
    mode,epoch=auth.initialize_mode(OWNER,'legacy')
    raw=auth.observe_raw(OWNER,[2])
    c=auth.claim(OWNER,mode,epoch,'legacy-run',[2],expected_manifest=raw['manifest'])
    calls=[]
    async def llm(prompt,primary,fallback,max_retries,fence=None):
        assert 'choose blue' in prompt
        calls.append(prompt);return response
    runner=types.SimpleNamespace(storage=s,reflection_authority=auth,_call_llm_with_retry=llm,
                                 _spawn_l2_embed=lambda *a:None,_spawn_l1_embed=lambda *a:None)
    asyncio.run(mod.CyreneMemoryPlugin._run_reflection(runner,OWNER,[],{},claim=c))
    with sqlite3.connect(path) as db:
        actual=db.execute('SELECT id,is_reflected FROM raw_logs ORDER BY id').fetchall()
        facts=db.execute('SELECT value FROM l0_profile').fetchall()
    assert calls and actual==[(1,0),(2,int(consumed))]
    if not consumed:assert facts==[]
    elif 'color' in response:assert facts==[('blue',)]

def test_Q08b_corrupted_caller_claim_material_cannot_reach_actual_legacy_prompt(tmp_path):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    mod=legacy_mod();s=mod.CyreneStorage(str(path));auth=mod.ReflectionAuthority(str(path))
    mode,epoch=auth.initialize_mode(OWNER,'legacy')
    raw=auth.observe_raw(OWNER,[2])
    c=auth.claim(OWNER,mode,epoch,'legacy-forged-material',[2],expected_manifest=raw['manifest'])
    c['materials'][0]['content']='FORGED-CALLER-MATERIAL'
    calls=[]
    async def llm(prompt,primary,fallback,max_retries,fence=None):
        calls.append(prompt);return '{"l0":[],"l2":[]}'
    runner=types.SimpleNamespace(storage=s,reflection_authority=auth,_call_llm_with_retry=llm,
                                 _spawn_l2_embed=lambda *a:None,_spawn_l1_embed=lambda *a:None)
    asyncio.run(mod.CyreneMemoryPlugin._run_reflection(runner,OWNER,[],{},claim=c))
    assert all('FORGED-CALLER-MATERIAL' not in prompt for prompt in calls)
    if calls:assert 'choose blue' in calls[0]

@pytest.mark.parametrize('reverse',[False,True])
def test_Q13b_matched_no_change_never_consumes_reverse_or_repeat(tmp_path,reverse):
    path=tmp_path/'cyrene_memory.db';s=CyreneStorage(str(path))
    first,_=s.append_chat_turn(OWNER,'synthetic-session','Choose blue')
    second,_=s.append_chat_turn(OWNER,'synthetic-session',
                               'Revoke previous blue choice, choose green instead' if reverse else 'Blue choice remains unchanged')
    events=[first,second]
    auth=ReflectionAuthority(path);auth.initialize_mode(OWNER,'thinker_review')
    c=cfg(first);c['scopes']['selected']['projects']['x']=[f'event:{i}' for i in events]
    c['reflection']['batches']['sample']['refs']=[f'event:{i}' for i in events]
    class SameResponse(Stub):
        async def complete(self,messages,tools=None,**kwargs):
            self.events.append(messages)
            return {'content':json.dumps({'outcome':'no_change','reason':'unchanged','claims':[]})}
    async def run():
        model=SameResponse([])
        app=build(tmp_path,OWNER,c,{'stub':model},reflection_authority=auth)
        try:
            before=business(path);store=app.scheduler.store
            store.submit_reflection(reflection.prepare(app,'sample')[0])
            job=store.claim('qa-worker');await app.execute_job(job,store,asyncio.Event())
            rec=app.archive.read(job['run_id'])
            assert rec['status']=='completed' and rec['reflection']['outcome']=='no_change'
            assert len(model.events)==1 and business(path)==before
            # Both cases stay unconsumed; metadata completed is not semantic approval.
            with sqlite3.connect(path) as db:
                states=db.execute('SELECT state FROM reflection_source_items ORDER BY raw_id').fetchall()
            assert len(states)==2 and all(s[0]!='consumed' for s in states)
            if reverse:assert 'green' in str(model.events[0])
        finally:await app.close()
    asyncio.run(run())

def test_Q01_Q05_actual_host_off_then_mismatched_legacy_and_bypass(tmp_path):
    from standalone import LocalChat
    owner='synthetic-QA-owner'
    settings={'owner_user_id':owner,'subject_id':owner,
              'memory':{'embedding':{'enabled':False},'memory_injection':{'enabled':False}}}
    first=LocalChat(tmp_path,settings)
    try:
        a=first.plugin.reflection_authority
        assert first.reflection_mode=='off'
        assert a.get_mode(first.actor)==('off',0)
        first.plugin.storage.append_chat_turn(first.actor,'qa-session','synthetic raw')
        before=business(tmp_path/'cyrene_memory.db')
    finally:asyncio.run(first.close())
    other=LocalChat(tmp_path,{**settings,'memory':{**settings['memory'],'reflection':{'enabled':True,'mode':'legacy'}}})
    try:
        assert other.reflection_mode=='off'
        assert other.plugin.reflection_authority.get_mode(other.actor)==('off',0)
        storage=other.plugin.storage
        rows=storage.get_unreflected_l1(other.actor)
        assert len(rows)==1
        for operation in (lambda:storage.claim_reflection(other.actor,rows),
                          lambda:storage.commit_reflection('nonexistent',[rows[0]['id']],other.actor),
                          lambda:storage.mark_l1_reflected([rows[0]['id']])):
            with pytest.raises(RuntimeError):operation()
        assert business(tmp_path/'cyrene_memory.db')==before
    finally:asyncio.run(other.close())

def test_Q07b_actual_legacy_late_return_fenced_after_mode_switch(tmp_path):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    mod=legacy_mod();s=mod.CyreneStorage(str(path));auth=mod.ReflectionAuthority(str(path))
    mode,epoch=auth.initialize_mode(OWNER,'legacy')
    raw=auth.observe_raw(OWNER,[2])
    c=auth.claim(OWNER,mode,epoch,'legacy-late',[2],expected_manifest=raw['manifest'])
    calls=[]
    async def llm(prompt,primary,fallback,max_retries,fence=None):
        calls.append(prompt)
        mod.ReflectionAuthority(str(path)).switch_mode(OWNER,'thinker_review',epoch)
        return '{"l0":[{"category":"preference","key":"color","value":"blue"}],"l2":[]}'
    runner=types.SimpleNamespace(storage=s,reflection_authority=auth,_call_llm_with_retry=llm,
                                 _spawn_l2_embed=lambda *a:None,_spawn_l1_embed=lambda *a:None)
    before=business(path)
    asyncio.run(mod.CyreneMemoryPlugin._run_reflection(runner,OWNER,[],{},claim=c))
    assert len(calls)==1 and business(path)==before
    assert auth.get_mode(OWNER)==('thinker_review',epoch+1)
    assert auth.lookup_receipt(OWNER,'legacy-late') is None

def test_Q14b_running_thinker_cancel_from_peer_then_late_return(tmp_path):
    path=tmp_path/'cyrene_memory.db';_,event=make_records(path)
    auth=ReflectionAuthority(path);auth.initialize_mode(OWNER,'thinker_review')
    run_id={}
    class CancelPeer(Stub):
        async def complete(self,messages,tools=None,**kwargs):
            self.events.append(messages)
            # Separate app/store connection; no scheduler start required.
            peer=build(tmp_path,OWNER,cfg(event),{'stub':Stub([])},reflection_authority=ReflectionAuthority(path))
            try:peer.scheduler.store.cancel(run_id['job'])
            finally:await peer.close()
            return {'content':json.dumps({'outcome':'no_change','reason':'late','claims':[]})}
    async def run():
        model=CancelPeer([])
        app=build(tmp_path,OWNER,cfg(event),{'stub':model},reflection_authority=auth)
        try:
            before=business(path);store=app.scheduler.store
            job=store.submit_reflection(reflection.prepare(app,'sample')[0])
            run_id['job']=job['job_id']
            claim_=store.claim('qa-worker')
            await app.execute_job(claim_,store,asyncio.Event())
            rec=app.archive.read(claim_['run_id'])
            assert rec['status'] not in ('completed','insufficient'),rec
            assert 'reflection' not in rec and business(path)==before
            assert len(model.events)==1
            with sqlite3.connect(path) as db:
                assert db.execute('SELECT state FROM reflection_source_items').fetchone()[0]=='hold'
        finally:await app.close()
    asyncio.run(run())
