"""Ask the model selected in Hermes through its quiet, one-turn CLI."""
from __future__ import annotations

import json
import math
import re
import time
from urllib.parse import urlsplit

from ..errors import BrokerError, ErrorCategory
from . import answer_only

PEER = "hermes"
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
PROVIDER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:()-]{0,127}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@+-]{0,255}")


def _setting(ask, key):
    """One saved Hermes setting, or None when it isn't set.

    `hermes status` shows a display name, and a person can name a service
    anything. The saved settings hold the address Hermes really uses. They can
    hold keys too, so nothing read here is stored or shown.
    """
    found = ask("config", "get", "--json", key)
    text = found.raw_stdout.decode("utf-8", "replace").strip()
    if found.category is ErrorCategory.PEER_NONZERO_EXIT and text.startswith("Config key not set"):
        return None
    if found.category is not ErrorCategory.OK:
        raise BrokerError(found.category)
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN) from None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _custom_address(ask, provider):
    """The address saved under a service the person added to Hermes, or ""."""
    keyed, listed = _setting(ask, "providers"), _setting(ask, "custom_providers")
    entries = [(key, entry) for key, entry in keyed.items()] if isinstance(keyed, dict) else []
    entries += [(None, entry) for entry in listed] if isinstance(listed, list) else []
    found = set()
    for key, entry in entries:
        if not isinstance(entry, dict):
            continue
        names = {_text(name).lower().replace(" ", "-").removeprefix("custom:")
                 for name in (key, entry.get("name"), entry.get("provider_key"))} - {""}
        if provider.removeprefix("custom:") in names:
            found.update(filter(None, (_text(entry.get(field)) for field in ("api", "url", "base_url"))))
    if len(found) > 1:
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
    return found.pop() if found else ""


def _route(ask):
    saved = _setting(ask, "model")
    saved = saved if isinstance(saved, dict) else {}
    provider, model = _text(saved.get("provider")).lower(), _text(saved.get("default"))
    address = _text(saved.get("base_url"))
    if provider:
        address = _custom_address(ask, provider) or address
    if (not PROVIDER.fullmatch(provider) or provider in {"auto", "unknown", "none"}
            or not MODEL.fullmatch(model) or (provider.startswith("custom") and not address)):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
    display = provider
    if address:
        try:
            endpoint = urlsplit(address)
            host = endpoint.hostname
            if (not host or endpoint.username or endpoint.password or endpoint.query
                    or endpoint.fragment or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host)
                    or endpoint.scheme not in ("http", "https")):
                raise ValueError
        except ValueError:
            raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN) from None
        address = address.rstrip("/")
        display = ("a model on this computer"
                   if provider.startswith("custom") and host in {"127.0.0.1", "localhost", "::1"}
                   else f"{provider} ({host})")
    return {"provider": provider, "address": address or None}, model, display


def _require_service_choice(service):
    choice = answer_only.require_client_choice(PEER)
    if (choice.get("provider") != service["provider"] or "address" not in choice
            or choice["address"] != service["address"]):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_CHANGED)


def _require_same_helpers(ask, service):
    """Refuse when Hermes would show the question to a second service.

    Hermes sends each opening question to one more model to name the chat, and
    a long chat to another to shorten it. Each can be a different service.
    """
    for task in ("title_generation", "compression"):
        helper = _setting(ask, "auxiliary." + task)
        helper = helper if isinstance(helper, dict) else {}
        if task == "title_generation" and helper.get("enabled") is False:
            continue
        address = _text(helper.get("base_url")).rstrip("/") or service["address"]
        if (_text(helper.get("provider")).lower() != service["provider"]
                or address != service["address"] or helper.get("fallback_chain")):
            raise BrokerError(ErrorCategory.HERMES_HELPER_SERVICE)


def check_service(cfg, *, executable, session_id, workspace, attempt_dir, deadline,
                  client_content, previous_service):
    def ask(*args):
        return answer_only.run(cfg, PEER, [executable, *args], workspace=workspace,
                               attempt_dir=attempt_dir, deadline=deadline, probe=True)

    if client_content:
        answer_only.require_client_choice(PEER)
    service, model, display = _route(ask)
    if client_content:
        _require_service_choice(service)
        _require_same_helpers(ask, service)
        fallback = ask("fallback", "list")
        if fallback.category in (ErrorCategory.PEER_TIMEOUT, ErrorCategory.PEER_CLI_UNSUPPORTED):
            raise BrokerError(fallback.category)
        lines = ANSI_COLOR.sub("", fallback.raw_stdout.decode("utf-8", "replace")).splitlines()
        if (fallback.category is not ErrorCategory.OK
                or not any(line.strip() == "No fallback providers configured." for line in lines)):
            raise BrokerError(ErrorCategory.HERMES_FALLBACK_UNVERIFIED)
    if session_id and service != previous_service:
        raise BrokerError(ErrorCategory.HERMES_SESSION_SERVICE_CHANGED)
    return service, model, display


def run_consultation(cfg, *, executable, prompt, session_id, workspace, attempt_dir, deadline,
                     client_content, route):
    service, model, display = route
    budget = max(1, math.floor(deadline - time.monotonic()))
    argv = [executable, "chat", "--query-file", "-", "-Q", "--source", "tool",
            "--ignore-rules", "-t", "clarify", "--max-turns", "1", "--run-budget", str(budget)]
    if client_content:
        _require_service_choice(service)
        # Pin the service and model checked above.
        argv += ["--provider", service["provider"], "--model", model]
    if session_id is not None:
        argv += answer_only.resume_args(session_id) + ["--no-restore-cwd"]
    outcome = answer_only.run(cfg, PEER, argv, workspace=workspace, attempt_dir=attempt_dir,
                              deadline=deadline, stdin_data=prompt)
    if outcome.category is not ErrorCategory.OK:
        return outcome
    answer = outcome.raw_stdout.decode("utf-8", "replace").strip()
    ids = re.findall(rb"^session_id:[ \t]*([a-zA-Z0-9][a-zA-Z0-9_-]{0,127})[ \t]*\r?$",
                     outcome.raw_stderr, re.M)
    if not answer:
        outcome.category = ErrorCategory.PEER_BLANK_ANSWER
    elif len(ids) != 1:
        outcome.category = ErrorCategory.PEER_SESSION_ID_MISSING
    elif session_id is not None and ids[0].decode("ascii") != session_id:
        outcome.category = ErrorCategory.PEER_SESSION_MIGRATED
    else:
        outcome.payload = answer
        outcome.peer_session_id = ids[0].decode("ascii")
        outcome.observed_model = model
        outcome.extraction_path = "stdout"
        outcome.notes.update(peer_service=display, hermes_service=service)
    return outcome
