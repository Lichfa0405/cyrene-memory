"""Small allowlist for provider metadata. Never persist raw response bodies."""

import math
import re
from decimal import Decimal


def identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:-]{1,128}", value):
        return value
    return None


def counts(raw, depth=0):
    if not isinstance(raw, dict):
        return None
    result = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z_]{1,64}", key):
            continue
        if key.endswith("_tokens") and type(value) is int and 0 <= value < 2**60:
            result[key] = value
        elif not depth and key.endswith("_tokens_details"):
            nested = counts(value, 1)
            if nested:
                result[key] = nested
    return result or None


def validate_rates(rates):
    if not isinstance(rates, dict):
        raise ValueError
    for rate in rates.values():
        if not isinstance(rate, dict) or not isinstance(rate.get("currency"), str) or not re.fullmatch("[A-Z]{3}", rate["currency"]):
            raise ValueError
        keys = set(rate) - {"currency"}
        if keys not in ({"input", "output"}, {"hit", "miss", "output"}):
            raise ValueError
        if any(type(rate[k]) not in (float, int) or not math.isfinite(rate[k])
               or not 0 <= rate[k] <= 1e9 for k in keys):
            raise ValueError


def estimate(usage, rate):
    if not usage or not rate:
        return None
    terms = {"output": "completion_tokens"}
    if "input" in rate:
        terms["input"] = "prompt_tokens"
    else:
        terms.update(hit="prompt_cache_hit_tokens", miss="prompt_cache_miss_tokens")
    if any(key not in usage for key in terms.values()):
        return None
    cost = sum(Decimal(str(rate[k])) * usage[field] for k, field in terms.items())
    return {"currency": rate["currency"], "amount": format(cost / 1000000, "f")}
