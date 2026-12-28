"""Per-job model selection, isolated from ordinary chat settings."""

import copy
import time

from .metrics import estimate, validate_rates


def clients(settings, models, factory):
    overrides = settings.get("models", {})
    if not isinstance(overrides, dict) or set(overrides).intersection(models):
        raise ValueError("思考专用模型需使用独立别名")
    aliases = [settings["model"]]
    if "fallback_model" in settings:
        aliases.append(settings["fallback_model"])
    timeout = settings.get("request_timeout_seconds", 60)
    if type(timeout) not in (int, float) or not 0 < timeout <= 120 or len(set(aliases)) != len(aliases):
        raise ValueError
    rates = settings.get("rates_per_million", {})
    validate_rates(rates)
    result = []
    for alias in aliases:
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError
        if alias in overrides:
            cfg = overrides[alias]
            if set(cfg) != {"base_url", "model", "api_key_env"}:
                raise ValueError
            if not all(isinstance(v, str) and v.strip() for v in cfg.values()):
                raise ValueError
            client = factory(alias, cfg)
        else:
            client = copy.copy(models[alias])
        client.diagnostics = True
        client.request_timeout = timeout
        result.append((alias, client))
    return result, rates


def validate_prompt(value):
    if not isinstance(value, str) or len(value) > 2000 or chr(0) in value:
        raise ValueError("提示词无效")
    return value.strip()


async def invoke(clients, rates, payload, attempts, probe, deadline, *, should_stop=None, start_index=0, before_dispatch=None, dispatch_blocked=None):
    # Probe only the selected primary. Never send evidence to an implicit backup.
    for index in range(start_index, len(clients)):
        alias, model = clients[index]
        if time.monotonic() >= deadline or (should_stop is not None and should_stop()):
            raise TimeoutError("model dispatch stopped")
        started = time.monotonic()
        current = {"alias": alias, "model": model.model, "fallback": bool(index)}
        if getattr(model, "local", True) is False and not model.token.strip():
            current["missing_key"] = True
            attempts.append(current)
            raise ValueError("missing key")
        if before_dispatch is not None:
            # Commit the may-send marker *before* every transport invocation,
            # including fallback. Failed lease/cancel/DB fencing never sends.
            import asyncio
            if not await asyncio.to_thread(before_dispatch, alias):
                raise RuntimeError("job dispatch denied")
            if (time.monotonic() >= deadline or (should_stop is not None and should_stop())
                    or (dispatch_blocked is not None and dispatch_blocked())):
                raise TimeoutError("model dispatch stopped")
        attempts.append(current)
        try:
            message = await model.complete(payload, tools=None, use_system_prompt=False)
        except Exception as exc:
            info = getattr(exc, "info", {})
            current.update(info)
            code = info.get("http_status")
            current["failed"] = True
            if (probe or index or len(clients) == 1 or time.monotonic() >= deadline
                    or (should_stop is not None and should_stop())
                    or code not in (429, 500, 502, 503, 504)):
                raise
            continue
        finally:
            current["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        current.update(getattr(message, "info", {}))
        current["estimated_cost"] = estimate(current.get("usage"), rates.get(alias))
        return message
