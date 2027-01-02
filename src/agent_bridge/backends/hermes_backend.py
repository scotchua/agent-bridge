"""Ask the model selected in Hermes through its quiet, one-turn CLI."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from urllib.parse import urlsplit

from ..errors import BrokerError, ErrorCategory
from . import answer_only

PEER = "hermes"
PROVIDER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:()-]{0,127}")


def _setting(ask, key):
    """One saved Hermes setting, or None when it isn't set.

    `hermes status` shows a display name, and a person can name a service
    anything. The saved settings hold the address Hermes really uses. They can
    hold keys too, so nothing read here is stored or shown.
    """
    found = ask("config", "get", "--json", key)
    text = found.raw_stdout.decode("utf-8", "replace").strip()
    if (found.category is not ErrorCategory.OK
            and b"Config key not set" in found.raw_stdout + b"\n" + found.raw_stderr):
        return None
    if found.category is not ErrorCategory.OK:
        raise BrokerError(found.category)
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN) from None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _saved_addresses(ask, provider):
    """Every address saved under this name for a service the person added to Hermes, in the order Hermes looks."""
    keyed, listed = _setting(ask, "providers"), _setting(ask, "custom_providers")
    entries = list(keyed.items()) if isinstance(keyed, dict) else []
    entries += [(None, entry) for entry in listed] if isinstance(listed, list) else []
    found = []
    for key, entry in entries:
        if not isinstance(entry, dict):
            continue
        names = {_text(name).lower().replace(" ", "-").removeprefix("custom:")
                 for name in (key, entry.get("name"), entry.get("provider_key"))} - {""}
        if provider.removeprefix("custom:") in names:
            found += filter(None, (_text(entry.get(field)) for field in ("api", "url", "base_url")))
    return found


def _route(ask):
    """The service Hermes is set to, and words for a person.

    Hermes can still use a backup or pick a service itself, so this says what
    Hermes is set to, never who answered.
    """
    saved = _setting(ask, "model")
    saved = saved if isinstance(saved, dict) else {}
    provider, address = _text(saved.get("provider")).lower() or "auto", _text(saved.get("base_url"))
    if not PROVIDER.fullmatch(provider):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
    added = _saved_addresses(ask, provider)
    # An address can hold a key, so only its host is kept to show. The
    # fingerprint covers the rest, so any change to it still counts as a change.
    setting = hashlib.sha256(json.dumps([provider, address, added]).encode("utf-8")).hexdigest()
    service = {"provider": provider, "address": None, "setting": setting}
    if provider == "auto":
        return service, "pick a service by itself"
    if provider.startswith("custom:") and added:
        if len(set(added)) > 1:
            raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
        address = added[0]
    if not address:
        if provider.startswith("custom"):
            raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
        return service, provider
    try:
        endpoint = urlsplit(address)
        host = endpoint.hostname
        if not host or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host) or endpoint.scheme not in ("http", "https"):
            raise ValueError
    except ValueError:
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN) from None
    local = provider.startswith("custom:") and host in {"127.0.0.1", "localhost", "::1"}
    return {**service, "address": host}, "a model on this computer" if local else f"{provider} ({host})"


def _require_service_choice(service):
    choice = answer_only.require_client_choice(PEER)
    if any(choice.get(key) != value for key, value in service.items()):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_CHANGED)


def check_service(cfg, *, executable, session_id, workspace, attempt_dir, deadline,
                  client_content, previous_service):
    def ask(*args):
        return answer_only.run(cfg, PEER, [executable, *args], workspace=workspace,
                               attempt_dir=attempt_dir, deadline=deadline, probe=True)

    if client_content:
        answer_only.require_client_choice(PEER)
    service, display = _route(ask)
    if client_content:
        _require_service_choice(service)
    if session_id and service != previous_service:
        raise BrokerError(ErrorCategory.HERMES_SESSION_SERVICE_CHANGED)
    return service, display


def run_consultation(cfg, *, executable, prompt, session_id, workspace, attempt_dir, deadline,
                     client_content, route):
    service, display = route
    budget = max(1, math.floor(deadline - time.monotonic()))
    argv = [executable, "chat", "--query-file", "-", "-Q", "--source", "tool",
            "--ignore-rules", "-t", "clarify", "--max-turns", "1", "--run-budget", str(budget)]
    if client_content:
        _require_service_choice(service)
    if session_id is not None:
        argv += answer_only.resume_args(session_id) + ["--no-restore-cwd"]
    outcome = answer_only.run(cfg, PEER, argv, workspace=workspace, attempt_dir=attempt_dir,
                              deadline=deadline, stdin_data=prompt)
    # Hermes can print the address it called, which can hold a key, and the
    # bridge saves what a failed question printed.
    stdout, stderr = outcome.raw_stdout, outcome.raw_stderr
    outcome.raw_stdout = outcome.raw_stderr = b""
    if outcome.category is not ErrorCategory.OK:
        return outcome
    answer = stdout.decode("utf-8", "replace").strip()
    ids = re.findall(rb"^session_id:[ \t]*([a-zA-Z0-9][a-zA-Z0-9_-]{0,127})[ \t]*\r?$",
                     stderr, re.M)
    if not answer:
        outcome.category = ErrorCategory.PEER_BLANK_ANSWER
    elif len(ids) != 1:
        outcome.category = ErrorCategory.PEER_SESSION_ID_MISSING
    elif session_id is not None and ids[0].decode("ascii") != session_id:
        outcome.category = ErrorCategory.PEER_SESSION_MIGRATED
    else:
        outcome.payload = answer
        outcome.peer_session_id = ids[0].decode("ascii")
        outcome.extraction_path = "stdout"
        outcome.notes.update(peer_service=display, hermes_service=service)
    return outcome
