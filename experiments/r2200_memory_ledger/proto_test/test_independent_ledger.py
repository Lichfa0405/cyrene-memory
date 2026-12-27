"""Independent R2.2-00 acceptance. Stdlib only; DBs are synthetic temporary files."""
import os
import pathlib
import sys
import tempfile
import unittest
import multiprocessing as mp

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'prototype'))
from ledger import Ledger, LedgerError

A, B = 'synthetic-owner-A', 'synthetic-owner-B'
P = {'kind':'experience', 'value':'a synthetic lived detail'}
N = {'kind':'no_change', 'reviewed':True}

def _claim_process(path, barrier, queue, request_id):
    try:
        db = Ledger(path)
        barrier.wait(timeout=10)
        result = db.claim(A,'legacy',1,request_id,[1,2],now=10,ttl=50)
        queue.put(('claimed', request_id, result))
    except LedgerError as exc:
        queue.put(('rejected', request_id, exc.code))
    except BaseException as exc:
        queue.put(('unexpected', request_id, repr(exc)))

def _apply_fault_process(path, queue, token):
    try:
        db=Ledger(path)
        db.apply(A,'legacy',1,'r1',token,[1,2],P,now=12,fail_after_effect=True)
        queue.put(('not_failed',None))
    except RuntimeError as exc:
        queue.put(('fault',str(exc)))
    except BaseException as exc:
        queue.put(('unexpected',repr(exc)))

class Acceptance(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory(prefix='r2200-independent-')
        self.addCleanup(self.t.cleanup)
        self.path=str(pathlib.Path(self.t.name)/'synthetic.db')
        self.db=Ledger(self.path)
        self.epoch=self.db.switch_mode(A,'legacy',0)
        self.assertEqual(self.epoch,1)
        # Deliberately invert event/raw mapping; raw3 has event_id 1.
        for i,event in [(1,3),(2,2),(3,1),(4,40)]:
            self.db.add_raw(A,i,'synthetic raw '+str(i),version=1,event_id=event)
        self.db.switch_mode(B,'legacy',0)
        self.db.add_raw(B,9,'synthetic raw 1',version=1,event_id=1)

    def reopen(self):
        return Ledger(self.path)

    def state(self, owner=A):
        s=self.reopen().snapshot(owner)
        return s

    def flags(self, owner=A):
        # Adapter: raw flag is a required observable; choose only known field names.
        rows=self.state(owner)['raw']
        out={}
        for row in rows:
            self.assertIn('raw_id',row)
            k=next((k for k in ('is_reflected','consumed','reflected') if k in row),None)
            self.assertIsNotNone(k,'missing observable raw flag')
            out[row['raw_id']]=bool(row[k])
        return out

    def assert_clean(self, owner=A):
        s=self.state(owner)
        self.assertFalse(any(self.flags(owner).values()))
        self.assertEqual(s['effects'],[])
        self.assertEqual(s['receipts'],[])

    def claim(self, request='r1', raw_ids=None, now=10, ttl=50, *, owner=A, epoch=1, mode='legacy'):
        return self.reopen().claim(owner,mode,epoch,request,[1,2] if raw_ids is None else raw_ids,now=now,ttl=ttl)

    def apply(self, token, request='r1', ids=None, proposal=None, now=11, *, owner=A, mode='legacy',epoch=1):
        return self.reopen().apply(owner,mode,epoch,request,token,[1,2] if ids is None else ids,P if proposal is None else proposal,now=now)

    def reject(self, fn, codes=None):
        with self.assertRaises(LedgerError) as ctx:
            fn()
        if codes is not None:
            self.assertIn(ctx.exception.code,codes)
        return ctx.exception.code

    def assert_effects(self,n, receipts=None, owner=A):
        s=self.state(owner)
        self.assertEqual(len(s['effects']),n)
        self.assertEqual(len(s['receipts']),n if receipts is None else receipts)

    def test_T01_positive_disjoint_exact_manifest(self):
        a=self.claim()
        b=self.claim('r2',[3])
        self.assertEqual(set(a['raw_ids']),{1,2})
        self.apply(a['token'])
        self.apply(b['token'],'r2',[3])
        self.assertEqual(self.flags(),{1:True,2:True,3:True,4:False})
        self.assert_effects(2)
        self.assert_clean(B)

    def test_T02_partial_overlap(self):
        a=self.claim()
        self.reject(lambda:self.claim('r2',[2,3]),{'overlap','held'})
        self.assert_clean()
        self.apply(a['token'])
        self.assertEqual(self.flags(),{1:True,2:True,3:False,4:False})
        self.reject(lambda:self.claim('r3',[2,3]),{'overlap','held'})
        self.assert_effects(1)
        b=self.claim('r4',[3])
        self.apply(b['token'],'r4',[3])
        self.assert_effects(2)

    def test_T03_cross_process_race_and_positive(self):
        ctx=mp.get_context('spawn')
        barrier=ctx.Barrier(2)
        queue=ctx.Queue()
        workers=[ctx.Process(target=_claim_process,args=(self.path,barrier,queue,'race'+str(i))) for i in range(2)]
        for w in workers:w.start()
        try:
            results=[queue.get(timeout=15),queue.get(timeout=15)]
            for w in workers:
                w.join(10)
                self.assertEqual(w.exitcode,0)
            winners=[r for r in results if r[0]=='claimed']
            losers=[r for r in results if r[0]=='rejected']
            self.assertEqual(len(winners),1,results)
            self.assertEqual(len(losers),1,results)
            self.assertIn(losers[0][2],{'overlap','held'})
            win=winners[0]
            self.apply(win[2]['token'],win[1])
            b=self.claim('later',[4])
            self.apply(b['token'],'later',[4])
            self.assert_effects(2)
            self.assertEqual(self.flags(),{1:True,2:True,3:False,4:True})
        finally:
            for w in workers:
                if w.is_alive():w.terminate();w.join()

    def test_T04_stale_lease_denies_late_worker(self):
        a=self.claim(ttl=1)
        self.reject(lambda:self.apply(a['token'],now=12),{'stale','held'})
        self.reject(lambda:self.claim('r2',[2,3],now=12),{'overlap','held','stale'})
        self.reject(lambda:self.apply(a['token'],now=13),{'stale','held'})
        self.assert_clean()
        b=self.claim('unrelated',[4],now=13)
        self.apply(b['token'],'unrelated',[4],now=14)
        self.assert_effects(1)

    def test_T05_replaced_input(self):
        a=self.claim()
        self.reopen().replace_raw(A,2,'new decision supersedes old',version=2,event_id=2)
        self.reject(lambda:self.apply(a['token']),{'input_changed','held','stale'})
        self.assert_clean()

    def test_T06_wrong_raw_ids_event_collision(self):
        a=self.claim()
        for bad in ([3,2],[1],[1,2,3],[1,1]):
            with self.subTest(bad=bad):
                self.reject(lambda:self.apply(a['token'],ids=bad),{'wrong_raw_ids','invalid_input','held','stale'})
                self.assert_clean()
        # New isolated case holds expected ID 1 although its event ID is 3.
        self.assertEqual(set(a['raw_ids']),{1,2})

    def test_T07_invalid_never_consumed(self):
        a=self.claim()
        for bad in ('nonsense',{}, {'kind':'experience','value':''}, {'kind':'unknown'}, {'kind':'no_change'}, {'kind':'no_change','reviewed':False}, {'kind':'no_change','reviewed':'true'}):
            with self.subTest(bad=bad):
                self.reject(lambda:self.apply(a['token'],proposal=bad),{'invalid_proposal','invalid_input','held','stale'})
                self.assert_clean()

    def test_T07b_explicit_no_change_review_positive(self):
        a=self.claim(raw_ids=[1])
        self.apply(a['token'],ids=[1],proposal=N)
        self.assertEqual(self.flags(),{1:True,2:False,3:False,4:False})
        self.assert_effects(0,1)

    def test_T08_fault_after_effect_restart(self):
        a=self.claim()
        ctx=mp.get_context('spawn')
        q=ctx.Queue()
        w=ctx.Process(target=_apply_fault_process,args=(self.path,q,a['token']))
        w.start()
        try:
            result=q.get(timeout=15)
            w.join(10)
            self.assertEqual(w.exitcode,0)
            self.assertEqual(result[0],'fault',result)
            self.assert_clean()
            # No implicit re-dispatch: same reservation may recover through explicit retry.
            self.apply(a['token'],now=13)
            self.assert_effects(1)
            self.assertEqual(self.flags(),{1:True,2:True,3:False,4:False})
        finally:
            if w.is_alive():w.terminate();w.join()

    def test_T09_mode_epoch_fences_pending(self):
        a=self.claim()
        self.assertEqual(self.reopen().switch_mode(A,'off',1),2)
        self.reject(lambda:self.apply(a['token']),{'mode_epoch','stale','held'})
        self.assertEqual(self.reopen().switch_mode(A,'thinker_review',2),3)
        self.reject(lambda:self.claim('r2',[1,2],mode='thinker_review',epoch=3),{'overlap','held'})
        self.reject(lambda:self.apply(a['token']),{'mode_epoch','held','stale'})
        self.assertEqual(self.state()['epoch'],3)
        self.assertEqual(self.state()['mode'],'thinker_review')
        self.assert_clean()
        b=self.claim('new',[4],mode='thinker_review',epoch=3)
        self.apply(b['token'],'new',[4],mode='thinker_review',epoch=3)
        self.assert_effects(1)

    def test_T10_duplicate_ack_and_payload_conflict(self):
        a=self.claim()
        dup=self.claim()
        self.assertEqual(a,dup)
        r=self.apply(a['token'])
        self.assertEqual(r,self.apply(a['token'],now=15))
        self.assert_effects(1)
        self.reject(lambda:self.apply(a['token'],proposal={'kind':'experience','value':'different'}),{'request_conflict','invalid_proposal','wrong_raw_ids','stale'})
        self.reject(lambda:self.apply(a['token'],ids=[1,2,3]),{'request_conflict','wrong_raw_ids','invalid_input','stale'})
        self.assert_effects(1)
        self.assertEqual(self.flags(),{1:True,2:True,3:False,4:False})

    def test_T11_cross_owner(self):
        self.reject(lambda:self.claim(raw_ids=[1,9]),{'not_found','wrong_raw_ids','invalid_input','held'})
        self.assert_clean()
        a=self.claim()
        self.reject(lambda:self.apply(a['token'],owner=B),{'not_found','stale','wrong_raw_ids','mode_epoch','request_conflict'})
        self.apply(a['token'])
        self.reject(lambda:self.apply(a['token'],owner=B),{'not_found','stale','wrong_raw_ids','mode_epoch','request_conflict'})
        self.assert_clean(B)
        self.assert_effects(1)

    def test_T12_owner_independent_progress(self):
        self.claim()
        b=self.claim('other',[9],owner=B)
        self.apply(b['token'],'other',[9],owner=B)
        self.assertEqual(self.flags(B),{9:True})
        self.assert_effects(1,owner=B)
        self.assert_clean(A)

if __name__=='__main__':
    unittest.main(verbosity=2)
