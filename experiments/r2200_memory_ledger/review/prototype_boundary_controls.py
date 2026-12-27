"""Additional independent synthetic controls after prototype F03 review."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sys,sqlite3,hashlib
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'prototype'))
from ledger import Ledger, LedgerError, digest
A='synthetic-owner'

def require(value,label):
    if not value: raise AssertionError(label)

def deny(fn, expected):
    try: fn()
    except LedgerError as e:
        require(e.code in expected, (expected,e.code))
    else: raise AssertionError('expected denial')

def main():
    with TemporaryDirectory(prefix='r2200-boundary-') as t:
        path=Path(t)/'synthetic.db'
        d=Ledger(path); d.switch_mode(A,'legacy',0)
        d.add_raw(A,1,'old decision',event_id=2)
        d.add_raw(A,2,'same raw index is not event ID',event_id=1)
        cached=d.observe(A,[1])
        d.replace_raw(A,1,'new reversal',version=2,event_id=2)
        deny(lambda:d.claim(A,'legacy',1,'old',[1],now=10,ttl=30,expected_manifest=cached['manifest']),{'input_changed'})
        require(d.snapshot(A)['batches']==[],'no stale reservation')
        current=d.observe(A,[1]); fresh=d.claim(A,'legacy',1,'new',[1],now=10,ttl=30,expected_manifest=current['manifest'])
        require(fresh['manifest']==current['manifest'] and fresh['materials']==current['materials'],'claim returns authoritative frozen materials')
        require(fresh['materials'][0]['content']=='new reversal' and fresh['materials'][0]['raw_id']==1,'exact current raw not event index')
        no_change={'kind':'no_change','reviewed':True}
        deny(lambda:d.apply(A,'legacy',1,'new',fresh['token'],[1],no_change,now=11),{'invalid_proposal'})
        s=Ledger(path).snapshot(A)
        require(s['effects']==s['receipts']==[] and not any(r['is_reflected'] for r in s['raw']),'false no_change has no mutation')
        print('PASS F03 cached manifest drift denied before reserve; fresh claim frozen raw_id=1 content=new reversal, event_id=2; model-like no_change rejected without separate trusted review')
        # Mark legacy material unknown and ensure held after reopening and across modes.
        d.add_raw(A,3,'ambiguous historical legacy effect')
        d.add_raw(A,4,'legacy reflected',is_reflected=True)
        d.quarantine(A,[3],'legacy_unknown')
        d=Ledger(path); d.switch_mode(A,'thinker_review',1)
        for rid in [1,3,4]:
            deny(lambda:d.claim(A,'thinker_review',2,f'x{rid}',[rid],now=12,ttl=30),{'held','overlap'})
        s=d.snapshot(A); require({r['raw_id']:r['state'] for r in s['occupancy']}=={1:'held',3:'held',4:'consumed'},'durable legacy held/unverified and mode fence')
        print('PASS historical uncertain source held, previously reflected source consumed/unverified; mode switch retains pending hold')
        # Actual ordinary SQLite without prototype marker: read-only early rejection and byte identity.
        nonproto=Path(t)/'ordinary-synthetic.db'
        with sqlite3.connect(nonproto) as c:
            c.execute("CREATE TABLE raw_logs(id INTEGER PRIMARY KEY,content TEXT)")
            c.execute("INSERT INTO raw_logs VALUES(1,'synthetic')")
        before=hashlib.sha256(nonproto.read_bytes()).hexdigest()
        deny(lambda:Ledger(nonproto),{'not_prototype'})
        require(hashlib.sha256(nonproto.read_bytes()).hexdigest()==before,'nonprototype db unchanged')
        print('PASS nonprototype synthetic SQLite refused, whole-file SHA unchanged')

if __name__=='__main__': main()
