#!/usr/bin/env python3
"""Frozen legacy-runner reproduction. Synthetic data; actual code from a supplied checkout.

This script asserts the observed OLD failures (not desired new behavior). No real data,
network or real LLM. A fresh temporary DB per case, helper subprocess for abrupt exit.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import types

BASELINE = "ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6"
OWNER = "synthetic-owner"
SYNTHETIC = ["First synthetic text: prefers green.", "Second synthetic text: likes tea."]
REPLY = {"l0": [], "l2": [
    {"content": "Synthetic lived experience one.", "sentiment":"neutral", "importance":0.7},
    {"content": "Synthetic lived experience two.", "sentiment":"neutral", "importance":0.6},
]}
LOG = []


def require(ok, label):
    if not ok:
        raise AssertionError(label)


def load(repo):
    pin = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    require(pin == BASELINE, f"source mismatch: {pin}")
    sys.path.insert(0, str(repo / "tests" / "acceptance"))
    import stage3_acceptance as helpers
    require(helpers.REPO_ROOT == repo, "test helper wrong root")
    helpers.install_astrbot_stubs()
    mod = helpers.load_plugin_module()
    class Capture:
        def __getattr__(self, name):
            return lambda msg, *a, **k: LOG.append(f"{name}: {msg}")
    mod.logger = Capture()
    return mod


def make_runner(mod, storage, reply, mutate=None, crash=False):
    # Actual _run_reflection method; only provider transport, async embedding
    # and logging replaced. Real CyreneStorage persists the facts and flags.
    async def fake_llm(prompt, primary, fallback, max_retries):
        require("First synthetic text" in prompt, "fixture not in prompt")
        if mutate:
            mutate()
        return reply
    runner = types.SimpleNamespace(storage=storage, _call_llm_with_retry=fake_llm,
                                   _spawn_l2_embed=lambda *a: None,
                                   _spawn_l1_embed=lambda *a: None)
    if crash:
        append = storage.append_l2
        def append_then_crash(*a, **kw):
            append(*a, **kw)
            # Durably committed by original append_l2; process exits before mark.
            os._exit(73)
        storage.append_l2 = append_then_crash
    return runner


def run(mod, storage, raw, batch, reply, mutate=None, crash=False):
    runner = make_runner(mod, storage, reply, mutate, crash)
    asyncio.run(mod.CyreneMemoryPlugin._run_reflection(runner, OWNER, raw, {}, batch))


def populate(storage):
    for text in SYNTHETIC:
        storage.append_raw_log(OWNER, "user", text)
    raw = storage.get_unreflected_l1(OWNER)
    require(len(raw) == 2, "raw fixture")
    return raw


def claim(storage, raw):
    b, state = storage.claim_reflection(OWNER, raw)
    require(state == "claimed" and b, "expected claim")
    return b


def snapshot(storage):
    conn = storage._conn()
    try:
        return {
            "raw": [tuple(r) for r in conn.execute("SELECT id,content,is_reflected FROM raw_logs ORDER BY id")],
            "batch": [tuple(r) for r in conn.execute("SELECT raw_ids,state,error FROM reflection_batches ORDER BY raw_ids")],
            "l2": [r[0] for r in conn.execute("SELECT content FROM l2_events ORDER BY id")],
            "l0_count": conn.execute("SELECT count(*) FROM l0_profile").fetchone()[0],
        }
    finally:
        conn.close()


def result(name, observed):
    print(json.dumps({"case":name, **observed}, ensure_ascii=False, sort_keys=True), flush=True)


def simple_case(mod, path, name, reply, expected_mark, expected_state):
    storage = mod.CyreneStorage(str(path))
    raw = populate(storage)
    batch = claim(storage, raw)
    LOG.clear()
    run(mod, storage, raw, batch, reply)
    state = snapshot(storage)
    require([r[2] for r in state["raw"]] == [expected_mark]*2, name)
    require(state["batch"][0][1] == expected_state, name)
    require(state["l2"] == [] and state["l0_count"] == 0, name)
    result(name, {"response":reply, "db":state, "logs":LOG[:]})


def input_substitution(mod, path):
    storage = mod.CyreneStorage(str(path))
    raw = populate(storage)
    batch = claim(storage, raw)
    LOG.clear()
    def substitute():
        conn = storage._conn()
        try:
            conn.execute("UPDATE raw_logs SET content=? WHERE id=?",
                         ("Replacement after read: explicitly rejects green.", raw[0]["id"]))
            conn.commit()
        finally:
            conn.close()
    reply = json.dumps({"l0": [{"category":"preference","key":"color","value":"green"}], "l2":[]})
    run(mod, storage, raw, batch, reply, mutate=substitute)
    state = snapshot(storage)
    facts = [r["value"] for r in storage.get_l0(OWNER)]
    require(state["raw"][0][1].startswith("Replacement") and state["raw"][0][2]==1, "replacement consumed")
    require(state["batch"][0][1]=="committed" and facts==["green"], "stale L0 written")
    result("F_INPUT_REPLACED_DURING_MODEL", {"db":state, "facts":facts, "logs":LOG[:]})


def crash_worker(mod, path):
    storage = mod.CyreneStorage(str(path))
    raw = populate(storage)
    batch = claim(storage, raw)
    run(mod, storage, raw, batch, json.dumps(REPLY), crash=True)
    raise AssertionError("worker failed to crash")


def partial_restart(mod, repo, path):
    worker = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                             "--repo", str(repo), "--crash-worker", str(path)],
                            capture_output=True, text=True)
    require(worker.returncode == 73, f"crash code {worker.returncode}: {worker.stderr}")
    storage = mod.CyreneStorage(str(path))
    first = snapshot(storage)
    require(first["l2"] == [REPLY["l2"][0]["content"]], "first fact committed")
    require(first["batch"][0][1] == "pending", "old batch pending")
    require([r[2] for r in first["raw"]] == [0,0], "unconsumed raw")
    # Explicit deterministic lease-age injection; no fixed wait.
    conn = storage._conn()
    try:
        conn.execute("UPDATE reflection_batches SET updated_at=?", (time.time()-storage.REFLECTION_STALE_SECONDS-1,))
        conn.commit()
    finally:
        conn.close()
    raw = storage.get_unreflected_l1(OWNER)
    batch = claim(storage, raw)
    LOG.clear()
    run(mod, storage, raw, batch, json.dumps(REPLY))
    after = snapshot(storage)
    require(after["l2"] == [REPLY["l2"][0]["content"], REPLY["l2"][0]["content"], REPLY["l2"][1]["content"]],
            "duplicated durable effect")
    require([r[2] for r in after["raw"]] == [1,1] and after["batch"][0][1] == "committed", "final commit")
    result("F_PARTIAL_WRITE_PROCESS_EXIT_RESTART", {"worker_exit":worker.returncode,
           "before_lease_age_injection":first, "after_replay":after,
           "lease_age_injected":True, "logs":LOG[:]})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--crash-worker", type=Path)
    args = ap.parse_args()
    repo = args.repo.resolve()
    mod = load(repo)
    if args.crash_worker:
        crash_worker(mod, args.crash_worker)
        return
    with TemporaryDirectory(prefix="r2200-runner-") as tmp:
        d = Path(tmp)
        # All database targets explicit and inside synthetic temp directories.
        simple_case(mod, d/"invalid.db", "F_INVALID_NONEMPTY", "NOT JSON, no data extracted", 1, "committed")
        simple_case(mod, d/"wrong-schema.db", "F_WRONG_SCHEMA_OBJECT", '{"unrelated":[]}', 1, "committed")
        simple_case(mod, d/"malformed.db", "C_INVALID_BRACES", "{broken}", 0, "pending")
        simple_case(mod, d/"valid.db", "C_VALID_EMPTY", '{"l0":[],"l2":[]}', 1, "committed")
        simple_case(mod, d/"empty.db", "C_EMPTY_TRANSPORT", "", 0, "pending")
        input_substitution(mod, d/"substitute.db")
        partial_restart(mod, repo, d/"crash.db")
    print("FROZEN 4 failures reproduced; 3 controls matched; no real model invoked.")


if __name__ == "__main__":
    main()
