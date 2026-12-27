"""Standalone supplemental synthetic vector-enabled legacy runner probe."""
import tempfile, pathlib, types
import test_r2202_legacy_runner as t
with tempfile.TemporaryDirectory() as d:
    runner,claim,calls=t.make_run(pathlib.Path(d))
    async def emb(_:str):return [1.0,0.0,0.0]
    runner.embedder=types.SimpleNamespace(enabled=True,get_embedding=emb)
    t.run(runner,claim)
    with runner.storage._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM embeddings WHERE record_type='l2'").fetchone()[0]==1
        assert db.execute("SELECT COUNT(*) FROM l2_events").fetchone()[0]==1
    assert t.flags(runner)==[1,1]
    receipt=runner.reflection_authority.lookup_receipt(t.OWNER,"demo")
    assert receipt["effects"][-1]["kind"]=="l2_append"
    runner.storage.append_chat_turn(t.OWNER,"synthetic-session","a new synthetic turn")
    selected=runner.reflection_authority.select_legacy(t.OWNER)
    claim2=runner.reflection_authority.claim(t.OWNER,"legacy",1,"demo2",selected["raw_ids"],expected_manifest=selected["manifest"])
    t.run(runner,claim2)
    with runner.storage._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM embeddings WHERE record_type='l2'").fetchone()[0]==1
        assert db.execute("SELECT COUNT(*) FROM l2_events").fetchone()[0]==1
        assert db.execute("SELECT use_count FROM l2_events").fetchone()[0]==1
    assert runner.reflection_authority.lookup_receipt(t.OWNER,"demo2")["effects"][-1]["kind"]=="l2_merge"
    print("PASS actual legacy with local vector stub: transactional embedding insert, next L2 dedup merge, one vector/fact, exact receipt, all raw marked")
