"""Independent hard process crash at actual sqlite statement in prototype."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os, subprocess, sys, sqlite3
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'prototype'))
from ledger import Ledger, LedgerError

A='synthetic-owner'
P={'kind':'experience','value':'approved synthetic exercise'}

def need(ok, label):
    if not ok: raise AssertionError(label)

class KillAfterEffect(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        result = super().execute(sql, parameters)
        if sql.strip().upper().startswith('INSERT INTO EFFECTS'):
            os._exit(77)
        return result

def worker(path,token):
    db=Ledger(path)
    def _conn():
        c=sqlite3.connect(path,timeout=15,isolation_level=None,factory=KillAfterEffect)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c
    db._conn=_conn
    db.apply(A,'legacy',1,'r1',token,[1,2],P,now=12)
    raise AssertionError("expected abrupt child exit")

def parent():
    with TemporaryDirectory(prefix='r2200-kill-') as t:
        path=str(Path(t)/'synthetic.db'); db=Ledger(path)
        db.switch_mode(A,'legacy',0)
        for i in range(1,4): db.add_raw(A,i,f'raw synthetic {i}',event_id=4-i)
        result=db.claim(A,'legacy',1,'r1',[1,2],now=10,ttl=100)
        before=db.snapshot(A)
        child=subprocess.run([sys.executable,'-B',__file__,path,result['token']])
        need(child.returncode==77,'hard crash return code')
        reopened=Ledger(path)
        need(reopened.snapshot(A)==before,'entire pre-apply snapshot must survive hard crash')
        receipt=reopened.apply(A,'legacy',1,'r1',result['token'],[1,2],P,now=13)
        # Lose the return value, then independently reopen, exact receipt replay.
        reopened=Ledger(path)
        newreceipt=reopened.apply(A,'legacy',1,'r1',result['token'],[1,2],P,now=14)
        state=reopened.snapshot(A)
        need(receipt==newreceipt,'receipt idempotence')
        need(len(state['effects'])==len(state['receipts'])==1,'no duplicate effect/receipt')
        need([r['is_reflected'] for r in state['raw']]==[1,1,0],'only exact raw flags')
        print('PASS process os._exit(77) after actual INSERT effect; reopened snapshot identical, explicit apply once, lost ACK retry exactly same receipt, unrelated third raw untouched')

if __name__=='__main__':
    if len(sys.argv)>1: worker(*sys.argv[1:])
    else: parent()
