"""Independent supplementary acceptance; original frozen suite stays unchanged.

T07b adapts the API to the additional explicit trusted review argument, while
retaining the expected positive reviewed-no-change semantics and adding a
negative for model-supplied review marker alone.
"""
import hashlib
import multiprocessing as mp
import pathlib
import sqlite3
import os
import unittest
import test_independent_ledger as old
from ledger import Ledger, LedgerError

def _hard_kill(path, token, phase):
    class FaultLedger(Ledger):
        def _conn(self):
            conn=super()._conn()
            conn.create_function('r2200_test_die',0,lambda:os._exit(91))
            if phase=='effect':
                conn.execute('CREATE TEMP TRIGGER crash AFTER INSERT ON effects BEGIN SELECT r2200_test_die(); END')
            elif phase=='first_raw':
                conn.execute('CREATE TEMP TRIGGER crash AFTER UPDATE ON raw WHEN NEW.is_reflected=1 BEGIN SELECT r2200_test_die(); END')
            else:
                raise RuntimeError('invalid test phase')
            return conn
    FaultLedger(path).apply(old.A,'legacy',1,'r1',token,[1,2],old.P,now=12)
    raise SystemExit(92)  # Trigger missed: fail independent test.

class FinalAcceptance(old.Acceptance):
    def test_T07b_explicit_no_change_review_positive(self):
        a=self.claim(raw_ids=[1])
        self.reject(lambda:self.apply(a['token'],ids=[1],proposal=old.N),{'invalid_proposal','invalid_input','held','stale'})
        self.assert_clean()
        self.reopen().apply(old.A,'legacy',1,'r1',a['token'],[1],old.N,now=11,reviewed_no_change=True)
        self.assertEqual(self.flags(),{1:True,2:False,3:False,4:False})
        self.assert_effects(0,1)

    def test_S01_preclaim_manifest_drift(self):
        seen=self.reopen().observe(old.A,[1,2])
        self.assertEqual({x['raw_id'] for x in seen['manifest']},{1,2})
        self.reopen().replace_raw(old.A,2,'changed while cached',version=2,event_id=2)
        self.reject(lambda:self.reopen().claim(old.A,'legacy',1,'stale-prescan',[1,2],now=10,ttl=50,expected_manifest=seen['manifest']),{'input_changed','invalid_input','request_conflict','held','stale'})
        self.assert_clean()
        s=self.state()
        self.assertEqual(s['occupancy'],[])
        self.assertEqual(s['batches'],[])
        a=self.claim()
        self.assertEqual({x['raw_id']:x['content'] for x in a['materials']}[2],'changed while cached')
        self.assertNotEqual(a['manifest'],seen['manifest'])
        self.apply(a['token'])
        self.assert_effects(1)

    def test_S02_manifest_event_collision(self):
        seen=self.reopen().observe(old.A,[1])
        self.assertEqual(seen['materials'][0]['event_id'],3)
        self.reject(lambda:self.reopen().claim(old.A,'legacy',1,'event-as-raw',[3],now=10,ttl=50,expected_manifest=seen['manifest']),{'input_changed','invalid_input','request_conflict','wrong_raw_ids','held'})
        self.assert_clean()
        self.assertEqual(self.state()['occupancy'],[])
        a=self.reopen().claim(old.A,'legacy',1,'raw-only',[1],now=10,ttl=50,expected_manifest=seen['manifest'])
        self.assertEqual(a['raw_ids'],[1])
        self.apply(a['token'],'raw-only',[1])
        self.assertEqual(self.flags(),{1:True,2:False,3:False,4:False})
        self.assert_effects(1)

    def test_S03_nonprototype_database_untouched(self):
        p=pathlib.Path(self.t.name)/'other.sqlite'
        with sqlite3.connect(p) as conn:
            conn.execute('CREATE TABLE synthetic_unrelated (k TEXT PRIMARY KEY)')
            conn.execute('INSERT INTO synthetic_unrelated VALUES (?)',('synthetic only',))
        before=hashlib.sha256(p.read_bytes()).hexdigest()
        self.reject(lambda:Ledger(p),{'not_prototype'})
        self.assertEqual(before,hashlib.sha256(p.read_bytes()).hexdigest())
        with sqlite3.connect(p) as conn:
            self.assertEqual(conn.execute('SELECT * FROM synthetic_unrelated').fetchall(),[('synthetic only',)])
            self.assertEqual(conn.execute('SELECT name FROM sqlite_master WHERE type="table"').fetchall(),[('synthetic_unrelated',)])

    def test_S04_legacy_quarantine_reflected_exclusion(self):
        self.reopen().add_raw(old.A,5,'historic already reflected but no ledger receipt',is_reflected=True)
        self.reopen().add_raw(old.A,6,'historic partial write uncertain')
        self.reopen().quarantine(old.A,[6],'legacy_partial_unknown')
        self.reject(lambda:self.claim('historic-reflected',[5]),{'overlap','held'})
        self.reject(lambda:self.claim('historic-uncertain',[6]),{'held','overlap'})
        s=self.state()
        self.assertEqual({x['raw_id']:x['state'] for x in s['occupancy']},{5:'consumed',6:'held'})
        self.assertEqual(s['effects'],[])
        self.assertEqual(s['receipts'],[])
        self.assertTrue(self.flags()[5])
        self.assertFalse(self.flags()[6])

    def _do_hard_kill(self,phase):
        a=self.claim()
        ctx=mp.get_context('spawn')
        proc=ctx.Process(target=_hard_kill,args=(self.path,a['token'],phase))
        proc.start()
        try:
            proc.join(15)
            self.assertEqual(proc.exitcode,91,'hard-kill trigger did not execute')
            self.assert_clean()
            s=self.state()
            self.assertEqual([x['state'] for x in s['batches']],['pending'])
            self.assertEqual({x['raw_id']:x['state'] for x in s['occupancy']},{1:'pending',2:'pending'})
            self.apply(a['token'],now=13)
            self.assert_effects(1)
            self.assertEqual(self.flags(),{1:True,2:True,3:False,4:False})
        finally:
            if proc.is_alive():proc.terminate();proc.join()

    def test_S05_hard_process_death_after_actual_effect_insert(self):
        self._do_hard_kill('effect')

    def test_S06_hard_process_death_after_actual_first_raw_update(self):
        self._do_hard_kill('first_raw')

if __name__=='__main__':
    unittest.main(verbosity=2)
