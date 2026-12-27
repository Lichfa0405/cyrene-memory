"""R2.1-01 standalone latency probe using exclusively synthetic loopback HTTP.

Run: python tests/r2101_latency_probe.py [--samples 5] [--output receipt.json]
Each invocation owns a temporary database and two loopback HTTP servers.
No production config, network model, external API key or user data is read.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sqlite3
import statistics
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer

OWNER = "latency-probe-owner"
CHAT_MODEL = "latency-chat-stub"
THINK_MODEL = "latency-think-stub"
PREFIX = PAGE_API_PREFIX + "/thinker_"
BRIDGE_IDENTITY = {"platform_id": "latency-fixture", "sender_id": OWNER,
                   "session_id": "latency-probe-session"}
TERMINAL = {"completed", "failed", "insufficient", "review", "interrupted",
            "timed_out", "cancelled"}


class ShapeError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class FixtureProvider(ThreadingHTTPServer):
    """HTTP substitute; a real in-flight request is held by an Event."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ProviderHandler)
        self.entered, self.release = Event(), Event()
        self.background_finished = Event()
        self.timeout_entered, self.timeout_release = Event(), Event()
        self.timeout_finished = Event()
        self.lock = Lock()
        self.calls = []


class ProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        status, branch = 500, "invalid_request"
        started = time.monotonic()
        error = None
        try:
            require(self.path == "/v1/chat/completions", "unexpected provider route")
            length = int(self.headers.get("Content-Length", 0))
            require(0 < length <= 1_500_000, "invalid provider body length")
            payload = json.loads(self.rfile.read(length))
            model = payload["model"]
            messages = payload["messages"]
            require(isinstance(messages, list) and bool(messages), "missing messages")
            require(all(isinstance(row, dict) for row in messages), "invalid messages")
            content = messages[-1]["content"]
            require(isinstance(content, str), "missing prompt")
            if model == THINK_MODEL:
                branch = "background"
                request = json.loads(content)
                require(request["question"] == "Summarize synthetic evidence", "unexpected question")
                require([row["ref"] for row in request["evidence"]] == ["event:1"],
                        "unexpected evidence scope")
                require(not payload.get("tools"), "thinker attempted tool call")
                self.server.entered.set()
                require(self.server.release.wait(25), "background gate expired")
                response = json.dumps({"action": "final", "reason": "Synthetic evidence",
                                       "conclusion": "The fixture is amber.",
                                       "unknown": "None", "refs": ["event:1"]})
            elif model == CHAT_MODEL:
                if "probe-timeout-control" in content:
                    branch = "timeout_control"
                    self.server.timeout_entered.set()
                    require(self.server.timeout_release.wait(10), "timeout gate expired")
                else:
                    branch = "ordinary_chat"
                    require("latency-probe-chat" in content, "unexpected chat prompt")
                response = "latency-fixture-ok"
            else:
                raise ShapeError("unknown synthetic model")
            status = 200
            body = {"id": "probe-id", "model": model,
                    "choices": [{"message": {"role": "assistant", "content": response},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        except (KeyError, ValueError, TypeError, RuntimeError) as exc:
            error = type(exc).__name__
            body = {"error": "fixture model request rejected"}
        try:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError as exc:
            error = type(exc).__name__
        finally:
            with self.server.lock:
                self.server.calls.append(
                    {"kind": branch, "http_status": status, "error_type": error,
                     "latency_ms": round((time.monotonic() - started) * 1000, 3)})
            if branch == "timeout_control":
                self.server.timeout_finished.set()
            elif branch == "background":
                self.server.background_finished.set()


@contextmanager
def serving(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        if thread.is_alive():
            raise RuntimeError("loopback HTTP server shutdown timed out")


def exchange(port, path, body, token, *, label, phase, timeout=5, validate=None):
    """One full HTTP exchange; no sentinel -1, no opaque exception swallowing."""
    started = time.monotonic()
    step = "connect"
    result = {"phase": phase, "request": label, "http_status": None,
              "error_type": None, "error_phase": None, "error_detail": None}
    payload = None
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
            conn.connect()
            step = "send_request"
            headers = {"Content-Type": "application/json"}
            if token is not None:
                headers["Authorization"] = "Bearer " + token
            raw = json.dumps(body).encode() if body is not None else None
            conn.request("POST" if body is not None else "GET", path, raw, headers)
            step = "response_headers"
            response = conn.getresponse()
            result["http_status"] = response.status
            step = "response_body"
            response_bytes = response.read(2_000_001)
            step = "response_json"
            if len(response_bytes) > 2_000_000:
                raise ShapeError("response exceeded probe byte limit")
            payload = json.loads(response_bytes)
            if not isinstance(payload, dict):
                raise ShapeError("JSON object required")
            if response.status != 200:
                step = "http_status"
                if not isinstance(payload.get("error"), str):
                    raise ShapeError("HTTP error response missing error string")
                result.update(error_type="HTTPStatusError", error_phase=step,
                              error_detail=payload["error"])
            elif validate is not None:
                step = "response_shape"
                if not validate(payload):
                    raise ShapeError("unexpected response fields or result")
    except (OSError, HTTPException, ValueError, TypeError, KeyError, RuntimeError) as exc:
        result.update(error_type=type(exc).__name__, error_phase=step,
                      error_detail=str(exc))
    finally:
        result["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
    return result, payload


def settings(port):
    # Only loopback endpoints, no API credentials in settings or receipts.
    return {
        "owner_user_id": OWNER,
        "models": {
            "default": {"model": CHAT_MODEL, "base_url": f"http://127.0.0.1:{port}/v1",
                        "api_key_env": "CYRENE_LATENCY_PROBE_SYNTHETIC_TOKEN"},
            "think": {"model": THINK_MODEL, "base_url": f"http://127.0.0.1:{port}/v1",
                      "api_key_env": "CYRENE_LATENCY_PROBE_SYNTHETIC_TOKEN"},
        },
        "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                   "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                   "core_recall_pilot_enable": False},
        "astrbot_bridge": {"enabled": True, "platform_id": BRIDGE_IDENTITY["platform_id"],
                           "sender_id": OWNER},
        "thinker": {"enabled": True, "model": "think", "timeout_seconds": 30,
                    "retrieval": {"max_rounds": 0},
                    "scopes": {"probe": {"sources": ["event"], "since": 0,
                                         "until": 4102444800,
                                         "projects": {"fixture": ["event:1"]}}},
                    "scheduler": {"enabled": True, "concurrency": 1, "queue_limit": 8,
                                  "lease_seconds": 15, "poll_seconds": .05}},
    }


def summarize(records):
    output = {}
    for phase in ("idle", "background_held"):
        output[phase] = {}
        for kind in ("chat", "bridge_prepare"):
            rows = [row for row in records if row["phase"] == phase and row["request"] == kind]
            values = [row["latency_ms"] for row in rows if row["error_type"] is None]
            output[phase][kind] = {
                "samples": len(rows), "successes": len(values),
                "failures": len(rows) - len(values),
                "median_ms": round(statistics.median(values), 3) if values else None,
                "max_ms": max(values) if values else None,
            }
    return output


async def run(directory, provider, bridge_token, samples, timeout):
    records = []
    app = LocalChat(directory, settings(provider.server_port))
    try:
        require(app.thinker is not None and app.thinker.scheduler is not None,
                "scheduler did not initialize")
        with closing(sqlite3.connect(directory / "cyrene_memory.db")) as conn:
            conn.execute("INSERT INTO event_stream(id,user_id,role,content,created_at) "
                         "VALUES(1,?,'user','Synthetic fixture is amber.',100)", (OWNER,))
            conn.commit()
        with LocalHTTPServer(0, app) as server:
            # Keep application loop alive; serve_forever runs on its own thread.
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
            thread.start()

            async def measure(path, body, token, label, phase, validate, *, limit=timeout):
                row, result = await asyncio.to_thread(exchange, server.server_port, path, body,
                                                      token, label=label, phase=phase,
                                                      timeout=limit, validate=validate)
                records.append(row)
                return row, result

            def ok(row):
                return row["http_status"] == 200 and row["error_type"] is None

            async def pairs(phase):
                for index in range(samples):
                    # Independent browser and AstrBot clients issue the two
                    # actual HTTP requests concurrently, never through mocks.
                    await asyncio.gather(
                        measure("/api/chat", {"session": f"{index+1:032x}",
                                              "text": f"latency-probe-chat-{phase}-{index}"},
                                server.token, "chat", phase,
                                lambda value: value.get("reply") == "latency-fixture-ok"),
                        measure(BRIDGE_PATH, {**BRIDGE_IDENTITY, "action": "prepare",
                                             "text": f"latency bridge {phase} {index}"},
                                bridge_token, "bridge_prepare", phase,
                                lambda value: isinstance(value.get("prefix"), str)
                                and (value.get("direct") is None or isinstance(value["direct"], str))),
                    )

            checks = {}
            outcome = None
            try:
                await pairs("idle")
                checks["idle_before_background"] = not provider.entered.is_set()
                ticket_row, ticket = await measure(
                    PREFIX + "job_submit",
                    {"request_id": "latency-demo", "scope_id": "probe",
                     "question": "Summarize synthetic evidence"},
                    server.token, "job_submit", "setup",
                    lambda value: isinstance(value.get("job_id"), str))
                if ok(ticket_row):
                    checks["provider_received_background"] = await asyncio.to_thread(
                        provider.entered.wait, 8)
                    if checks["provider_received_background"]:
                        await pairs("background_held")
                checks["background_held_through_measurements"] = (
                    provider.entered.is_set() and not provider.release.is_set()
                    and not provider.background_finished.is_set())
                provider.release.set()
                if ok(ticket_row):
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        row, detail = await measure(PREFIX + "job_detail?job_id=" + ticket["job_id"],
                                                    None, server.token, "job_detail", "finish",
                                                    lambda value: isinstance(value.get("status"), str))
                        if not ok(row):
                            break
                        if detail["status"] in TERMINAL:
                            checks["background_completed"] = detail["status"] == "completed"
                            result = detail.get("result") or {}
                            outcome = {"status": detail["status"], "error_code": result.get("error_code"),
                                       "error": result.get("error"), "http_status": row["http_status"]}
                            break
                        await asyncio.sleep(.05)  # bounded polling, not a test synchronization delay

                negative, _ = await measure("/api/chat", {"session": "bad-fixture-id",
                                                           "text": "latency-probe-chat-control"},
                                             server.token, "invalid_session", "negative_control", None)
                checks["http_error_observed"] = (negative["http_status"] == 400 and
                                                  negative["error_type"] == "HTTPStatusError")
                # Force a client timeout on the real application -> provider hop.
                control = asyncio.create_task(measure(
                    "/api/chat", {"session": f"{999:032x}", "text": "probe-timeout-control"},
                    server.token, "held_chat", "negative_control", None, limit=1))
                checks["timeout_provider_entered"] = await asyncio.to_thread(provider.timeout_entered.wait, 3)
                try:
                    negative_timeout, _ = await control
                    checks["timeout_observed"] = (
                        negative_timeout["http_status"] is None
                        and negative_timeout["error_type"] == "TimeoutError"
                        and negative_timeout["error_phase"] == "response_headers")
                finally:
                    provider.timeout_release.set()
                checks["timeout_provider_released"] = await asyncio.to_thread(
                    provider.timeout_finished.wait, 3)
                try:
                    async with asyncio.timeout(3):
                        async with app.chat_lock:
                            checks["timed_out_chat_drained"] = True
                except TimeoutError:
                    checks["timed_out_chat_drained"] = False
            finally:
                provider.release.set()
                provider.timeout_release.set()
                await asyncio.to_thread(server.shutdown)
                await asyncio.to_thread(thread.join, 3)
                require(not thread.is_alive(), "application HTTP server shutdown timed out")
            summary = summarize(records)
            checks["all_latency_samples_successful"] = all(
                row["successes"] == samples for phases in summary.values()
                for row in phases.values()
            )
            with provider.lock:
                model_calls = list(provider.calls)
            checks["actual_provider_calls"] = (
                sum(call["kind"] == "background" for call in model_calls) == 1
                and sum(call["kind"] == "ordinary_chat" for call in model_calls) == 2 * samples
                and sum(call["kind"] == "timeout_control" for call in model_calls) == 1
                and all(call["http_status"] == 200 for call in model_calls))
            return {"passed": all(checks.values()) and checks.get("background_completed", False),
                    "checks": checks, "samples_per_phase_per_endpoint": samples,
                    "requests": records, "latency_summary_ms": summary,
                    "background_outcome": outcome,
                    "local_model_requests": model_calls, "paid_api_calls": 0,
                    "scope": "synthetic loopback only"}
    finally:
        await app.close()


def run_probe(samples=3, timeout=5):
    if not 1 <= samples <= 10 or not 1 <= timeout <= 5:
        raise ValueError("samples must be 1..10, timeout 1..5 seconds")
    bridge_token = secrets.token_hex(32)
    # Clear any inherited proxies or credential configuration; the probe
    # explicitly constructs both loopback endpoints and never follows redirects.
    environment = {name: value for name, value in os.environ.items()
                   if "proxy" not in name.lower()}
    environment.update({"NO_PROXY": "127.0.0.1,localhost",
                        "CYRENE_ASTRBOT_BRIDGE_TOKEN": bridge_token,
                        "CYRENE_LATENCY_PROBE_SYNTHETIC_TOKEN": "synthetic-only"})
    with patch.dict(os.environ, environment, clear=True), TemporaryDirectory(
            prefix="cyrene-j04-latency-") as directory, FixtureProvider() as provider:
        with serving(provider):
            return asyncio.run(run(Path(directory), provider, bridge_token, samples, timeout))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3, choices=range(1, 11))
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    receipt = run_probe(args.samples, args.timeout)
    raw = json.dumps(receipt, indent=2, ensure_ascii=False)
    if args.output is not None:
        args.output.write_text(raw + "\n", encoding="utf-8")
    print(raw)
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
