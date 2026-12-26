"""Frozen independent Fix01 acceptance on a fresh, wholly artificial fixture.

No evidence/answer material from the six prior real-model topics is reused.
Scripted transport only: this proves protocol behavior, not model intelligence.
"""
import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sqlite3
import sys
from threading import Thread

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, memory_access

OWNER = "fixture-museum"
DB = "cyrene_memory.db"

# Fictional rotating exhibit. Summary records say nothing about the historic
# seal's material. The linked original reports it, outside the first 5 rows.
SCOPE = {
    "sources": ["event", "l2", "task"], "since": 100, "until": 900,
    "projects": {"vault-demo": [
        "event:171", "event:172", "event:173", "event:174", "event:175",
        "event:176", "event:981", "event:982", "event:983",
        "event:984", "l2:51", "l2:52", "task:61",
    ], "sibling-demo": ["event:980"]},
    "links": {"l2:51": ["event:171", "event:980", "event:981", "event:982",
                         "event:983", "event:984"],
              "l2:52": ["event:980", "event:981", "event:982", "event:983", "event:984"]},
}
REQ = {"request_id": "fresh-museum", "scope_id": "fixture",
       "question": "What material was used for the obsolete exhibit seal, and what is the current delivery status?",
       "filters": {"project": "vault-demo"}}
HIDDEN_REFS = ("event:980", "event:981", "event:982", "event:983", "event:984")
HIDDEN_QUOTES = ("EXCLUDED_SIBLING", "EXCLUDED_OWNER", "EXCLUDED_TIME")


def populate(path):
    with closing(sqlite3.connect(path)) as con:
        con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS event_stream(id INTEGER PRIMARY KEY, user_id TEXT,role TEXT,content TEXT,created_at REAL);
        CREATE TABLE IF NOT EXISTS l2_events(id INTEGER PRIMARY KEY,user_id TEXT,event_time REAL,created_at REAL,content TEXT);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY,user_id TEXT,title TEXT,status TEXT,summary TEXT,updated_at REAL);
        INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES
          (171,'fixture-museum','user','Old exhibit seal used cork; retired last spring.',110),
          (172,'fixture-museum','user','Replacement seal requires measurements.',180),
          (173,'fixture-museum','user','Display cabinet wiped.',220),
          (174,'fixture-museum','user','Paint queue reviewed.',310),
          (175,'fixture-museum','user','Battery inventory checked.',420),
          (176,'fixture-museum','user','Audio exhibit inventory reviewed.',530),
          (980,'fixture-museum','user','EXCLUDED_SIBLING',850),
          (981,'another-owner','user','EXCLUDED_OWNER',851),
          (982,'fixture-museum','user','EXCLUDED_TIME',990);
        INSERT INTO l2_events(id,user_id,event_time,created_at,content) VALUES
          (51,'fixture-museum',800,800,'Historic seal documented in old installation note.'),
          (52,'fixture-museum',810,810,'Gallery reception summary; no usable primary source.');
        INSERT INTO tasks(id,user_id,title,status,summary,updated_at) VALUES (61,'fixture-museum','display delivery','active','Current delivery not completed.',820);
        """)
        con.commit()


@pytest.fixture
def db(tmp_path):
    # Evidence database is a consistent copy of a separately seeded synthetic
    # WAL-mode database, not a file-level live copy.
    origin = tmp_path / "origin.sqlite"
    populate(origin)
    path = tmp_path / DB
    with closing(sqlite3.connect(origin.resolve().as_uri()+"?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
    return path


def q(**query):
    return {"action": "query", "query": query}


def finish(*refs, unknown="seal material not confirmed", conclusion="Delivery remains active."):
    return {"action": "final", "reason": "Recorded evidence, not confirmation of external facts.",
            "conclusion": conclusion, "unknown": unknown, "refs": list(refs),
            "conflicts": [], "advice": [], "hypotheses": []}


def uncertain():
    return finish(unknown="Cannot confirm seal material from available records.",
                  conclusion="Cannot confirm.")


def dump(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def prompts(calls):
    return [(m[0]["content"], json.loads(m[1]["content"])) for m in calls]


def denied_query_example(system):
    # Detect JSON query action advertised as a response, not general words
    # 'query' / '检索' that might explain why search is unavailable.
    return bool(re.search(r'"action"\s*:\s*"query"', system))


def contains_uncertain_example(system):
    # Require a standalone legal empty-citation JSON final example.
    for offset, c in enumerate(system):
        if c != "{":
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(system[offset:])
        except (ValueError, TypeError):
            continue
        if (isinstance(data, dict) and data.get("action") == "final"
                and data.get("refs") == [] and isinstance(data.get("unknown"), str)
                and data["unknown"].strip() and data.get("conclusion") and data.get("reason")):
            return True
    return False


class Stub:
    model = "fixture-scripted"
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def complete(self, messages, tools=None, **kw):
        assert tools is None
        self.calls.append(deepcopy(messages))
        n = len(self.calls) - 1
        assert n < len(self.responses), "unexpected extra model call"
        response = self.responses[n]
        if callable(response):
            response = response(messages)
        return {"content": response if isinstance(response, str) else dump(response)}


def app_for(db, stub, **budget):
    app = build(db.parent, OWNER, {"enabled": True, "model": "stub",
        "scopes": {"fixture": deepcopy(SCOPE)}, "retrieval": budget}, {"stub": stub})
    assert app is not None
    return app


def run(db, responses, *, request=None, **budget):
    async def execute():
        stub = Stub(responses)
        app = app_for(db, stub, **budget)
        try:
            ticket = await app.request("POST", "submit", {}, request or deepcopy(REQ))
            await asyncio.wait_for(app.active, 8)
            return app.archive.read(ticket["run_id"]), stub.calls
        finally:
            await app.close()
    return asyncio.run(execute())


def lookup(data, ref):
    return next(row for row in data["evidence"] if row["ref"] == ref)


def capability_signal(row):
    """Contract, not chosen spelling: explicit link/capability status on a row.

    Boolean, list/count, or named availability string are accepted. Bare
    evidence type, ref, timestamp and quote don't communicate availability.
    """
    def status(key, val):
        label = key.lower()
        if not any(token in label for token in ("link", "raw", "original", "follow", "back", "related")):
            return None
        if type(val) is bool:
            return val
        if isinstance(val, (list, tuple)):
            return bool(val)
        if type(val) is int:
            return val > 0
        if isinstance(val, str):
            if val.lower() in {"available", "yes", "true", "linked"}:
                return True
            if val.lower() in {"unavailable", "none", "no", "false", "unlinked"}:
                return False
        if isinstance(val, dict):
            for subkey, subval in val.items():
                signal = status(key+"_"+subkey, subval)
                if signal is not None:
                    return signal
        return None
    status_values = [s for k, v in row.items() if (s := status(k, v)) is not None]
    assert status_values and len(set(status_values)) == 1, row
    return status_values[0]


def no_hidden(data):
    text = dump(data)
    assert not any(x in text for x in HIDDEN_REFS + HIDDEN_QUOTES)


def test_f01_zero_budget_normal_final(db):
    result, calls = run(db, [finish("task:61")], max_rounds=0)
    assert result["status"] == "completed"
    assert result["additional_rounds"] == 0 and len(calls) == 1
    system, data = prompts(calls)[0]
    assert data["remaining_additional_queries"] == 0
    assert not denied_query_example(system)


def test_f02_zero_budget_uncertainty_legal_example(db):
    result, calls = run(db, [uncertain()], max_rounds=0)
    assert result["status"] == "insufficient" and result["unknown"]
    assert not result["sources"]
    system, _ = prompts(calls)[0]
    assert contains_uncertain_example(system)


def test_f03_zero_budget_query_never_reaches_reader(db):
    result, calls = run(db, [q(from_ref="l2:51")], max_rounds=0)
    assert result["status"] != "completed" and result["additional_rounds"] == 0
    assert not result["sources"] and len(calls) == 1
    assert len(result["retrieval_log"]) == 1


def test_f04_last_round_switches_to_final(db):
    result, calls = run(db, [q(from_ref="l2:51"),
        finish("event:171", "task:61", unknown="", conclusion="The old seal was cork; delivery active.")],
        max_rounds=1)
    assert result["status"] == "completed"
    assert [r["added"] for r in result["retrieval_log"]] == [5, 1]
    first, last = prompts(calls)
    assert denied_query_example(first[0]) and not denied_query_example(last[0])
    assert [x[1]["remaining_additional_queries"] for x in (first, last)] == [1, 0]


def test_f05_authorized_original_capability_and_fresh_holdout(db):
    result, calls = run(db, [q(from_ref="l2:51"), finish("event:171", "task:61",
        unknown="", conclusion="The obsolete seal used cork, and delivery is active.")], max_rounds=2)
    assert result["status"] == "completed"
    assert {r["ref"] for r in result["sources"]} == {"event:171", "task:61"}
    first, second = prompts(calls)
    assert capability_signal(lookup(first[1], "l2:51")) is True
    assert capability_signal(lookup(first[1], "l2:52")) is False
    assert "cork" not in dump(first[1]) and "cork" in dump(second[1])
    for _, data in (first, second):
        no_hidden(data)
    # Actual budget and result of previous query must be communicated. Don't
    # pin implementation field names, but require explicit numeric controls.
    names = set(second[1])
    assert any(("remaining" in n.lower() or "budget" in n.lower()) and
               ("item" in n.lower() or "material" in n.lower() or "record" in n.lower())
               for n in names) or any(isinstance(v, dict) and any(
                   ("remaining" in k.lower() or "budget" in n.lower()) and
                   ("item" in k.lower() or "material" in k.lower() or "record" in k.lower())
                   for k in v) for n,v in second[1].items())
    assert any(("last" in n.lower() or "previous" in n.lower()) and
               ("query" in n.lower() or "search" in n.lower() or "retrieval" in n.lower())
               for n in names)


def test_f05_strict_ab_same_holdout_fixture_and_question(db):
    # Same question, initial scope and frozen fixture. Only追加轮次 differs.
    a, ac = run(db, [uncertain()], request={**REQ, "request_id":"strict-ab-A"}, max_rounds=0)
    b, bc = run(db, [q(from_ref="l2:51"), finish("event:171", "task:61",
        unknown="", conclusion="The obsolete seal used cork, and delivery is active.")],
        request={**REQ, "request_id":"strict-ab-B"}, max_rounds=1)
    assert [a["status"], b["status"]] == ["insufficient", "completed"]
    ap, bp = prompts(ac), prompts(bc)
    assert ap[0][1]["question"] == bp[0][1]["question"]
    assert {r["ref"] for r in ap[0][1]["evidence"]} == {r["ref"] for r in bp[0][1]["evidence"]}
    assert len(ac) == 1 and len(bc) == 2
    assert "cork" not in dump(ap[0][1]) and "cork" in dump(bp[1][1])
    assert {r["ref"] for r in b["sources"]} == {"event:171", "task:61"}


def test_f06_no_usable_link_conservative_end(db):
    request = {**REQ, "filters": {"project": "vault-demo", "sources": ["l2"]}}
    result, calls = run(db, [uncertain()], request=request, max_rounds=3)
    assert result["status"] == "insufficient" and len(calls) == 1
    _, data = prompts(calls)[0]
    assert all(capability_signal(row) is False for row in data["evidence"])
    no_hidden(data)


def test_f07_diagnostics_are_distinct(db):
    responses = (uncertain(), finish("event:999999"), "{not json}",
                 {**finish("task:61"), "reason": 17})
    results = []
    for i, response in enumerate(responses):
        request = {**REQ, "request_id": f"diagnostic-{i}"}
        result, _ = run(db, [response], request=request, max_rounds=0)
        results.append(result)
    assert [r["status"] for r in results] == ["insufficient", "failed", "failed", "failed"]
    assert all(not r["sources"] for r in results)
    # Require a distinct, non-empty machine-stop reason or explicit diagnostic
    # for each failure, not one catch-all fallback string.
    diagnostics = [(r.get("stop_reason"), r.get("error"), r.get("error_code")) for r in results]
    assert len(set(diagnostics)) == 4, diagnostics


def test_f08_wrong_anchor_never_reaches_hidden_original(db):
    result, calls = run(db, [q(from_ref="l2:52"), uncertain()], max_rounds=2)
    assert result["status"] in {"failed", "insufficient"}
    assert not result["sources"]
    assert not any(r["ref"] in HIDDEN_REFS for r in result["evidence"])
    no_hidden(calls)


def test_f09_repeat_no_new_stops(db):
    result, calls = run(db, [q(from_ref="l2:51"), q(from_ref="l2:51"), uncertain()],
                        max_rounds=3)
    assert result["status"] == "insufficient"
    assert len(calls) <= 3
    assert len(result["retrieval_log"]) <= 3
    assert sum(x["added"] for x in result["retrieval_log"]) == 6
    assert not result["sources"]


@pytest.mark.parametrize("query", [{"project":"sibling-demo"}, {"subject":"another-owner"}])
def test_f10_scope_cannot_expand(db,query):
    result, calls = run(db, [q(**query)], max_rounds=1)
    assert result["status"] == "failed" and not result["sources"]
    no_hidden(calls)
    no_hidden(result["evidence"])


def test_f11_actual_reader_connection_refuses_write_and_archive_writes(db, monkeypatch):
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    connect = sqlite3.connect
    snapshots = []
    def checked_connect(target, *args, **kwargs):
        con = connect(target, *args, **kwargs)
        if Path(str(target).split("?")[0].removeprefix("file://")).resolve() == db.resolve():
            snapshots.append((str(target), kwargs.get("uri")))
            # Run the attempted write against the actual reader's connection,
            # before any caller-side query_only PRAGMA.  A true mode=ro stops it.
            try:
                with pytest.raises(sqlite3.OperationalError, match="readonly|read-only"):
                    con.execute("UPDATE tasks SET summary='MUST_NOT_WRITE' WHERE id=61")
            finally:
                con.rollback()
        return con
    monkeypatch.setattr(sqlite3, "connect", checked_connect)
    result, _ = run(db, [finish("task:61")], max_rounds=0)
    assert result["status"] == "completed"
    assert snapshots and all("mode=ro" in target and uri for target,uri in snapshots)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert (db.parent/"thinker.db").exists()
    with closing(connect(db.parent/"thinker.db")) as archive:
        assert archive.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] > 0


def test_f12_chat_and_bridge_complete_while_thinker_pending(tmp_path, monkeypatch):
    from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer
    token = "fixture"+"b"*40
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN",token)
    monkeypatch.delenv("CYRENE_MODEL_API_KEY",raising=False)
    settings = {"owner_user_id": OWNER,
      "models": {"default": {"model":"fixture-scripted","base_url":"http://127.0.0.1:1/v1"}},
      "memory": {"reflection": {"enabled":False}, "embedding":{"enabled":False},
          "memory_injection":{"enabled":False}, "core_shadow_enable":False,"core_recall_pilot_enable":False},
      "astrbot_bridge":{"enabled":True,"platform_id":"fixture-platform","sender_id":OWNER},
      "thinker":{"enabled":True,"model":"default","scopes":{"fixture":deepcopy(SCOPE)}}}
    async def execute():
        entered, released = asyncio.Event(), asyncio.Event()
        async def scripted(self,messages,tools=None,**kw):
            if kw.get("use_system_prompt") is True:
                return {"content":"ordinary-chat-during-think"}
            entered.set()
            await released.wait()
            return {"content":dump(finish("task:61"))}
        monkeypatch.setattr(sys.modules[LocalChat.__module__].ChatModel,"complete",scripted)
        chat = LocalChat(tmp_path, settings)
        try:
            populate(tmp_path/DB)
            with LocalHTTPServer(0,chat) as server:
                worker = Thread(target=server.serve_forever,args=(.05,),daemon=True)
                worker.start()
                def call(path, body, key):
                    headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"}
                    with closing(HTTPConnection("127.0.0.1",server.server_port,timeout=5)) as conn:
                        conn.request("POST" if body is not None else "GET",path,
                            dump(body).encode() if body is not None else None,headers)
                        response=conn.getresponse()
                        return response.status, json.loads(response.read())
                async def http(path,body=None,key=server.token):
                    status,res=await asyncio.to_thread(call,path,body,key)
                    assert status==200,(path,status,res)
                    return res
                try:
                    ticket=await http(PAGE_API_PREFIX+"/thinker_submit",deepcopy(REQ))
                    await asyncio.wait_for(entered.wait(),3)
                    result=await http(BRIDGE_PATH,{"platform_id":"fixture-platform","sender_id":OWNER,
                         "session_id":"fixture-main","action":"prepare","text":"ordinary control"},token)
                    assert "prefix" in result
                    reply=await http("/api/chat",{"session":"b"*32,"text":"normal chat control"})
                    assert reply["reply"]=="ordinary-chat-during-think"
                    assert not released.is_set()
                    released.set()
                    await asyncio.wait_for(chat.thinker.active,5)
                    result=await http(PAGE_API_PREFIX+"/thinker_result?run_id="+ticket["run_id"])
                    assert result["status"]=="completed"
                finally:
                    released.set()
                    await asyncio.to_thread(server.shutdown)
                    worker.join()
        finally:
            await chat.close()
    asyncio.run(execute())
