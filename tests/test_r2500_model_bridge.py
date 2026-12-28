"""R2.4 host-model bridge; every credential and transport is synthetic."""
import asyncio
import importlib
import io
import json
import sys
from http.client import HTTPResponse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import standalone

PACKAGE = standalone.__package__
bridge = importlib.import_module(f"{PACKAGE}.r24_model_bridge")
ports = importlib.import_module(f"{PACKAGE}.demiurge_r24.model_port")
transport = importlib.import_module(f"{PACKAGE}.demiurge_r24.model_port.client")
inference = importlib.import_module(f"{PACKAGE}.demiurge_r24.thinker.inference")

PROFILE = {
    "enabled": True,
    "alias": "review",
    "provider": "deepseek",
    "model": "deepseek-flash",
    "key_env": "CYRENE_MODEL_DEEPSEEK_KEY",
    "request_timeout_seconds": 20,
}
OVERRIDE = {
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "api_key_env": PROFILE["key_env"],
}
TOKEN = "SYNTHETIC-NOT-A-KEY"
MESSAGES = [{"role": "user", "content": "synthetic"}]


class Local:
    local = True
    model = "deepseek-flash"

    async def complete(self, *_args, **_kwargs):
        return {"content": "local fixture reply"}


class Wire:
    def __init__(self):
        self.calls = []
        self.connected = 0
        self.sock = self
        self.status = 200
        self.connect_hook = None

    def __call__(self, host, timeout):
        assert host == "api.deepseek.com" and timeout > 0
        self.connected += 1
        return self

    def connect(self):
        if self.connect_hook:
            self.connect_hook()

    def settimeout(self, timeout):
        assert timeout > 0

    def request(self, method, path, body, headers):
        assert (method, path) == ("POST", "/v1/chat/completions")
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        payload = json.loads(body)
        assert payload == {"messages": MESSAGES, "model": "deepseek-flash", "stream": False}
        self.calls.append(payload)

    def makefile(self, _mode):
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"},
                                       "finish_reason": "stop"}]}).encode()
        return io.BytesIO((f"HTTP/1.1 {self.status} synthetic\r\nContent-Length: {len(body)}"
                           "\r\nLocation: https://invalid.example/\r\n\r\n").encode() + body)

    def getresponse(self):
        response = HTTPResponse(self)
        response.begin()
        return response

    def close(self):
        pass


@pytest.fixture(autouse=True)
def wire(monkeypatch):
    wire = Wire()
    monkeypatch.setattr(transport, "HTTPSConnection", wire)
    monkeypatch.delenv(PROFILE["key_env"], raising=False)
    return wire


def test_no_network_no_key_read(wire):
    class Forbidden:
        def get(self, _):
            pytest.fail("disabled mode reads secret")

    with pytest.raises(ports.ConfigError):
        bridge.prepare_r24_models({}, PROFILE, secrets=Forbidden())
    assert wire.connected == 0


@pytest.mark.parametrize("change", [
    {"enabled": False}, {"enabled": 1}, {"alias": "other/route"},
    {"provider": "arbitrary"}, {"model": "other"},
    {"key_env": "USER_SECRET"}, {"request_timeout_seconds": True},
    {"request_timeout_seconds": 121}, {"endpoint": "http://127.0.0.1"},
    {"token": TOKEN}, {"unknown": True},
])
def test_reject_profile(wire, change):
    with pytest.raises(ports.ConfigError) as caught:
        bridge.prepare_r24_models({}, {**PROFILE, **change}, test_models={"review": Local()})
    assert TOKEN not in str(caught.value)
    assert wire.connected == 0


@pytest.mark.parametrize("options", [
    {"fallback_model": "backup"}, {"fallback_model": None},
    {"model": "wrong"}, {"request_timeout_seconds": 21},
    {"request_timeout_seconds": 20.0}, {"models": None},
    {"models": {"wrong": OVERRIDE}},
    {"models": {"review": OVERRIDE, "extra": OVERRIDE}},
    {"models": {"review": {**OVERRIDE, "base_url": "https://invalid.example/v1"}}},
    {"models": {"review": {**OVERRIDE, "base_url": "https://api.deepseek.com/v1?x=1"}}},
    {"models": {"review": {**OVERRIDE, "model": "deepseek-pro"}}},
    {"models": {"review": {**OVERRIDE, "api_key_env": "OTHER_KEY"}}},
    {"models": {"review": {**OVERRIDE, "token": TOKEN}}},
])
def test_reject_mismatching_override(wire, options):
    with pytest.raises(ports.ConfigError) as caught:
        bridge.prepare_r24_models(options, PROFILE, test_models={"review": Local()})
    assert TOKEN not in str(caught.value)
    assert wire.connected == 0


@pytest.mark.parametrize("kwargs", [
    {"allow_network": 1}, {"allow_network": "true"},
    {"test_models": {}}, {"test_models": {"review": object()}},
    {"test_models": {"review": Local(), "other": Local()}},
    {"test_models": {"other": Local()}},
    {"test_models": {"review": Local()}, "allow_network": True},
    {"test_models": {"review": Local()}, "secrets": {}},
])
def test_bad_permission_or_injection(wire, kwargs):
    with pytest.raises(ports.ConfigError):
        bridge.prepare_r24_models({}, PROFILE, **kwargs)
    assert wire.connected == 0


@pytest.mark.parametrize("base_url", [OVERRIDE["base_url"], OVERRIDE["base_url"] + "/"])
def test_matching_override_rebound_without_factory(wire, base_url):
    options = {"enabled": True, "model": "review",
               "models": {"review": {**OVERRIDE, "base_url": base_url}}}
    original = json.dumps(options)
    opts, clients = bridge.prepare_r24_models(
        options, PROFILE, test_models={"review": Local()})
    assert json.dumps(options) == original
    assert "models" not in opts and opts["request_timeout_seconds"] == 20
    resolved, _rates = inference.clients(opts, clients, None)
    assert len(resolved) == 1
    assert asyncio.run(resolved[0][1].complete(MESSAGES)) == {"content": "local fixture reply"}
    assert wire.connected == 0


def test_network_requires_valid_secret_and_explicit_grant(wire):
    with pytest.raises(ports.ConfigError):
        bridge.prepare_r24_models({}, PROFILE, allow_network=True)
    assert wire.connected == 0


def test_canonical_network_binding_and_guard(wire, monkeypatch):
    monkeypatch.setenv(PROFILE["key_env"], TOKEN)
    settings, models = bridge.prepare_r24_models(
        {"models": {"review": OVERRIDE}}, PROFILE, allow_network=True)
    assert wire.connected == 0
    assert set(models) == {"review"}
    clients, _rates = inference.clients(settings, models, None)
    client = clients[0][1]
    assert type(client) is transport._Client
    assert type(client)._supports_job_send_guard is True
    client._job_send_guard = lambda: False
    with pytest.raises(ports.ModelFailure, match="job_send_denied"):
        asyncio.run(client.complete(MESSAGES))
    assert wire.connected == 1 and not wire.calls
    client._job_send_guard = lambda: True
    assert asyncio.run(client.complete(MESSAGES))["content"] == "ok"
    assert wire.connected == 2 and len(wire.calls) == 1


def test_canonical_does_not_fallback_on_http_failure(wire, monkeypatch):
    monkeypatch.setenv(PROFILE["key_env"], TOKEN)
    settings, models = bridge.prepare_r24_models({}, PROFILE, allow_network=True)
    clients, rates = inference.clients(settings, models, None)
    wire.status = 503
    attempts = []
    with pytest.raises(ports.ModelFailure, match="http_error"):
        asyncio.run(inference.invoke(clients, rates, MESSAGES, attempts, False, float("inf")))
    assert wire.connected == len(wire.calls) == len(attempts) == 1
    assert TOKEN not in str(attempts)
