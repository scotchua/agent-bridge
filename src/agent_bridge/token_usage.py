"""Provider-reported token usage, retained as metadata only."""

from __future__ import annotations

from typing import Any


def _value(mapping: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


def claude_model_usage(model_usage: Any) -> dict[str, Any]:
    """Normalize Claude's ``modelUsage`` map without inventing missing values."""
    if not isinstance(model_usage, dict) or not model_usage:
        return {"usage_present": False, "usage": None}
    models: list[dict[str, Any]] = []
    for model in sorted(model_usage):
        reported = model_usage[model]
        reported = reported if isinstance(reported, dict) else {}
        usage = {
            "input": _value(reported, "inputTokens"),
            "output": _value(reported, "outputTokens"),
            "cache_creation": _value(reported, "cacheCreationInputTokens"),
            "cache_read": _value(reported, "cacheReadInputTokens"),
            "cost_usd": _value(reported, "costUSD"),
            # These field names are speculative and were absent from observed
            # Claude Code 2.1.x envelopes. A labeled subset is never a total
            # component.
            "thinking_subset_of_output": _value(
                reported, "thinkingTokens", "reasoningTokens",
                "thinking_tokens", "reasoning_tokens"),
        }
        # Claude total = input + cache_creation + cache_read + output.
        # Thinking is already inside output and must never be added again.
        total_parts = (usage["input"], usage["cache_creation"],
                       usage["cache_read"], usage["output"])
        usage["total_reported"] = (
            sum(total_parts) if all(isinstance(value, (int, float)) for value in total_parts)
            else None
        )
        models.append({"model": model, "usage": usage})
    return {"usage_present": True, "usage": {"models": models}}


def codex_turn_usage(events: list[dict[str, Any]], *, cli_version: str | None,
                     resumed: bool) -> dict[str, Any]:
    """Record each completed Codex turn exactly as its event reported it."""
    turns: list[dict[str, Any]] = []
    for event_index, event in enumerate(events):
        if event.get("type") != "turn.completed":
            continue
        reported = event.get("usage")
        if not isinstance(reported, dict):
            turns.append({"event_index": event_index, "cli_version": cli_version,
                          "resumed": resumed,
                          "usage_present": False, "usage": None})
            continue
        usage = {
            "input_tokens": _value(reported, "input_tokens"),
            "cached_input_tokens": _value(reported, "cached_input_tokens"),
            "cache_write_input_tokens": _value(reported, "cache_write_input_tokens"),
            "output_tokens": _value(reported, "output_tokens"),
            # A labeled subset of output, never an additional total component.
            "reasoning_output_tokens_subset_of_output": _value(reported, "reasoning_output_tokens"),
            # The event does not state whether cached input is included in input.
            "cached_input_included_in_input": None,
            # Measured with codex-cli 0.160.1 on 2026-10-06: first turn
            # input=14741, cached=11008, output=5; resumed turn
            # input=35854, cached=11008, output=52. The event contract does
            # not say whether resumed values are cumulative, so never sum
            # turns or calculate a total.
            "total_reported": None,
        }
        turns.append({"event_index": event_index, "cli_version": cli_version,
                      "resumed": resumed,
                      "usage_present": True, "usage": usage})
    return {"aggregation": "per_event_as_reported",
            "usage_present": any(turn["usage_present"] for turn in turns),
            "turns": turns}


def gemini_stream_usage(events: list[dict[str, Any]], result: Any) -> dict[str, Any]:
    """Normalize the usage records observed in agy 1.6 stream-json output.

    agy reports a cumulative usage object on the final ``result`` event.  It
    also attaches a per-step usage object to completed ``agent_response``
    ``step_update`` events.  Prefer the final object; it is the only observed
    cumulative record for a resumed conversation.  The step record is a
    fallback for a stream which reached a response but omitted final usage.
    """
    reported: Any = result.get("usage") if isinstance(result, dict) else None
    source = "result.usage"
    if not isinstance(reported, dict):
        for event in reversed(events):
            step = event.get("step_update") if isinstance(event, dict) else None
            if (isinstance(step, dict) and step.get("step_type") == "agent_response"
                    and isinstance(step.get("usage"), dict)):
                reported = step["usage"]
                source = "step_update.usage"
                break
    if not isinstance(reported, dict):
        return {
            "aggregation": "final_result_or_last_response_step_as_reported",
            "usage_present": False,
            "usage": None,
            "usage_absent_reason": "agy_result_and_response_step_usage_missing",
        }

    usage = {
        "input_tokens": _value(reported, "input_tokens"),
        "output_tokens": _value(reported, "output_tokens"),
        # Thinking is included in agy's output count, never an additional
        # total component.
        "thinking_tokens_subset_of_output": _value(reported, "thinking_tokens"),
        "cache_read_tokens": _value(reported, "cache_read_tokens"),
        # agy explicitly reports this field; do not derive a total from the
        # other fields because its cache-accounting contract is undocumented.
        "total_tokens": _value(reported, "total_tokens"),
    }
    if not any(value is not None for value in usage.values()):
        return {
            "aggregation": "final_result_or_last_response_step_as_reported",
            "usage_present": False,
            "usage": None,
            "usage_absent_reason": "agy_usage_object_has_no_known_token_fields",
        }
    return {
        "aggregation": "final_result_or_last_response_step_as_reported",
        "usage_present": True,
        "usage_source": source,
        "usage": usage,
    }
