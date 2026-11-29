"""Recognise only captured, pre-output model rejection shapes."""
from __future__ import annotations

import json
import re
from typing import Any


def _text(value: str | bytes) -> str:
    return value.decode('utf-8', 'replace') if isinstance(value, bytes) else value


def codex(stdout: str | bytes, stderr: str | bytes, returncode: int | None,
          model: str | None) -> dict[str, str] | None:
    if returncode in (0, None) or not isinstance(model, str) or not model:
        return None
    for line in _text(stdout).splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get('type')
        if kind == 'item.completed':
            item = event.get('item')
            if not isinstance(item, dict) or item.get('type') != 'error':
                return None
        if kind in ('turn.failed', 'error'):
            failure = event.get('error') if kind == 'turn.failed' else event
            message = failure.get('message') if isinstance(failure, dict) else None
            try:
                parsed = json.loads(message)
            except (ValueError, TypeError):
                continue
            if not isinstance(parsed, dict) or not isinstance(parsed.get('error'), dict):
                continue
            error = parsed['error']
            text = error.get('message')
            if (parsed.get('status') == 400 and error.get('code') == 'model_not_found'
                    and isinstance(text, str)
                    and re.search(r"(['\"`])" + re.escape(model) + r"\1", text)):
                return {'provider': 'codex', 'model': model, 'code': 'model_not_found'}
    return None


def claude(stdout: str | bytes, stderr: str | bytes, returncode: int | None,
           model: str | None) -> dict[str, str] | None:
    if returncode in (0, None) or not isinstance(model, str) or not model:
        return None
    try:
        result: Any = json.loads(_text(stdout))
    except (ValueError, TypeError):
        return None
    if not isinstance(result, dict):
        return None
    usage = result.get('usage')
    turns = result.get('num_turns')
    message = result.get('result')
    if (result.get('type') == 'result' and result.get('is_error') is True
            and result.get('api_error_status') == 404
            and result.get('api_error_type') == 'not_found_error'
            and isinstance(usage, dict) and type(usage.get('output_tokens')) is int
            and usage.get('output_tokens') == 0
            and type(turns) is int and 0 <= turns <= 1
            and isinstance(message, str) and model in message):
        return {'provider': 'claude', 'model': model, 'code': 'model_not_found'}
    return None
