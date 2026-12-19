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


def gemini(stdout: str | bytes, stderr: str | bytes, returncode: int | None,
           model: str | None) -> dict[str, str] | None:
    if returncode in (0, None) or not isinstance(model, str) or not model:
        return None
    diagnostics: list[str] = []
    for raw_line in _text(stdout).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith('{'):
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                diagnostics.append(line)
                continue
            if not isinstance(event, dict):
                continue
            ev_name = event.get('event')
            if ev_name == 'step_update':
                return None
            payload: dict[str, Any] | None = None
            if ev_name == 'result' and isinstance(event.get('result'), dict):
                payload = event['result']
            elif event.get('type') == 'result':
                payload = event
            if payload is not None:
                if payload.get('status') == 'SUCCESS':
                    return None
                resp = payload.get('response')
                if isinstance(resp, str) and resp.strip():
                    return None
                turns = payload.get('num_turns')
                if type(turns) is int and turns > 0:
                    return None
                usage = payload.get('usage')
                if isinstance(usage, dict):
                    for key in ('output_tokens', 'outputTokens'):
                        val = usage.get(key)
                        if type(val) is int and val > 0:
                            return None
                err = payload.get('error')
                if isinstance(err, str) and err.strip():
                    diagnostics.append(err.strip())
        else:
            diagnostics.append(line)
    for raw_line in _text(stderr).splitlines():
        line = raw_line.strip()
        if line:
            diagnostics.append(line)
    if not diagnostics:
        return None
    combined = '\n'.join(diagnostics)
    low = combined.lower()
    if 'invalid model selection' not in low or 'is not recognized as a known model' not in low:
        return None
    if 'conflicts with --effort' in low or '--effort is not supported' in low:
        return None
    explicit_flag = f'--model "{model}"'
    pattern = r'(?:^|[\s"\'`(])' + re.escape(model) + r'(?:$|[\s"\'`:,;.)])'
    if explicit_flag in combined or re.search(pattern, combined):
        return {'provider': 'gemini', 'model': model, 'code': 'model_not_found'}
    return None
