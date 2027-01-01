"""Worker: runs one consultation to a terminal state.

Spawned detached, in its own session, by the MCP process.  It owns the retry
decision, contract validation, quarantine, provenance and the ledger record.
It writes status atomically at every transition, so the MCP process can die and
restart without losing the job.

Retry rules enforced here:
  deterministic  -> no retry, ever
  transient      -> at most one retry, same prompt, within the shared deadline
  malformed or
  schema-invalid -> at most one corrective retry, whose prompt is generated
                    only from a closed error code plus schema metadata

The attempt log records the prompt hash of each attempt, so "was an identical
prompt retried" is a checkable fact rather than a claim.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from typing import Any

from . import broker, envelope, preflight, provenance, receipts, registry, runner, schema_validate, send_binding, store
from .rulebook import attach as rulebook_attach
from .backends import claude_backend, codex_backend, gemini_backend, grok_backend, hermes_backend
from .backends.answer_only import NO_TOOLS_NOTE
from .backends.base import PeerOutcome, argv_shape
from .config import ANSWER_ONLY_PEERS, Config, load as load_config
from .errors import CORRECTIVE, DETERMINISTIC, TRANSIENT, ErrorCategory, BrokerError

MAX_ATTEMPTS = 2
ANSWER_BACKENDS = {backend.PEER: backend for backend in (hermes_backend, grok_backend)}


def _quarantine(cfg: Config, job_dir: str, attempt: int, outcome: PeerOutcome) -> str:
    """Persist unusable peer output for later human inspection, owner-only.

    Quarantined bytes are never read back into a prompt and never returned to
    the caller.  This directory exists so a failure can be diagnosed by a
    person, not so the broker can salvage it.
    """
    qdir = store.secure_mkdir(os.path.join(job_dir, "quarantine", f"attempt-{attempt}"))
    if outcome.raw_stdout:
        store.atomic_write_bytes(os.path.join(qdir, "stdout.bin"), outcome.raw_stdout)
    if outcome.raw_stderr:
        store.atomic_write_bytes(os.path.join(qdir, "stderr.bin"), outcome.raw_stderr)
    if outcome.raw_last_message:
        store.atomic_write_bytes(
            os.path.join(qdir, "last_message.bin"), outcome.raw_last_message
        )
    return qdir


def _run_peer(
    cfg: Config,
    peer: str,
    *,
    prompt: str | bytes,
    schema: dict[str, Any],
    schema_file: str,
    peer_session_id: str | None,
    resume: bool,
    workspace: str,
    attempt_dir: str,
    deadline: float,
    research: bool = False,
    model_override: str | None = None,
    caller: str | None = None,
) -> PeerOutcome:
    # Backends accept text; their pipe writers encode UTF-8 without translation.
    if isinstance(prompt, bytes):
        prompt = prompt.decode("utf-8")
    if peer == "claude":
        session_id = peer_session_id or claude_backend.new_session_id()
        return claude_backend.run_consultation(
            cfg, prompt=prompt, schema=schema, session_id=session_id,
            resume=resume, workspace=workspace, attempt_dir=attempt_dir,
            deadline=deadline, research=research, caller=caller,
        )
    if peer == "gemini":
        return gemini_backend.run_consultation(
            cfg, prompt=prompt, schema_file=schema_file,
            conversation_id=peer_session_id, resume=resume,
            workspace=workspace, attempt_dir=attempt_dir,
            deadline=deadline, research=research,
        )
    return codex_backend.run_consultation(
        cfg, prompt=prompt, schema_file=schema_file,
        thread_id=peer_session_id if resume else None,
        workspace=workspace, attempt_dir=attempt_dir,
        deadline=deadline, research=research, model_override=model_override,
    )


def _cleared_prompt(
    cfg: Config, request: dict[str, Any], pinned: dict[str, Any] | None,
    prompt: str, schema: dict[str, Any], schema_file: str,
    peer_session_id: str | None, resume: bool,
) -> bytes:
    """Validate the bytes about to be invoked, including on an identical retry."""
    try:
        if request.get("redaction_handoff") != pinned or pinned is None:
            raise ValueError("handoff pin changed")
        if store.read_json_atomic(os.path.join(cfg.job_dir(request["job_id"]), "request.json")) != request:
            raise ValueError("request changed")
        conversation = registry.load_conversation(cfg, request["conversation_id"])
        if (conversation.get("peer") != request["peer"]
                or conversation.get("caller") != request["caller"]
                or request["peer"] not in broker.PEERS_OF.get(request["caller"], ())
                or conversation.get("peer_session_id") != peer_session_id
                or resume != request["resume"]):
            raise ValueError("conversation changed")
        current_schema, _ = cfg.load_schema()
        with open(schema_file, "rb") as handle:
            snapshot = handle.read()
        if (current_schema != schema
                or snapshot != json.dumps(schema, indent=2, sort_keys=True).encode("utf-8")):
            raise ValueError("contract changed")
        args = {key: request[key] for key in broker.START_FIELDS if key in request}
        if resume:
            args["conversation_id"] = request["conversation_id"]
        prompt_bytes = prompt.encode("utf-8")
        checked = broker.validate_handoff(
            cfg, args, request["peer"], request["conversation_id"], peer_session_id,
            resume=resume, prompt_bytes=prompt_bytes, caller=request["caller"],
        )
        if checked != pinned:
            raise ValueError("preparation changed")
        return prompt_bytes
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise BrokerError(ErrorCategory.INPUT_SCHEMA_INVALID) from exc


def _conversation_refuses_research(cfg: Config, conversation_id: str) -> bool:
    # A record that cannot be read gives no proof the history is clean.
    try:
        return registry.research_refused(registry.load_conversation(cfg, conversation_id))
    except (BrokerError, OSError, ValueError):
        return True


def execute(job_dir: str) -> int:
    worker_started = time.monotonic()
    store.set_umask()
    request = store.read_json_atomic(os.path.join(job_dir, "request.json"))
    cfg = load_config(request.get("config_path") or None)
    job_id = request["job_id"]
    conversation_id = request["conversation_id"]
    peer = request["peer"]
    caller = request["caller"]
    resume = bool(request["resume"])
    # Absent in a request written before research mode existed: off.
    research = request.get("research", False) is True
    budget_started = request.get("budget_started_monotonic", worker_started)
    deadline = request.get("deadline_monotonic", budget_started + cfg.request_timeout(peer))
    stages = [{"stage": "admission_and_queue", "elapsed_seconds": round(
        max(0.0, worker_started - budget_started), 3)}]
    stage_started = worker_started

    # The `running` write is load-bearing, so its success must be checked
    # rather than assumed. Terminal documents are immutable, so if this job was
    # already reconciled to failed while it sat queued, this write is a silent
    # no-op and NO pid is published. The ownership handshake below would then
    # still pass, a rival would see a terminal job and steal the claim, and two
    # workers would reach the same peer session: exactly the gap the handshake
    # exists to close, reopened by the immutability rule it depends on.
    try:
        admitted = registry.read_status(cfg, job_id)
    except BrokerError as exc:
        # Legacy jobs may initialize their status here; handoffs require a pin.
        if (exc.category is not ErrorCategory.JOB_NOT_FOUND
                or os.path.lexists(os.path.join(job_dir, "status.json"))
                or broker.HANDOFF_FIELDS & set(request) or "redaction_handoff" in request):
            raise
        admitted = {}
    if registry.is_held(str(admitted.get("status", ""))):
        return 1  # A recovery poll returned this launch to the hold.
    while True:
        published = registry.write_status(
            cfg, job_id, "running", worker_pid=os.getpid(), started_at=store.utc_now(),
            conversation_id=conversation_id, peer=peer, caller=caller, attempts=0,
            expected_seq=int(admitted.get("seq", 0)) if admitted.get("resuming_from_hold") else None,
            **({"redaction_handoff": admitted["redaction_handoff"]}
               if "redaction_handoff" in admitted else {}),
        )
        if (admitted.get("resuming_from_hold") and published.get("status") == "queued"
                and published.get("worker_pid") in (None, os.getpid())):
            admitted = published  # The launcher attached our pid; retry the CAS.
            continue
        if registry.is_held(str(published.get("status", ""))):
            return 1
        break
    if published.get("status") != "running" or published.get("worker_pid") != os.getpid():
        store.atomic_write_json(os.path.join(job_dir, "abandoned.json"), {
            "reason": ErrorCategory.JOB_ALREADY_TERMINAL.value,
            "observed_status": published.get("status"),
            "observed_error_category": published.get("error_category"),
            "worker_pid": os.getpid(),
            "abandoned_at": store.utc_now(),
            "peer_contacted": False,
        })
        store.append_ledger(cfg.ledger_path, {
            "record_type": "worker_abandoned",
            "job_id": job_id, "conversation_id": conversation_id,
            "caller": caller, "peer": peer,
            "error_category": ErrorCategory.JOB_ALREADY_TERMINAL.value,
            "peer_contacted": False,
            "abandoned_at": store.utc_now(),
            "implementation": provenance.collect(cfg.repo_root),
        })
        # Give up the claim if we still hold it. No peer call is made.
        try:
            registry.release_conversation_slot(cfg, conversation_id, job_id)
        except BrokerError:
            pass
        return 1

    started_at = store.utc_now()
    ownership_verified = False
    impl = provenance.collect(cfg.repo_root)
    attempts_log: list[dict[str, Any]] = request.get("job_time_prior_attempts", [])
    if not isinstance(attempts_log, list):
        attempts_log = []
    retries_exhausted = False
    schema_sha: str | None = None
    peer_info: dict[str, Any] = {}
    final: PeerOutcome | None = None
    category = ErrorCategory.INTERNAL_ERROR
    size_details: dict[str, int | str] = {}
    validated: dict[str, Any] | str | None = None
    violations: list[str] = []
    effective_codex_model = None
    model_source = "configured"
    rulebook_evidence = None
    answer_only = peer in ANSWER_ONLY_PEERS
    max_attempts = 1 if answer_only else MAX_ATTEMPTS

    try:
        if answer_only:
            broker.resolve_peer(caller, peer, cfg=cfg)
            if not cfg.peer_enabled(peer):
                raise BrokerError(ErrorCategory.PEER_TURNED_OFF)
        # A model picked for this consultation is checked again here, because
        # the job may have waited. The configured model's retirement and
        # activation records do not apply to it.
        chosen = request.get("model_choice")
        if chosen:
            from . import consultation_model
            if not consultation_model.still_allowed(cfg, peer, chosen):
                raise BrokerError(ErrorCategory.MODEL_ACTIVATION_REFUSED)
            effective_codex_model = chosen["model"]
        if peer == "codex" and not chosen:
            from . import model_retirement
            if model_retirement.held(cfg.state_root, configured_model=cfg.peer(peer).get("model"),
                                     effort=cfg.peer_reasoning_effort(peer)):
                raise BrokerError(ErrorCategory.PEER_MODEL_UNAVAILABLE)
            from . import consultation_hold, model_activation
            configured = cfg.peer(peer).get("model")
            effort = cfg.peer_reasoning_effort(peer)
            candidate = model_retirement.candidate(cfg.state_root, configured_model=configured, effort=effort)
            active, source, _ = model_activation.lookup(cfg.state_root, lane="consultation", peer=peer,
                                                        configured_model=configured, effort=effort)
            previous_scope = request.get("prior_model_hold_scope")
            if (not candidate and source != "activated" and isinstance(previous_scope, list)
                    and len(previous_scope) == 3 and previous_scope[:2] == [configured, effort]):
                raise BrokerError(ErrorCategory.PEER_MODEL_UNAVAILABLE)
            if candidate and (source != "activated" or candidate != active):
                with registry.admission_gate(cfg):
                    consultation_hold.mark(cfg, job_id, peer, model=True, caller=caller)
                consultation_hold.schedule_waiter(cfg, job_id, peer, model=True, caller=caller)
                return 0
        broker.require_usage_available(cfg, peer)
        schema, schema_sha = cfg.load_schema()
        peer_info = preflight.check_peer(cfg, peer, deadline=deadline)
        workspace = store.secure_mkdir(cfg.workspace(peer, conversation_id))
        preflight.assert_workspace_clean(
            workspace, record_to=cfg.state("last-contamination.json"), peer=peer,
            codex_home=cfg.peer("codex").get("codex_home") if peer == "codex" else None)
        schema_file = os.path.join(job_dir, "contract.schema.json")
        store.atomic_write_bytes(
            schema_file, json.dumps(schema, indent=2, sort_keys=True).encode("utf-8")
        )

        # Ownership handshake. The pid is already published above, so a rival
        # now sees a live process and cannot take the slot; and if a rival took
        # it while this worker was starting, this raises here, before any peer
        # call is made. Nothing below this line may run without the slot.
        registry.assert_conversation_ownership(cfg, conversation_id, job_id)
        ownership_verified = True

        conversation = registry.load_conversation(cfg, conversation_id)
        peer_session_id = conversation.get("peer_session_id")
        if resume and not peer_session_id:
            raise BrokerError(ErrorCategory.PEER_SESSION_ID_MISSING)
        if peer == "codex" and not chosen:
            from . import drift, model_activation
            effective_codex_model, model_source, reason = model_activation.lookup(
                cfg.state_root, lane="consultation", peer=peer,
                configured_model=cfg.peer(peer).get("model"),
                effort=cfg.peer_reasoning_effort(peer))
            if reason:
                try:
                    drift.append_attention(drift._home(), "Model activation record is unreadable; using the configured model.")
                except (OSError, ValueError, TypeError, RecursionError):
                    pass
            if model_source == "activated":
                # Respect the operator's current reservations at use time.
                from .orchestration import autoroute, config as orchestration_config
                orchestration_path = drift.discover_config()
                if orchestration_path:
                    try:
                        orchestration = orchestration_config.load(orchestration_path)
                        policy = autoroute.load_policy(str(orchestration.state_root))
                        reserved = autoroute.reserved_model_match(effective_codex_model, policy.reserved_models)
                    except (OSError, ValueError, TypeError):
                        reserved = True
                    if reserved:
                        raise BrokerError(ErrorCategory.MODEL_ACTIVATION_REFUSED)
            if resume:
                # Legacy conversations lack this field. They remain usable with
                # configured settings, but an activation cannot safely resume one.
                if (model_source == "activated" and
                        ("start_model" not in conversation or conversation["start_model"] != effective_codex_model)):
                    raise BrokerError(ErrorCategory.MODEL_RETIRED_START_NEW)

        prompt_text = NO_TOOLS_NOTE + request["prompt"] if answer_only else (
            envelope.build_continuation(request["prompt"], cfg.contract_version)
            if resume
            else envelope.build_initial(request["prompt"], schema, cfg.contract_version)
        )
        operation = "continue" if resume else "start"
        limit_chars = cfg.prompt_budget(operation)
        if len(request["prompt"]) > limit_chars:
            raise BrokerError(ErrorCategory.INPUT_TOO_LARGE, limit_chars=limit_chars,
                              actual_chars=len(request["prompt"]), operation=operation)
        stages.append({"stage": "preparation", "elapsed_seconds": round(
            time.monotonic() - stage_started, 3)})
        stage_started = time.monotonic()

        for attempt in range(len(attempts_log) + 1, max_attempts + 1):
            if time.monotonic() >= deadline:
                category = ErrorCategory.PEER_TIMEOUT
                break
            if len(prompt_text) > cfg.limit("prompt_max_chars") or (
                operation == "corrective" and len(prompt_text) > cfg.prompt_budget(operation)
            ):
                # A corrective message that cannot fit exhausts structured output
                # recovery; retain its substantive error instead of launching it.
                if operation == "corrective":
                    retries_exhausted = True
                else:
                    category = ErrorCategory.INPUT_TOO_LARGE
                    size_details = {
                        "limit_chars": cfg.limit("prompt_max_chars"),
                        "actual_chars": len(prompt_text),
                        "operation": operation,
                    }
                break
            attempt_dir = store.secure_mkdir(os.path.join(job_dir, "attempts", str(attempt)))
            send_prompt = prompt_text
            if (broker.HANDOFF_FIELDS & set(request) or "redaction_handoff" in request
                    or "redaction_handoff" in published):
                send_prompt = _cleared_prompt(
                    cfg, request, published.get("redaction_handoff"), prompt_text,
                    schema, schema_file, peer_session_id, resume,
                )
            # Defence in depth behind the broker: web access is never allowed
            # for client-derived material, in this turn or any earlier turn of
            # the conversation, checked before any peer is spawned.
            if research and (
                    request["source_classification"].strip().lower() in send_binding.CLIENT_DERIVED
                    or _conversation_refuses_research(cfg, conversation_id)):
                category = ErrorCategory.SOURCE_CLASSIFICATION_REFUSED
                break
            if answer_only:
                # A resumed session may already contain client work even when
                # the current question is public.
                client_content = (broker._client_derived(request)
                                  or (resume and registry.research_refused(conversation)))
                if client_content:
                    if "peer" not in cfg.client_derived_routes:
                        raise BrokerError(ErrorCategory.SOURCE_CLASSIFICATION_REFUSED)
                    broker.require_client_choice(peer)
                peer_workspace = store.secure_mkdir(os.path.join(attempt_dir, "workspace"))
                preflight.assert_workspace_empty(peer_workspace)
                route = None
                if peer == hermes_backend.PEER:
                    route = hermes_backend.check_service(
                        cfg, executable=peer_info["executable"],
                        session_id=peer_session_id if resume else None, workspace=peer_workspace,
                        attempt_dir=attempt_dir, deadline=deadline, client_content=client_content,
                        previous_service=conversation.get("hermes_service"),
                    )
            try:
                # U3: bind this attempt's exact bytes and release them just
                # before the backend starts. Client-derived only.
                section, rulebook_evidence = rulebook_attach.build(cfg.rulebook)
                send_prompt = rulebook_attach.release_payload(
                    send_prompt, section.encode() if isinstance(send_prompt, bytes) else section,
                    send_binding.guard, route="peer", provider=peer,
                    classification=request["source_classification"],
                    exception_id=request.get("exception_id"),
                    log_path=cfg.state("send-decisions.jsonl"),
                    legacy=[cfg.raw.get("client_derived_routes", [])],
                )
            except send_binding.SendRefused:
                category = ErrorCategory.SOURCE_CLASSIFICATION_REFUSED
                break
            if answer_only:
                outcome = ANSWER_BACKENDS[peer].run_consultation(
                    cfg, executable=peer_info["executable"],
                    prompt=send_prompt, session_id=peer_session_id if resume else None,
                    workspace=peer_workspace, attempt_dir=attempt_dir, deadline=deadline,
                    client_content=client_content, route=route,
                )
            else:
                outcome = _run_peer(
                    cfg, peer, prompt=send_prompt, schema=schema, schema_file=schema_file,
                    peer_session_id=peer_session_id, resume=resume,
                    workspace=workspace, attempt_dir=attempt_dir,
                    deadline=deadline, research=research, caller=caller,
                    **({"model_override": effective_codex_model} if peer == "codex" and model_source == "activated" else {}),
                )
            stages.extend({**stage, "attempt": attempt} for stage in outcome.elapsed_stages)
            validation_started = time.monotonic()
            final = outcome
            category = outcome.category
            violations = []
            store.atomic_write_json(os.path.join(attempt_dir, "argv.json"), outcome.argv)
            if outcome.raw_stderr:
                store.atomic_write_bytes(
                    os.path.join(attempt_dir, "stderr.bin"), outcome.raw_stderr
                )

            if category is ErrorCategory.PEER_MODEL_UNAVAILABLE and outcome.notes.get("model_rejection"):
                from . import drift
                rejection = outcome.notes["model_rejection"]
                # A model picked for this one consultation says nothing about the
                # configured one, so its rejection must not retire that setting.
                if request.get("model_choice"):
                    from . import model_rejection_memory
                    model_rejection_memory.record(rejection, cfg.state_root)
                    # Claude and Gemini can use another model next time, so
                    # only a Codex conversation has to end here.
                    if resume and peer == "codex":
                        category = ErrorCategory.MODEL_RETIRED_START_NEW
                elif peer == "codex" and (resume or not request.get("job_time_reresolved")):
                    try:
                        state = drift.note_job_time_rejection(cfg, rejection["model"])
                    except (OSError, ValueError, TypeError, RecursionError, TimeoutError):
                        state = {"state": "unknown"}
                        try:
                            drift.append_attention(None, drift._RETIREMENT_MESSAGES["no_eligible_replacement"])
                        except (OSError, ValueError, TypeError, TimeoutError):
                            pass
                    if resume:
                        category = ErrorCategory.MODEL_RETIRED_START_NEW
                    elif state.get("state") == "candidate":
                        _quarantine(cfg, job_dir, attempt, outcome)
                        request["job_time_prior_attempts"] = attempts_log
                        request["job_time_reresolved"] = True
                        request["job_time_rejected_model"] = rejection["model"]
                        store.atomic_write_json(os.path.join(job_dir, "request.json"), request)
                        with registry.admission_gate(cfg):
                            registry.assert_conversation_ownership(cfg, conversation_id, job_id)
                            consultation_hold.mark(cfg, job_id, peer, model=True, caller=caller)
                            # Commit the pre-output rejection before retiring its
                            # marker; the held job retains the conversation claim.
                            store.append_ledger(cfg.ledger_path, {
                                "job_id": job_id, "conversation_id": conversation_id,
                                "caller": caller, "peer": peer, "direction": f"{caller}->{peer}",
                                "status": "waiting_on_model:codex:consultation",
                                "error_category": ErrorCategory.PEER_MODEL_UNAVAILABLE.value,
                                "model_rejection": rejection, "attempts": attempts_log,
                            })
                            registry.retire_attempt_markers(cfg, job_id)
                        consultation_hold.schedule_waiter(cfg, job_id, peer, model=True, caller=caller)
                        return 0
                elif peer == "claude":
                    import re
                    match = re.fullmatch(r"claude-(opus|sonnet|haiku)-.+", rejection["model"])
                    message = "The Claude consultation model is unavailable."
                    if match:
                        message += f" Consider the {match.group(1)} family alias."
                    try:
                        drift.append_attention(None, message)
                    except (OSError, ValueError, TypeError, TimeoutError):
                        pass

            if category is ErrorCategory.OK and answer_only:
                if isinstance(outcome.payload, str) and outcome.payload.strip():
                    validated = outcome.payload
                else:
                    category = ErrorCategory.PEER_BLANK_ANSWER
            if category is ErrorCategory.OK and not answer_only and not isinstance(outcome.payload, dict):
                category = ErrorCategory.PEER_OUTPUT_MALFORMED
            if category is ErrorCategory.OK and not answer_only:
                # Version first: a peer answering a different contract version
                # will not be fixed by a corrective retry, so it must not spend
                # one. Only then is the payload validated against the schema.
                if outcome.payload.get("contract_version") != cfg.contract_version:
                    category = ErrorCategory.PEER_CONTRACT_VERSION_MISMATCH
                else:
                    violations = schema_validate.validate(outcome.payload, schema)
                    if violations:
                        category = ErrorCategory.PEER_OUTPUT_SCHEMA_INVALID
                    else:
                        validated = outcome.payload
            if time.monotonic() >= deadline:
                category = ErrorCategory.PEER_TIMEOUT
                validated = None
            stages.append({"stage": "validation", "attempt": attempt,
                           "elapsed_seconds": round(time.monotonic() - validation_started, 3)})

            attempts_log.append({
                "attempt": attempt,
                "prompt_sha256": store.sha256_text(prompt_text),
                "prompt_chars": len(prompt_text),
                "category": category.value,
                "returncode": outcome.returncode,
                "duration_seconds": round(outcome.duration_seconds, 3),
                "timed_out": outcome.timed_out,
                "group_kill": outcome.group_kill,
                "extraction_path": outcome.extraction_path,
                "schema_violation_count": len(violations),
                "schema_violations": violations[:20],
                "peer_session_id": outcome.peer_session_id,
                "notes": outcome.notes,
                "argv_shape": argv_shape(outcome.argv),
            })
            stage_started = time.monotonic()

            if validated is not None:
                category = ErrorCategory.OK
                break
            if answer_only:
                break
            if attempt >= max_attempts:
                # Keep the substantive category. "Retry budget exhausted" tells
                # the caller nothing actionable and, worse, its hint does not
                # mention the quarantine that actually happened.
                if category in CORRECTIVE or category in TRANSIENT:
                    retries_exhausted = True
                break
            if category in DETERMINISTIC:
                break  # never retried, by rule
            if category in CORRECTIVE:
                _quarantine(cfg, job_dir, attempt, outcome)
                # The corrective prompt is deliberately built only from an error
                # code plus schema metadata, never from quarantined text. That
                # works ONLY because the retry resumes the same peer session,
                # which still holds the original question. With no session to
                # resume, attempt two would open a fresh one whose entire prompt
                # is "your previous reply did not satisfy the contract", asking
                # about a conversation the peer has never seen. A schema-valid
                # but contentless answer could then be committed as the turn.
                if not outcome.peer_session_id:
                    retries_exhausted = True
                    break
                prompt_text = envelope.build_corrective(
                    category.value, violations, schema, cfg.contract_version
                )
                peer_session_id = outcome.peer_session_id
                resume = True
                operation = "corrective"
                continue
            if category in TRANSIENT:
                continue  # one plain retry, same prompt
            break

        # Quarantine whenever a run produced output that was not usable, not
        # only when it parsed into an object. The error hint tells the caller
        # the output was quarantined, so it has to actually be there.
        if validated is None and final is not None and (
            final.raw_stdout or final.raw_stderr or final.raw_last_message
        ):
            _quarantine(cfg, job_dir, len(attempts_log), final)

    except BrokerError as exc:
        if not answer_only and exc.category is ErrorCategory.PREFLIGHT_VERSION_MISMATCH:
            from . import consultation_hold
            if consultation_hold.allowed(cfg):
                with registry.admission_gate(cfg):
                    consultation_hold.mark(cfg, job_id, peer, caller=caller)
                consultation_hold.schedule_waiter(cfg, job_id, peer, caller=caller)
                return 0
        category = exc.category
        size_details = exc.size_details()
    except Exception:  # noqa: BLE001 - worker must always land somewhere
        category = ErrorCategory.INTERNAL_ERROR
        store.atomic_write_bytes(
            os.path.join(job_dir, "worker_traceback.txt"),
            traceback.format_exc().encode("utf-8"),
        )

    stages.append({"stage": "finalization", "elapsed_seconds": round(
        time.monotonic() - stage_started, 3)})

    # ---- terminal state -------------------------------------------------
    if category is ErrorCategory.OK:
        status = "complete"
    elif category is ErrorCategory.PEER_TIMEOUT:
        status = "timed_out"
    else:
        status = "failed"

    finished_at = store.utc_now()
    peer_session_id_final = (final.peer_session_id if final and not final.notes.get("model_rejection") else None)
    record: dict[str, Any] = {
        "job_id": job_id,
        "conversation_id": conversation_id,
        "caller": caller,
        "peer": peer,
        "direction": f"{caller}->{peer}",
        "source_classification": request["source_classification"],
        "label": request.get("label"),
        # Consultation accountability (design section 2.8): a digest receipt
        # id or a typed bypass reason, or null when local-first was not
        # required for this call. Recorded, never itself verified for
        # honesty here -- broker._validate_local_first already did the one
        # check this field can support (a receipt that actually routed
        # locally) before this job was ever admitted.
        "local_first": request.get("local_first"),
        "research": research,
        "resume": bool(request["resume"]),
        "status": status,
        "error_category": category.value,
        "retries_exhausted": retries_exhausted,
        "started_at": started_at,
        "finished_at": finished_at,
        "contract_version": cfg.contract_version,
        "contract_schema_sha256": schema_sha,
        "config_snapshot_sha256": (
            store.sha256_file(os.path.join(job_dir, "config.snapshot.json"))
            if os.path.isfile(os.path.join(job_dir, "config.snapshot.json")) else None
        ),
        "prompt_sha256": store.sha256_text(request["prompt"]),
        "prompt_chars": len(request["prompt"]),
        "response_sha256": (
            store.sha256_text(json.dumps(validated, sort_keys=True)) if validated else None
        ),
        "peer_session_id": peer_session_id_final,
        "peer_executable": peer_info.get("executable"),
        "peer_executable_realpath": peer_info.get("realpath"),
        "peer_auth_failure_reason": (final.notes.get("auth_failure_reason") if final else None),
        "peer_observed_version": peer_info.get("observed_version"),
        "peer_requested_model": effective_codex_model if peer == "codex" else cfg.peer(peer).get("model"),
        # Recorded whether set or not. A null here means "the CLI's own
        # default was used", which is a fact about the consultation and not an
        # absence of one.
        "peer_requested_reasoning_effort": cfg.peer_reasoning_effort(peer),
        "peer_observed_model": final.observed_model if final else None,
        "peer_observed_models": (final.observed_models if final else []) or None,
        # Whether the peer REPORTED these, as opposed to whether we captured
        # them. A null model with reported=false is the CLI's silence; a null
        # with reported=true would be a bug here.
        "peer_model_reported": (
            (final.notes or {}).get("model_usage_present") if final else None),
        "peer_cost_reported": (
            (final.notes or {}).get("total_cost_present") if final else None),
        "peer_requested_alias_in_observed": (
            (final.notes or {}).get("requested_alias_in_observed_model")
            if final else None),
        "peer_max_budget_usd": (
            cfg.peer_max_budget_usd(peer, caller=caller)
            if peer == "claude" and hasattr(cfg, "peer_max_budget_usd")
            else (cfg.peer(peer).get("max_budget_usd") if peer == "claude" else None)
        ),
        "peer_cost_usd": final.cost_usd if final else None,
        # Usage is provider-reported metadata, and its producing CLI version
        # is retained in the same block as well as in peer_observed_version.
        "token_usage": (
            {**(final.notes or {}).get("token_usage", {}),
             "cli_version": peer_info.get("observed_version")}
            if final and isinstance((final.notes or {}).get("token_usage"), dict) else None
        ),
        "attempts": attempts_log,
        "attempt_count": len(attempts_log),
        "elapsed_stages": stages,
        "elapsed_seconds": round(time.monotonic() - budget_started, 3),
        "budget_seconds": cfg.request_timeout(peer),
        "implementation": impl,
    }
    service = final.notes.get("peer_service") if final else None
    if service:
        record["peer_service"] = service
    if published.get("redaction_handoff"):
        record["redaction_handoff"] = published["redaction_handoff"]
    if rulebook_evidence is not None:
        record["rulebook"] = rulebook_evidence
    receipt = None
    if category in receipts.CATEGORIES:
        receipt = receipts.build(cfg, peer, request["prompt"], category,
                                 attempts_log, stages, time.monotonic() - budget_started)
        record["receipt"] = receipt
        store.atomic_write_json(os.path.join(job_dir, "receipt.json"), receipt)
    store.atomic_write_json(os.path.join(job_dir, "provenance.json"), record)
    if validated is not None:
        store.atomic_write_json(os.path.join(job_dir, "result.json"), {
            "peer": peer,
            "peer_identity": f"{peer} ({record['peer_observed_version']})",
            "conversation_id": conversation_id,
            "response": validated,
            **({"peer_service": service} if service else {}),
        })
    # One locked pass: increment the turn counter, persist the peer session id,
    # and clear this job's claim on the conversation. The increment happens
    # inside the lock that guards its own read, so a concurrent update cannot
    # lose it and let the turn limit be exceeded.
    commit_succeeded = False
    try:
        changes: dict[str, Any] = {}
        if (category is ErrorCategory.MODEL_RETIRED_START_NEW and final
                and final.notes.get("model_rejection") and request["resume"]):
            changes.update(closed=True, closed_at=finished_at)
        if peer_session_id_final and ownership_verified:
            changes["peer_session_id"] = peer_session_id_final
            changes["increment_turns"] = True
            if final and final.notes.get("hermes_service"):
                changes["hermes_service"] = final.notes["hermes_service"]
            if peer == "codex" and not request["resume"]:
                changes["start_model"] = effective_codex_model
            if request.get("model_choice"):
                changes["model_choice"] = request["model_choice"]
        registry.release_conversation_slot(cfg, conversation_id, job_id, **changes)
        commit_succeeded = True
    except BrokerError as exc:
        # Only "not the owner" is expected here: a rival holds the slot and is
        # responsible for it. Anything else (a missing or damaged conversation
        # record) is a real problem and must not be hidden.
        if exc.category is not ErrorCategory.CONVERSATION_NOT_OWNED:
            store.atomic_write_bytes(
                os.path.join(job_dir, "release_error.txt"),
                exc.category.value.encode("utf-8"))
    # Retirement is gated on the release actually SUCCEEDING, not merely on
    # having been attempted. Source order alone is not the invariant: if the
    # release was refused, for instance because a rival owns the conversation,
    # then from the conversation's point of view this attempt never committed,
    # and marking its evidence committed would be a lie in the one direction
    # that matters.
    if not commit_succeeded:
        record["markers_retained"] = "conversation release did not succeed"
    store.append_ledger(cfg.ledger_path, record)
    if commit_succeeded:
        retired = registry.retire_attempt_markers(cfg, job_id)
        if retired and not answer_only:
            runner.pause_after_marker_transition(cfg.peer_extra_env(peer), "committed")
    # Existing MCP processes cache their error enum. Keep a category they
    # understand on disk; newer readers promote only this closed diagnostic.
    # Retry policy and provenance retain the specific deterministic category.
    compatible_category = (ErrorCategory.PEER_OUTPUT_SCHEMA_INVALID
                            if category is ErrorCategory.PEER_STRUCTURED_OUTPUT_EXHAUSTED
                            else category)
    registry.write_status(
        cfg, job_id, status, error_category=compatible_category.value,
        diagnostic_category=(category.value if compatible_category is not category else None),
        retries_exhausted=retries_exhausted,
        finished_at=finished_at, attempts=len(attempts_log),
        conversation_id=conversation_id, peer=peer, caller=caller,
        worker_pid=None,
        receipt=receipt,
        **size_details,
        **({"model_rejection": final.notes["model_rejection"]} if final and final.notes.get("model_rejection") else {}),
    )
    return 0 if status == "complete" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-bridge-worker")
    parser.add_argument("--job-dir", required=True)
    args = parser.parse_args(argv)
    return execute(args.job_dir)


if __name__ == "__main__":
    sys.exit(main())
