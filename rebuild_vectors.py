import sqlite3, struct, json, urllib.request, time
DB='cyrene_memory.db'; API='http://127.0.0.1:11434/api/embed'; MODEL='qwen3-embedding:0.6b'
c=sqlite3.connect(DB, timeout=30)
def blob(v): return struct.pack(f'{len(v)}f', *v) if v else b''
def embed(text):
    body=json.dumps({"model":MODEL,"input":text},ensure_ascii=False).encode()
    r=urllib.request.Request(API,data=body,headers={"Content-Type":"application/json"})
    d=json.load(urllib.request.urlopen(r,timeout=120))
    e=d.get("embeddings") or []
    return e[0] if e else None
todo=[]
for t,typ in (('l1_working','l1'),('l0_profile','l0')):
    q=f"SELECT x.id,x.key,x.value FROM {t} x WHERE x.user_id='100000000' AND NOT EXISTS(SELECT 1 FROM embeddings e WHERE e.record_id=x.id AND e.record_type='{typ}')"
    for rid,k,v in c.execute(q): todo.append((rid,typ,f"{k}: {v}"))
print("待补:",len(todo),flush=True)
ok=fail=0
for rid,typ,text in todo:
    try:
        vec=embed(text)
        if not vec: fail+=1; print(f"{typ} {rid} 空向量",flush=True); continue
        c.execute("INSERT OR REPLACE INTO embeddings(record_id,record_type,vector,updated_at) VALUES(?,?,?,?)",(rid,typ,blob(vec),time.time()))
        c.commit(); ok+=1; print(f"{typ} {rid} ok {len(vec)}d",flush=True)
    except Exception as ex:
        fail+=1; print(f"{typ} {rid} 失败 {ex}",flush=True)
print(f"完成：成功 {ok} 失败 {fail}",flush=True)
