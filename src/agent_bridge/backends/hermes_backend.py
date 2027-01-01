"""Ask the model selected in Hermes through its quiet, one-turn CLI."""
from __future__ import annotations

import math
import re
import time
from urllib.parse import urlsplit

from ..errors import BrokerError, ErrorCategory
from . import answer_only

PEER = "hermes"
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
PROVIDER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@+-]{0,255}")


def _route(text):
    clean = ANSI_COLOR.sub("", text)
    providers = re.findall(r"^\s*Provider:[ \t]*(\S[^\r\n]*)", clean, re.M)
    models = re.findall(r"^\s*Model:[ \t]*(\S[^\r\n]*)", clean, re.M)
    urls = re.findall(r"^\s*(?:Base URL|Endpoint):[ \t]*(\S[^\r\n]*)", clean, re.M)
    if len(providers) != 1 or len(models) != 1 or len(urls) > 1:
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
    provider, model = providers[0].strip(), models[0].strip().removesuffix(" (default)")
    provider, sep, embedded = provider.partition("-(")
    address = urls[0].strip() if urls else embedded.removesuffix(")") if sep else None
    if (not PROVIDER.fullmatch(provider) or provider.lower() in {"auto", "unknown", "none"}
            or not MODEL.fullmatch(model) or (provider.lower().startswith("custom") and not address)):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN)
    display = provider
    if address:
        try:
            endpoint = urlsplit(address if "://" in address else "//" + address)
            host = endpoint.hostname
            if (not host or endpoint.username or endpoint.password or endpoint.query
                    or endpoint.fragment or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host)
                    or (endpoint.scheme and endpoint.scheme not in ("http", "https"))):
                raise ValueError
        except ValueError:
            raise BrokerError(ErrorCategory.HERMES_SERVICE_UNKNOWN) from None
        display = ("a model on this computer" if host in {"127.0.0.1", "localhost", "::1"}
                   else f"{provider} ({host})")
    return {"provider": provider, "address": address}, model, display


def _require_service_choice(service):
    choice = answer_only.require_client_choice(PEER)
    if (choice.get("provider") != service["provider"] or "address" not in choice
            or choice["address"] != service["address"]):
        raise BrokerError(ErrorCategory.HERMES_SERVICE_CHANGED)


def check_service(cfg, *, executable, session_id, workspace, attempt_dir, deadline,
                  client_content, previous_service):
    if client_content:
        answer_only.require_client_choice(PEER)
    status = answer_only.run(cfg, PEER, [executable, "status"], workspace=workspace,
                             attempt_dir=attempt_dir, deadline=deadline, probe=True)
    if status.category is not ErrorCategory.OK:
        raise BrokerError(status.category)
    service, model, display = _route(status.raw_stdout.decode("utf-8", "replace"))
    if client_content:
        _require_service_choice(service)
        fallback = answer_only.run(cfg, PEER, [executable, "fallback", "list"], workspace=workspace,
                                   attempt_dir=attempt_dir, deadline=deadline, probe=True)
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
        # Pin the provider and model checked above, and the endpoint when the
        # status output includes a complete URL.
        argv += ["--provider", service["provider"], "--model", model]
        if service["address"] and "://" in service["address"]:
            argv += ["--base-url", service["address"]]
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
