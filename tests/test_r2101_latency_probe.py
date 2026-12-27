"""Independent local HTTP latency diagnostic smoke, no external endpoint."""
from r2101_latency_probe import run_probe


def test_live_chat_bridge_latency_and_classified_errors():
    result = run_probe(samples=1)
    assert result["passed"], result
    assert result["paid_api_calls"] == 0
    assert result["background_outcome"]["status"] == "completed"
    assert result["checks"]["background_held_through_measurements"]
    assert result["checks"]["timed_out_chat_drained"]
    for phase in ("idle", "background_held"):
        for kind in ("chat", "bridge_prepare"):
            stats = result["latency_summary_ms"][phase][kind]
            assert stats["samples"] == stats["successes"] == 1
            assert stats["failures"] == 0
    rows = result["requests"]
    assert all(row["latency_ms"] >= 0 for row in rows)
    successes = [row for row in rows if row["phase"] in ("idle", "background_held")]
    assert len(successes) == 4
    assert all(row["http_status"] == 200 and row["error_type"] is None for row in successes)
    controls = {row["request"]: row for row in rows if row["phase"] == "negative_control"}
    assert controls["invalid_session"]["http_status"] == 400
    assert controls["invalid_session"]["error_type"] == "HTTPStatusError"
    assert isinstance(controls["invalid_session"]["error_detail"], str)
    assert controls["held_chat"]["http_status"] is None
    assert controls["held_chat"]["error_type"] == "TimeoutError"
    assert controls["held_chat"]["error_phase"] == "response_headers"
    assert controls["held_chat"]["latency_ms"] >= 0
    assert len(result["local_model_requests"]) == 4  # two chat, one background, one timeout
