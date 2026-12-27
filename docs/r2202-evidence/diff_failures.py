#!/usr/bin/env python3
"""Compare exact grouped pytest node failure sets and preserve count totals."""
import json,re,sys
from pathlib import Path
root=Path(sys.argv[1])
records={name:json.loads((root/name/'result.json').read_text()) for name in ('main','combined','candidate')}
def fails(rec):
    return {(r['group'],f) for r in rec['rows'] for f in r['failures']}
def summary(rec):
    rows=rec['rows']
    return {'head':rec['head'],'tree':rec['tree'],'dirty':rec['dirty'],'passed':sum(int((re.search(r'(\d+) passed',r['summary']) or [None,0])[1]) for r in rows),
            'failed_nodes':len(fails(rec)),'runner_errors':[(r['group'],r['exit'],r['errors']) for r in rows if r['exit'] not in (0,1) and not(r['group']=='test_reader.py' and r['exit']==5) or r['errors']]}
current=fails(records['candidate'])
out={'summary':{name:summary(rec) for name,rec in records.items()},
     'comparisons':{name:{'candidate_only':sorted(current-fails(records[name])),
                            'baseline_only':sorted(fails(records[name])-current),
                            'unchanged':sorted(current&fails(records[name]))} for name in ('main','combined')}}
(root/'comparison.json').write_text(json.dumps(out,indent=2)+'\n')
print(json.dumps({**out['summary'],'diff_counts':{name:{k:len(v) for k,v in c.items()} for name,c in out['comparisons'].items()}},indent=2))
