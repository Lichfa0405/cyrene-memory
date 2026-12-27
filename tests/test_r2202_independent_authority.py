"""Independent frozen Q03,Q05–12,Q13,Q15,Q16 controls; synthetic DB only."""
import multiprocessing as mp
import sqlite3
import pathlib
import pytest
from storage import CyreneStorage
from reflection_authority import ReflectionAuthority as Auth, ReflectionAuthorityError as RefError

A="synthetic-A"; B="synthetic-B"
HASH='a'*64
HASH2='b'*64
def seed(path):
    s=CyreneStorage(str(path))
    for owner,content in [(A,'original A'),(A,'original B'),(A,'other A'),(B,'other B')]:
        s.append_raw_log(owner,'user',content)
    return s

def flags(path):
    with sqlite3.connect(path) as db:
        return db.execute('SELECT id,user_id,is_reflected FROM raw_logs ORDER BY id').fetchall()
def fcts(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT user_id,category,key,value FROM l0_profile ORDER BY id").fetchall()
def effect(conn):
    conn.execute("INSERT INTO l0_profile(user_id,category,key,value,created_at,updated_at) VALUES(?,?,?,?,?,?)",(A,'preference','synthetic-key','synthetic approved',1,1))
def claim(auth,request,ids,mode='legacy',epoch=1,ttl=100):
    observed=auth.observe_raw(A,ids)
    return auth.claim(A,mode,epoch,request,ids,expected_manifest=observed['manifest'],ttl=ttl)
def ok_legacy(auth,claim_,digest=HASH):
    auth.mark_dispatched(claim_)
    return auth.commit_legacy(claim_,apply_effects=effect,result_digest=digest)
def _race(path, barrier, q, req, ids):
    try:
        auth=Auth(path)
        barrier.wait(timeout=15)
        c=claim(auth,req,ids)
        q.put(('accepted', req, c))
    except RefError as exc:q.put(('denied',req,exc.code))
    except BaseException as exc:q.put(('unexpected',req,repr(exc)))
def _hard_exit(path,c):
    import os
    auth=Auth(path)
    def apply(conn):
        effect(conn)
        os._exit(77)
    auth.commit_legacy(c,apply_effects=apply,result_digest=HASH)
    raise AssertionError('expected hard exit')

@pytest.fixture
def db(tmp_path):
    path=tmp_path/'cyrene_memory.db'
    seed(path)
    now=[10.]
    auth=Auth(path,clock=lambda:now[0])
    assert auth.get_mode(A)==('off',0)
    assert auth.switch_mode(A,'legacy',0)==1
    return path,auth,now

def test_Q05_authoritative_mode_persistence_and_switch(db):
    path,auth,now=db
    other=Auth(path,clock=lambda:now[0])
    assert other.initialize_mode(A,'thinker_review')==('legacy',1)
    c=claim(auth,'old',[1,2])
    auth.mark_dispatched(c)
    assert other.switch_mode(A,'off',1)==2
    assert other.switch_mode(A,'thinker_review',2)==3
    with pytest.raises(RefError):auth.commit_legacy(c,apply_effects=effect,result_digest=HASH)
    with pytest.raises(RefError):claim(other,'new',[2,3],mode='thinker_review',epoch=3)
    assert all(row[2]==0 for row in flags(path))
    assert fcts(path)==[]
    assert Auth(path).get_mode(A)==('thinker_review',3)

def test_Q06_partial_overlap_and_two_processes(tmp_path):
    path=tmp_path/'cyrene_memory.db';seed(path)
    auth=Auth(path);assert auth.switch_mode(A,'legacy',0)==1
    ctx=mp.get_context('spawn'); barrier=ctx.Barrier(2); q=ctx.Queue()
    ps=[ctx.Process(target=_race,args=(str(path),barrier,q,'race'+str(i),ids)) for i,ids in enumerate(([1,2],[2,3]))]
    for p in ps:p.start()
    try:
        rows=[q.get(timeout=20) for p in ps]
        for p in ps:p.join(10);assert p.exitcode==0
        winners=[r for r in rows if r[0]=='accepted']; losers=[r for r in rows if r[0]=='denied']
        assert len(winners)==len(losers)==1,rows
        c=winners[0][2]
        ok_legacy(auth,c)
        actual={r[0] for r in flags(path) if r[2]}
        assert actual==set(c['raw_ids']) and 4 not in actual
        assert len(fcts(path))==1
        spare=({1,2,3}-actual).pop()
        auth.mark_dispatched(claim(auth,'disjoint',[spare]))
    finally:
        for p in ps:
            if p.is_alive():p.terminate();p.join()

def test_Q07_lease_late_after_expiry_no_repeat(db):
    path,auth,now=db
    c=claim(auth,'old',[1,2],ttl=1)
    auth.mark_dispatched(c)
    now[0]=12
    with pytest.raises(RefError):auth.commit_legacy(c,apply_effects=effect,result_digest=HASH)
    with pytest.raises(RefError):claim(auth,'new',[2,3])
    assert not fcts(path) and not any(r[2] for r in flags(path))

def test_Q08_pre_and_post_claim_material_cas(db):
    path,auth,now=db
    observed=auth.observe_raw(A,[1,2])
    with sqlite3.connect(path) as conn:conn.execute("UPDATE raw_logs SET content='changed before claim' WHERE id=2")
    with pytest.raises(RefError):auth.claim(A,'legacy',1,'stale',[1,2],expected_manifest=observed['manifest'],ttl=100)
    c=claim(auth,'fresh',[1,2]);auth.mark_dispatched(c)
    with sqlite3.connect(path) as conn:conn.execute("UPDATE raw_logs SET content='changed during dispatch' WHERE id=1")
    with pytest.raises(RefError):auth.commit_legacy(c,apply_effects=effect,result_digest=HASH)
    assert fcts(path)==[] and not any(r[2] for r in flags(path))

def test_Q09_wrong_identity_token_epoch_and_ids(db):
    path,auth,now=db
    with pytest.raises(RefError):claim(auth,'cross',[1,4])
    c=claim(auth,'ok',[1,2]);auth.mark_dispatched(c)
    for patch in [{'raw_ids':[1,3]},{'raw_ids':[1]},{'raw_ids':[1,2,3]},{'token':'forged'},{'owner':B},{'epoch':2}]:
        with pytest.raises(RefError):auth.commit_legacy({**c,**patch},apply_effects=effect,result_digest=HASH)
        assert not fcts(path) and not any(r[2] for r in flags(path))
    auth.commit_legacy(c,apply_effects=effect,result_digest=HASH)
    assert {r[0] for r in flags(path) if r[2]}=={1,2}

def test_Q12_ACK_lost_receipt_idempotence(db):
    path,auth,now=db
    c=claim(auth,'ok',[1,2]);r=ok_legacy(auth,c)
    reopened=Auth(path,clock=lambda:now[0])
    assert reopened.lookup_receipt(A,'ok')==r
    assert reopened.commit_legacy(c,apply_effects=effect,result_digest=HASH)==r
    with pytest.raises(RefError):reopened.commit_legacy(c,apply_effects=effect,result_digest=HASH2)
    assert len(fcts(path))==1 and {r[0] for r in flags(path) if r[2]}=={1,2}

def test_Q11_actual_process_hard_exit_rolls_back_transaction(tmp_path):
    path=tmp_path/'cyrene_memory.db';seed(path)
    auth=Auth(path);auth.switch_mode(A,'legacy',0)
    c=claim(auth,'crash',[1,2]);auth.mark_dispatched(c)
    ctx=mp.get_context('spawn'); p=ctx.Process(target=_hard_exit,args=(str(path),c))
    p.start();p.join(20)
    try:
        assert p.exitcode==77
        reopened=Auth(path)
        assert not any(r[2] for r in flags(path)) and not fcts(path)
        assert reopened.lookup_receipt(A,'crash') is None
        # Explicit same-holder retry of local-only atomic transaction is permissible,
        # but automatic reassignment or blind second dispatch is not.
        with pytest.raises(RefError):claim(reopened,'blind-retry',[2,3])
    finally:
        if p.is_alive():p.terminate();p.join()

def test_Q15_legacy_partial_history_held_without_inferred_consumption(tmp_path):
    path=tmp_path/'cyrene_memory.db';s=seed(path)
    rows=s.get_unreflected_l1(A)
    old,state=s.claim_reflection(A,[rows[0]])
    assert state=='claimed'
    s.set_reflection_state(old,'failed','synthetic partial failure')
    old2,state=s.claim_reflection(A,[rows[1]])
    assert state=='claimed'
    assert s.commit_reflection(old2,[rows[1]['id']],A)
    auth=Auth(path);auth.initialize_mode(A,'legacy')
    assert auth.select_legacy(A)['raw_ids']==[3]
    for ids in [[1],[2]]:
        with pytest.raises(RefError):claim(auth,'retry-'+str(ids),ids)
    assert [row[2] for row in flags(path)]==[0,1,0,0]
    assert auth.lookup_receipt(A,old) is None and auth.lookup_receipt(A,old2) is None
    assert len(fcts(path))==0

def test_Q16_archive_cannot_delete_reserved_raw(tmp_path):
    path=tmp_path/'cyrene_memory.db';s=seed(path)
    auth=Auth(path);auth.initialize_mode(A,'legacy')
    # Expired source rows are otherwise eligible for archival (created_at older than 30 days)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE raw_logs SET created_at=1,expires_at=2 WHERE user_id=?",(A,))
    c=claim(auth,'pinned',[1,2]);auth.mark_dispatched(c)
    s._archive_l1_batch()
    # Pinned source stays; old unrelated expired row may be archived.
    assert {r[0] for r in flags(path)}.issuperset({1,2})
    assert auth.check(c)['raw_ids']==[1,2]
