"""Narrow transport adapter for Thinker. No tools, redirects, retries or backup."""
import asyncio
import json
import time
from collections.abc import Mapping
from http.client import HTTPSConnection
from threading import Event

from .config import ENDPOINT, ConfigError, Profile, unique

_MAX_BYTES = 1 << 20


class ModelFailure(RuntimeError):
    """Closed diagnostics vocabulary suitable for the Thinker attempt record."""

    def __init__(self, code, *, unknown=False, status=None):
        super().__init__(code)
        self.info = {"error_code": code, "outcome_unknown": unknown}
        if status is not None:
            self.info["http_status"] = status


class _Message(dict):
    info: dict


def _usage(raw):
    if not isinstance(raw, dict):
        return None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens",
            "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
    fields = {k: raw[k] for k in keys if k in raw}
    if any(type(v) is not int or not 0 <= v < 2**60 for v in fields.values()):
        return None
    prompt, output, total, hit, miss = (fields.get(k) for k in keys)
    # When prompt is absent, known cache parts still constrain total.
    # Do not put inferred fields into the provider's usage record.
    if prompt is None and total is not None:
        minimum = sum(v for v in (hit, miss, output) if v is not None)
        if minimum > total or (None not in (hit, miss, output) and minimum != total):
            return None
    if prompt is not None:
        if output is not None and total is not None and prompt + output != total:
            return None
        if hit is not None and miss is not None and hit + miss != prompt:
            return None
        if any(v is not None and v > prompt for v in (hit, miss)):
            return None
    if total is not None and any(v is not None and v > total for v in (prompt, output)):
        return None
    return fields or None


def _decode(raw):
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        choices = obj["choices"]
        if not isinstance(choices, list) or len(choices) != 1 or "error" in obj:
            raise ValueError
        choice = choices[0]
        msg = choice["message"]
        finish = choice["finish_reason"]
        content = msg["content"]
        if (msg.get("role") != "assistant" or msg.get("tool_calls") or msg.get("function_call")
                or not isinstance(content, str) or not content.strip()
                or finish not in ("stop", "length", "content_filter")):
            raise ValueError
        content.encode("utf-8")
        reply = _Message(content=content)
        reply.info = {"finish_reason": finish, "usage": _usage(obj.get("usage")),
                      "http_status": 200}
        return reply
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        pass
    raise ModelFailure("invalid_response", unknown=True, status=200)


def _request(model, messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError("invalid messages")
    for item in messages:
        if (not isinstance(item, dict) or set(item) != {"role", "content"}
                or item["role"] not in ("system", "user", "assistant")
                or not isinstance(item["content"], str)):
            raise ValueError("invalid messages")
    payload = json.dumps({"model": model, "messages": messages, "stream": False},
                         ensure_ascii=False).encode()
    if len(payload) > _MAX_BYTES:
        raise ValueError("request too large")
    return payload


class _Client:
    endpoint = ENDPOINT
    local = False
    diagnostics = True
    _supports_job_send_guard = True
    _job_send_guard = None

    def __init__(self, profile, token):
        self.model = profile.model
        self.token = token
        self.request_timeout = profile.request_timeout_seconds
        self._limit = self.request_timeout

    def _send(self, payload, deadline, stopped):
        conn = None
        submitted = False
        checking_guard = False
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stopped.is_set():
                raise ModelFailure("expired_before_send")
            conn = HTTPSConnection("api.deepseek.com", timeout=remaining)
            conn.connect()
            remaining = deadline - time.monotonic()
            if stopped.is_set() or remaining <= 0:
                raise ModelFailure("expired_before_send")
            conn.sock.settimeout(remaining)
            # Socket setup may have yielded to a cancellation or deadline.
            if stopped.is_set() or time.monotonic() >= deadline:
                raise ModelFailure("expired_before_send")
            if self._job_send_guard is not None:
                checking_guard = True
                allowed = self._job_send_guard()
                checking_guard = False
                if allowed is not True:
                    raise ModelFailure("job_send_denied")
                if stopped.is_set() or time.monotonic() >= deadline:
                    raise ModelFailure("expired_before_send")
            submitted = True
            conn.request("POST", "/v1/chat/completions", body=payload, headers={
                "Content-Type": "application/json", "Authorization": "Bearer " + self.token,
            })
            response = conn.getresponse()
            status = response.status
            if status != 200:
                raise ModelFailure("http_error", status=status,
                                   unknown=status not in (400, 401, 403, 404, 429))
            body = response.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES or response.length:
                raise ModelFailure("invalid_size", unknown=True, status=status)
            reply = _decode(body)
            if self.token in reply["content"]:
                raise ModelFailure("credential_echo", unknown=True, status=status)
            return reply
        except ModelFailure:
            raise
        except Exception:
            if checking_guard:
                # The scheduler must see durable store failures directly.
                raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
        raise ModelFailure("transport_failure", unknown=submitted)

    async def complete(self, messages, tools=None, *, use_system_prompt=False):
        if tools is not None or use_system_prompt is not False:
            raise ValueError("unsupported request controls")
        payload = _request(self.model, messages)
        timeout = min(self.request_timeout, self._limit)
        deadline = time.monotonic() + timeout
        stopped = Event()
        try:
            reply = await asyncio.wait_for(
                asyncio.to_thread(self._send, payload, deadline, stopped), timeout)
            if time.monotonic() <= deadline:
                return reply
        except TimeoutError:
            pass
        finally:
            stopped.set()
        raise ModelFailure("deadline_exceeded", unknown=True)


def bind(profile: Profile, secrets: Mapping[str, str], *, allow_network: bool = False) -> tuple:
    """Return a Thinker settings fragment and its matching one-client mapping.

    Only a trusted host may call this function. It grants no evidence access.
    """
    if type(profile) is not Profile or profile.enabled is not True or allow_network is not True:
        raise ConfigError("network model disabled")
    token = secrets.get(profile.key_env)
    if (not isinstance(token, str) or not token.isascii() or not token.isprintable()
            or not 1 <= len(token) <= 512 or " " in token):
        raise ConfigError("missing or invalid credential")
    return ({"model": profile.alias, "request_timeout_seconds": profile.request_timeout_seconds},
            {profile.alias: _Client(profile, token)})
