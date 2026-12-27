#!/usr/bin/env python3
"""Independent full suite; no pytest global ignore; explicit manual #26 excluded per contract."""
import argparse, pathlib, re, subprocess, json, os, sys
from collections import Counter
def git(p,*args):
    return subprocess.check_output(['git','-C',str(p),*args], text=True).strip()
def run(root,output,groups):
    output.mkdir(parents=True,exist_ok=True)
    rows=[]
    for g in groups:
        command=[sys.executable,'-B','-m','pytest','-q',g,'--tb=no','-r','fE']
        result=subprocess.run(command,cwd=root,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
        log=result.stdout
        (output/(g.replace('/','_')+'.log')).write_text(log)
        summary=log.strip().splitlines()[-1] if log.strip() else ''
        failures=sorted(set(l.removeprefix('FAILED ').split(' - ',1)[0] for l in log.splitlines() if l.startswith('FAILED ')))
        errors=sorted(set(l.removeprefix('ERROR ').split(' - ',1)[0] for l in log.splitlines() if l.startswith('ERROR ')))
        row={'group':g,'exit':result.returncode,'summary':summary,'failures':failures,'errors':errors}
        rows.append(row)
        print(root.name,g,summary,flush=True)
    rec={'head':git(root,'rev-parse','HEAD'),'tree':git(root,'rev-parse','HEAD^{tree}'),'dirty':git(root,'status','--porcelain'),'python':sys.version,'rows':rows}
    (output/'result.json').write_text(json.dumps(rec,indent=2)+'\n')
    return rec
def main():
    p=argparse.ArgumentParser()
    p.add_argument('label')
    p.add_argument('root',type=pathlib.Path)
    p.add_argument('--out',type=pathlib.Path,required=True)
    a=p.parse_args(); root=a.root.resolve()
    # #26 preserves manual frozen failures; ordinary suites are each pre-existing experiment test dir.
    groups=['tests','test_reader.py',*sorted({str(x.parent.relative_to(root)) for x in (root/'experiments').rglob('test*.py') if 'r2200_memory_ledger' not in x.parts})]
    run(root,a.out/a.label,groups)
if __name__=='__main__': main()
