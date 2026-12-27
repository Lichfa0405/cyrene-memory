"""Frozen 4770242 baseline observations; no candidate APIs or real data.
Run with PYTHONPATH pointing to exact clean baseline. This diagnostic deliberately
reports missing features rather than changing/weakening assertions to fit baseline.
"""
import asyncio, copy, json, logging, multiprocessing as mp, os, signal
import socket, sqlite3, sys, tempfile, time
from contextlib import closing
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
import tool_receipts
from remote_memory import RemoteMemory, MemoryBridgeError
from storage import CyreneStorage

TOKEN="b"*48
IDENTITY={"sender_id":"owner","platform_id":"fixture","session_id":"fixture-session"}
FIELDS={"name":"fixture", "arguments":"fixture-args", "output":"fixture-output"}
LOG=logging.getLogger("frozen-r2302")
BASELINE="4770242ad186d1e8aa9bebe405ed5ddd2b3ed9e0"

def cfg(port):
    return {"endpoint":f"http://127.0.0.1:{port}", "platform_id":"fixture", "sender_id":"owner",
            "tool_receipts_enabled":True}

def child_run(port, conn, count, lost_ack=False):
    # Only immutable tool result callback records, no real tool/model execution.
    os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"]=TOKEN
    async def run():
        c=RemoteMemory(cfg(port))
        sent=[]
        original=c.call
        ready=asyncio.Event()
        async def tracked(*args, **kwargs):
            sent.append(kwargs["receipt_id"])
            try:
                result=await original(*args, **kwargs)
            except MemoryBridgeError:
                ready.set()
                raise
            if lost_ack:
                # Actual server returned a valid receipt, but the processor dies
                # before consuming it. Parent verifies server DB separately.
                ready.set()
                await asyncio.Event().wait()
            return result
        c.call=tracked
        keys=[c.queue_receipt(IDENTITY, FIELDS, LOG) for _ in range(count)]
        if count:
            await asyncio.wait_for(ready.wait(), 4)
        # No new queue callback on restart. A real persistent implementation
        # would need its own recovery startup, absent in this baseline.
        await asyncio.sleep(.05)
        conn.send({"keys":keys,"in_memory":len(c._receipts),"http_attempts":len(sent),
                   "actual_executions":count})
        if count:
            await asyncio.Event().wait()
    asyncio.run(run())

def launch(ctx, port, count, lost_ack=False):
    receiver,sender=ctx.Pipe(duplex=False)
    process=ctx.Process(target=child_run,args=(port,sender,count,lost_ack))
    process.start();sender.close()
    if not receiver.poll(8):
        process.kill(); process.join()
        raise RuntimeError("child probe timeout")
    result=receiver.recv();receiver.close()
    return process,result

def kill(process):
    process.kill();process.join(5)
    assert process.exitcode==-signal.SIGKILL
    return process.exitcode

def restart(ctx,port,num=1):
    # Start independent OS children concurrently, never replay a tool manually.
    pipes=[];procs=[]
    for _ in range(num):
        rx,tx=ctx.Pipe(duplex=False);p=ctx.Process(target=child_run,args=(port,tx,0))
        p.start();tx.close();pipes.append(rx);procs.append(p)
    result=[]
    for rx,p in zip(pipes,procs):
        assert rx.poll(5);result.append(rx.recv());rx.close();p.join(5);assert p.exitcode==0
    return result

def unavailable(ctx):
    with socket.socket() as s:
        s.bind(("127.0.0.1",0));port=s.getsockname()[1]
        p,a=launch(ctx,port,1)
        assert a["in_memory"]==1 and a["http_attempts"]>=1
        code=kill(p);r=restart(ctx,port)
        assert sum(x["in_memory"] for x in r)==0
        d01={"status":"FAIL_OBSERVED","before":a,"kill_exit":code,"after_restart":r,
             "unconfirmed_lost":1}
        p,a=launch(ctx,port,1);code=kill(p);r=restart(ctx,port,2)
        assert len(r)==2 and all(x["in_memory"]==0 and x["http_attempts"]==0 for x in r)
        d03={"status":"MISSING_RECOVERY_CAPABILITY","before":a,"kill_exit":code,
             "two_recovery_processes":r,
             "note":"No durable queue or recovery claimant exists; no double-claim result inferred."}
        p,a=launch(ctx,port,33);code=kill(p);r=restart(ctx,port)
        assert len([k for k in a["keys"] if k])==32 and a["keys"][-1] is None
        assert r[0]["in_memory"]==0
        d04={"status":"FAIL_OBSERVED","before":a,"kill_exit":code,"after_restart":r,
             "accepted_pending_lost":32,"queue_full_rejected":1}
        return d01,d03,d04

def actual_record(root,fields=FIELDS):
    store=CyreneStorage(str(Path(root)/"synthetic.db"))
    plugin=SimpleNamespace(storage=store,inject_enabled=True,_is_private_chat=lambda _:True,
                          _is_cron_event=lambda _:False,_tool_evidence_dir=lambda:Path(root))
    evt=SimpleNamespace(get_sender_id=lambda:"owner",get_platform_id=lambda:"fixture",
                        get_session_id=lambda:"fixture-session",unified_msg_origin="fixture:private:fixture-session")
    return store,plugin,evt

def d05(root):
    store,plugin,evt=actual_record(root)
    key="a"*32
    r=tool_receipts.record(plugin,evt,key,**FIELDS)
    same=tool_receipts.record(plugin,evt,key,**FIELDS)
    try:
        tool_receipts.record(plugin,evt,key,**{**FIELDS,"output":"changed-output"})
    except ValueError as e:
        reason=str(e)
    else: raise AssertionError("modified receipt accepted")
    with closing(store._conn()) as db:
        event_count,=db.execute("SELECT count(*) FROM event_stream").fetchone()
        receipt_count,=db.execute("SELECT count(*) FROM tool_bridge_receipts").fetchone()
    assert event_count==receipt_count==1 and same["duplicate"] and same["event_id"]==r["event_id"]
    return {"status":"PASS_CONTROL","events":event_count,"receipts":receipt_count,"reason":reason}

def d02(ctx,root):
    from standalone import LocalChat, LocalHTTPServer
    cfg={"owner_user_id":"owner","models":{"default":{"model":"fixture","base_url":"http://127.0.0.1:1/v1"}},
         "memory":{"reflection":{"enabled":False},"embedding":{"enabled":False},
                   "memory_injection":{"enabled":True},"core_shadow_enable":False,"core_recall_pilot_enable":False},
         "astrbot_bridge":{"enabled":True,"platform_id":"fixture","sender_id":"owner","tool_receipts_enabled":True}}
    os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"]=TOKEN
    attempts=[]
    async def run():
        chat=LocalChat(Path(root),cfg)
        try:
            with LocalHTTPServer(0,chat) as server:
                th=Thread(target=server.serve_forever,args=(0.05,),daemon=True);th.start()
                try:
                    p,a=await asyncio.to_thread(launch,ctx,server.server_port,1,True)
                    code=kill(p)
                    r=await asyncio.to_thread(restart,ctx,server.server_port)
                    with closing(chat.plugin.storage._conn()) as db:
                        events,=db.execute("SELECT count(*) FROM event_stream WHERE kind='tool'").fetchone()
                        receipt,=db.execute("SELECT receipt_id FROM tool_bridge_receipts").fetchone()
                    assert events==1 and receipt==a["keys"][0] and r[0]["in_memory"]==0
                    return {"status":"FAIL_OBSERVED","before":a,"kill_exit":code,"after_restart":r,
                            "actual_server_events":events,"actual_server_receipt":receipt,
                            "note":"Committed event but restarted client cannot reconcile receipt."}
                finally:
                    await asyncio.to_thread(server.shutdown);th.join()
        finally:
            await chat.close()
    return asyncio.run(run())

def main():
    ctx=mp.get_context("spawn")
    with tempfile.TemporaryDirectory(prefix="r2302-baseline-") as root:
        root=Path(root);a,b,c=unavailable(ctx)
        p=root/"ack";p.mkdir();p2=root/"conflict";p2.mkdir()
        result={"baseline":BASELINE,"D01":a,"D02":d02(ctx,p),"D03":b,"D04":c,"D05":d05(p2),
                "D06":{"status":"MISSING_LOCAL_STORE","note":"No local outbox storage write to fault; ENOSPC on future queue requires candidate test."},
                "D07":{"status":"NOT_APPLICABLE_LOCAL_PERSISTENCE","note":"No persistent local payload on baseline. Original transport and server evidence still accept tool output; only synthetic secret controls may be tested."},
                "D08":{"status":"EXISTING_RETRY_CONTROL","note":"Run shipped test_real_hook_http_lost_ack_and_replay and test_real_outage; recovery after process death absent."},
                "D09":{"status":"EXISTING_SERVER_AUTH_CONTROL","note":"Run shipped real-hook HTTP rejection tests; no local recovery mechanism to exercise revocation."},
                "D10":{"status":"MISSING_LOCAL_STORE","note":"No local queue SQLite file exists; corrupt synthetic future database cannot be opened by baseline."}}
        print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
