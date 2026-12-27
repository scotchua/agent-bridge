"""MCP tool definitions for durable routing and local work intake.

There is deliberately no tool here for recording capacity.  There used to be
``capacity_observe``, and an adversarial review was right about it: the
assistant chose the route, the availability, the source string and the
freshness window, so "a fresh observation from an authorized source" meant
whatever the model typed.  Capacity now has exactly two writers, neither of
them model-facing: the gate hook, which records that the client calling it is
running, and the operator's ``routing-policy.json``, which is a file only the
operator edits.  See :mod:`agent_bridge.orchestration.autodecide`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ..capacity_router import RoutingError, StageRouter
from ..localq import gemma_child, quality
from ..localq.intake import CHORE_WAIVER_REASONS, KNOWN_FLAGS, AutomaticIntake
from ..localq.spool import (ALLOWED_CLASSIFICATIONS, FEEDBACK_REASONS, MECHANICAL_TASKS, AdmissionError, JobNotFound,
                            LocalQueue, QueueCaps, UNSUPPORTED_KIND_REASON)
from . import autodecide, autoroute, delegation, gate, localfirst
from .execution_queue import MAX_BRIEF_BYTES, ExecutionAdmissionError, ExecutionQueue
from ..execution import codex_review, gemini_sessions
from .. import config, operator_settings, revision


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": required}


def _under_any(path: str, roots: "tuple[str, ...]") -> bool:
    """Whether ``path`` is, or is inside, any of ``roots``.

    Module-level (not nested in ``build_tools``) so it can be exercised
    directly, the same reason ``gate._under`` -- which this mirrors -- is
    a standalone function rather than inlined at its one call site.

    Both sides go through ``os.path.normcase``, matching ``gate._under``
    and for the same reason its own docstring gives (finding 59 in
    ``docs/REVIEW-HISTORY.md``): Windows paths are case-insensitive and
    accept either separator, and ``os.path.realpath`` alone does not
    normalise case for a path component that does not yet exist on disk (a
    SQLite ``-wal``/``-shm`` sidecar in ``protected``, most plausibly, is
    created on demand and often does not exist when this runs). Without
    ``normcase`` a protected path named in a different case than the one
    this call happens to produce would compare unequal and this refusal
    would silently not fire. A no-op on POSIX. Found by an adversarial
    review: an earlier version of this function resolved both sides with
    ``realpath`` but omitted ``normcase``, repeating the exact gap
    ``gate._under`` was already hardened against.
    """
    real = os.path.normcase(os.path.realpath(path))
    for root in roots:
        if not root:
            continue
        root_real = os.path.normcase(os.path.realpath(root))
        if real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep):
            return True
    return False


def _trailer_author(repo: str, base: str, head: str) -> str | None:
    """Read a single declared author provider from commits in a review range.

    Commit bodies are untrusted provenance claims, so disagreement is unknown,
    not a convenient choice.  Stage provenance, when present, takes priority.
    """
    providers = _trailer_authors(repo, base, head)
    return next(iter(providers)) if providers is not None and len(providers) == 1 else None


def _trailer_authors(repo: str, base: str, head: str) -> set[str] | None:
    """Every provider the commits name, or None when they cannot be read."""
    try:
        output = subprocess.run(["git", "-C", repo, "-c", "i18n.logOutputEncoding=UTF-8", "log",
                                 "--format=%B%x00", f"{base}..{head}"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=True, timeout=30, shell=False).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    providers = set()
    for message in output.split("\0"):
        # The name after any "authored by" counts, however the message is laid
        # out. Following Git's trailer layout let odd spacing hide a name. One
        # name too many only means the caller must say who wrote the change.
        for name in re.findall(r"authored[\W_]*by[\W_]*(?=([^\r\n<,;(]*))", message, re.IGNORECASE):
            providers.update({"claude", "codex", "gemini"}.intersection(
                re.findall(r"[^\W\d_]+", name.casefold())))
    return providers


def _execution_route_classifications(policy: autoroute.Policy, execution: ExecutionQueue,
                                     route: str | None = None) -> frozenset[str]:
    try:
        return policy.explicit_route_classifications(
            route or "", operator_settings.client_derived_routes(legacy=[execution.client_derived_routes]))
    except autoroute.PolicyError as exc:
        raise RoutingError(str(exc)) from exc


def _brief_to_measure(brief: Any) -> bytes:
    """The brief's text, or nothing for one the queue is about to refuse anyway."""
    path = Path(str(brief))
    if not path.is_absolute() or path.is_symlink() or not path.is_file() \
            or path.stat().st_size > MAX_BRIEF_BYTES:
        return b""
    with path.open("rb") as source:
        return source.read(MAX_BRIEF_BYTES)


def _commit(repo: str, revision: str) -> str | None:
    try:
        return subprocess.run(["git", "-C", repo, "rev-parse", "--verify", f"{revision}^{{commit}}"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=30, shell=False).stdout.decode("ascii").strip()
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def build_tools(caller: str, router: StageRouter, queue: LocalQueue,
                intake: AutomaticIntake,
                execution: ExecutionQueue | None = None,
                state_root: str | None = None,
                protected: tuple[str, ...] = (),
                revision_status: Callable[[], dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Build one caller-bound tool set.

    Caller provenance is injected here and is intentionally absent from the
    schemas. A Claude-mode client cannot submit a receipt claiming Codex made
    the request, or vice versa.

    ``protected``, when given, is the same tuple ``gate.protected_paths``
    computes for the delegation-first hook: the gate's own state, the stage
    router's database, the local queue's database and heartbeat, and the
    hook installation files. ``work_digest_file`` refuses a target under any
    of them by the same reasoning the hook already refuses a write there.
    """
    if caller not in {"claude", "codex", "gemini"}:
        raise ValueError("caller_invalid")

    def reserved_owner(args: dict[str, Any]) -> bool:
        owner = args.get("owner_id")
        return isinstance(owner, str) and owner.strip().casefold().startswith("gate-auto:")

    def stage_call(method: Callable[..., dict[str, Any] | None], args: dict[str, Any],
                   schema: dict[str, Any], *, reserve: bool = False) -> dict[str, Any]:
        if set(args) - set(schema["properties"]):
            return {"ok": False, "error": "unknown_argument"}
        if reserve and reserved_owner(args):
            return {"ok": False, "error": "owner_reserved"}
        return call(method, args)

    def assign_stage(**binding):
        evidence = execution.stage_job_evidence if execution else None
        return router.assign(**binding, execution_jobs=evidence)

    def claim_stage(args: dict[str, Any]) -> dict[str, Any]:
        if args.get("paid_fallback", False) is not False:
            return {"ok": False, "error": "paid_fallback_forbidden"}
        return stage_call(assign_stage, {**args, "paid_fallback": False}, claim_assign, reserve=True)

    def call(method: Callable[..., dict[str, Any] | None], args: dict[str, Any]) -> dict[str, Any]:
        try:
            value = method(**args)
            return {"ok": True, **(value or {})}
        except (AdmissionError, ExecutionAdmissionError, JobNotFound,
                RoutingError, TypeError, ValueError) as exc:
            result = {"ok": False, "error": str(exc) or type(exc).__name__}
            if isinstance(exc, ExecutionAdmissionError) and exc.suggested_model:
                result["suggested_model"] = exc.suggested_model
            if isinstance(exc, ExecutionAdmissionError) and exc.project_refusal:
                result.update(exc.project_refusal)
            if isinstance(exc, ExecutionAdmissionError) and exc.details:
                result["conflict"] = {
                    k: exc.details[k]
                    for k in ("reason", "session_id", "worktree", "branch", "run_state", "job_id", "state")
                    if k in exc.details
                }
            return result

    # Fixed vocabularies, so a caller sees the accepted values before it
    # guesses (4 of the first 15 plausible units were refused for a risk
    # flag the intake does not know). Named in descriptions, never enforced
    # as schema enums: a client that enforced an enum would reject an
    # unknown value before the call reached the ledger, and every refusal
    # must be recorded. A refusal returns the accepted values instead.
    classifications = sorted(ALLOWED_CLASSIFICATIONS)
    flags = sorted(KNOWN_FLAGS)
    mechanical = sorted(MECHANICAL_TASKS)
    flags_hint = ("Recognized flags: " + ", ".join(flags) + ". Every flag except "
                  "client_derived always refuses the unit (prohibited_risk_flags); "
                  "client_derived needs classification client_derived; any other value "
                  "is refused risk_flags_invalid.")
    kinds_hint = ("Mechanical kinds: " + ", ".join(mechanical) + ". Name any other kind "
                  "truthfully; it is recorded as needing cloud or human judgment.")
    classes_hint = "One of: " + ", ".join(classifications) + "."
    route = _schema({
        "task_type": {"type": "string", "description": kinds_hint},
        "input": {"type": "string", "maxLength": 24000},
        "params": {"type": "object"},
        "priority": {"type": "string", "enum": ["interactive", "bulk"]},
        "classification": {"type": "string", "description": classes_hint},
        # Deliberately no "purpose" property (finding: an assistant-facing
        # schema that accepted it let a caller label real work "test" and
        # skip the checkpoint requirement). The handler always routes as
        # purpose="work" and mints its own checkpoint; there is no caller
        # provenance field either, for the same reason work_digest_file's
        # own docstring already gives for classification: the server-bound
        # caller is the only truth this tool ever forwards.
        "risk_flags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                       "description": flags_hint},
        "idempotency_key": {"type": "string", "maxLength": 256},
        "checkpoint_id": {"type": "string", "minLength": 1,
                          "description": "Optional prior work_checkpoint result for this exact unit."},
    }, ["task_type", "input", "priority", "classification"])
    job = _schema({"job_id": {"type": "string"}}, ["job_id"])
    feedback = _schema({
        "job_id": {"type": "string"},
        "outcome": {"type": "string", "enum": ["used", "reworked", "discarded"]},
        "reason": {"type": "string", "enum": sorted(FEEDBACK_REASONS)},
    }, ["job_id", "outcome"])
    # Content-free by construction: bounded task id, task type,
    # classification, a UTF-8 byte count and a nonblank-line count, risk
    # flags, and an optional idempotency key. No "input", no "purpose", no
    # "caller", and nothing shaped like a content hash -- a caller who
    # already holds the content (work_route_local, work_digest_file) mints
    # its checkpoint internally instead of round-tripping a digest through
    # this tool.
    checkpoint_schema = _schema({
        "task_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "task_type": {"type": "string", "description": kinds_hint},
        "classification": {"type": "string", "description": classes_hint},
        "input_bytes": {"type": "integer", "minimum": 0},
        "nonblank_lines": {"type": "integer", "minimum": 0},
        "risk_flags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                       "description": flags_hint},
        "idempotency_key": {"type": "string", "maxLength": 256},
    }, ["task_id", "task_type", "classification", "input_bytes", "nonblank_lines"])
    no_eligible_unit_schema = _schema({
        "task_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "task_type": {"type": "string"},
        "classification": {"type": "string", "description": classes_hint},
        "idempotency_key": {"type": "string", "maxLength": 256},
    }, ["task_id", "task_type", "classification"])
    identity = {
        "item_id": {"type": "string"}, "stage": {"type": "string"},
    }
    register = _schema({
        **identity,
        "allowed_routes": {"type": "array", "items": {"type": "string", "enum": ["claude", "codex", "gemini", "local"]}, "uniqueItems": True},
        "preferred_routes": {"type": "array", "items": {"type": "string", "enum": ["claude", "codex", "gemini", "local"]}, "uniqueItems": True},
        "is_review": {"type": "boolean"},
        "author_owner": {"type": "string"},
        "author_route": {"type": "string", "enum": ["claude", "codex", "gemini", "local"]},
    }, ["item_id", "stage", "allowed_routes"])
    claim = _schema({
        **identity, "owner_id": {"type": "string"},
        "lease_seconds": {"type": "number", "exclusiveMinimum": 0},
        "expected_revision": {"type": "integer", "minimum": 0},
    }, ["item_id", "stage", "owner_id", "lease_seconds", "expected_revision"])
    claim_assign = _schema({**claim["properties"], "paid_fallback": {"type": "boolean"}},
                           ["item_id", "stage", "owner_id", "lease_seconds", "expected_revision"])
    complete = _schema({
        **identity, "owner_id": {"type": "string"},
        "expected_revision": {"type": "integer", "minimum": 0},
    }, ["item_id", "stage", "owner_id", "expected_revision"])
    status = _schema(identity, ["item_id", "stage"])
    empty = _schema({}, [])
    # Asking again after the thinking level changed is new work, not a repeat.
    level = getattr(queue, "thinking", None)
    at_level = f":thinking={level}" if level else ""

    def route_local(args: dict[str, Any]) -> dict[str, Any]:
        # This call retires no dispatch intent, and cannot: it carries no
        # repository, item or stage, so there is nothing to match an intent
        # against, and retiring one on the strength of "some local work
        # happened" is exactly the unbound cleanup ``clear_intent`` now
        # refuses. It is also not currently reachable: the gate infers
        # ``implementation`` from every tool call, because a local worker does
        # not edit files, so no local intent is ever written. Anyone adding
        # one has to add the stage identity to this schema first.
        #
        # "purpose" and "caller" are stripped from the schema above; forcing
        # them here too (after **args, so they win regardless of what a
        # caller's raw JSON-RPC payload happened to contain) is the second,
        # independent enforcement -- this handler never trusts the schema
        # alone to have stopped an assistant from labelling real work "test".
        #
        # Every purpose="work" call requires a checkpoint now
        # (AutomaticIntake.route refuses otherwise). This tool already
        # receives the content in the same call, so it mints and consumes
        # one internally with a deterministic identity derived from the
        # already-supplied text: the same call, twice with identical
        # arguments, mints (or dedupes onto) the same checkpoint and the
        # same receipt, and never exposes the derived identity as a second
        # content channel to the caller.
        merged = {"params": None, "risk_flags": [], **args, "caller": caller, "purpose": "work"}
        # A caller-supplied idempotency_key names the checkpoint's own dedup
        # key, not route's: route's request key is always derived solely
        # from the checkpoint id (requirement: a consumed checkpoint's route
        # request key comes from the checkpoint id alone), so this is popped
        # rather than forwarded -- forwarding it unchanged would compare it
        # against the server-derived "checkpoint:<id>" key and refuse every
        # call that supplied one.
        caller_idempotency_key = merged.pop("idempotency_key", None)
        supplied_checkpoint_id = merged.pop("checkpoint_id", None)
        task_input = merged.get("input")
        if not isinstance(task_input, str):
            return {"ok": False, "error": "input_invalid"}
        flags = sorted(set(merged.get("risk_flags") or []))
        input_bytes = len(task_input.encode("utf-8"))
        nonblank = sum(1 for line in task_input.splitlines() if line.strip())
        task_id = "route_local:" + hashlib.sha256(
            AutomaticIntake._normalized({
                "caller": caller, "task_type": merged.get("task_type"),
                "classification": merged.get("classification"), "risk_flags": flags,
                "priority": merged.get("priority"),
                "input_sha256": hashlib.sha256(task_input.encode("utf-8")).hexdigest(),
            }).encode("utf-8")).hexdigest()
        if supplied_checkpoint_id is not None:
            if caller_idempotency_key is not None:
                return {"ok": False, "error": "checkpoint_idempotency_conflict"}
            merged["checkpoint_id"] = supplied_checkpoint_id
        else:
            try:
                checkpoint = intake.checkpoint(
                    task_id=task_id, task_type=merged.get("task_type"),
                    classification=merged.get("classification"), caller=caller,
                    input_bytes=input_bytes, nonblank_lines=nonblank, risk_flags=flags,
                    idempotency_key=caller_idempotency_key or task_id + at_level)
            except (AdmissionError, TypeError, ValueError) as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}
            merged["checkpoint_id"] = checkpoint["checkpoint_id"]
        return call(intake.route, merged)

    digest_task_types = [kind for kind in localfirst.DIGEST_TASK_TYPES
                         if kind in queue.allowed_task_types
                         and not (queue.backend_id == "gemma_certified" and kind == "extract")]
    digest = _schema({
        "path": {"type": "string", "description": "Absolute path to the file to digest."},
        "task_type": {"type": "string", "enum": digest_task_types},
        "offset": {"type": "integer", "minimum": 0,
                  "description": "Byte offset to start the window at. Defaults to the tail. "
                                 "The window length is fixed and not the caller's to choose; "
                                 "an offset that would shorten it is refused."},
        "fields": {"type": "array", "items": {"type": "string"}, "maxItems": localfirst.MAX_EXTRACT_FIELDS,
                  "description": "extract only: field names to return, null where absent."},
        "priority": {"type": "string", "enum": ["interactive", "bulk"]},
        "idempotency_key": {"type": "string", "maxLength": 256},
    }, ["path", "task_type"])
    certified_file_schema = _schema({
        "path": {"type": "string", "description": "Absolute operator-policy matched file path."},
        "priority": {"type": "string", "enum": ["interactive", "bulk"]},
    }, ["path"])

    def digest_file(args: dict[str, Any]) -> dict[str, Any]:
        """Satisfy a digest intent, or run a digest on the assistant's own
        initiative for a file the operator's policy already makes eligible.
        Refuses by name at every step (design section 2.2); no assistant-
        supplied classification or instruction ever reaches the local model.

        The protected-path, repo-membership and glob checks below run
        against ``real_path`` by name, before ``digest_read`` ever opens a
        descriptor. A caller that wins the race in that specific gap can
        still have some file read and receipted -- honestly, as whatever
        was actually open when ``digest_read`` took its own fstat, never
        misattributed to the file these name checks approved (that
        misattribution, the severe part, is what ``digest_read`` closes).
        Disclosed, not fixed, in design section 7: the same "detected, not
        prevented" residual ``windows_privacy.read_private_file`` already
        accepts elsewhere in this codebase.
        """
        if state_root is None:
            return {"ok": False, "error": "local_first_unavailable"}
        path = args.get("path")
        task_type = args.get("task_type")
        offset_arg = args.get("offset")
        fields = tuple(args.get("fields") or ())
        priority = args.get("priority", "interactive")
        idempotency_key = args.get("idempotency_key")
        if (not isinstance(path, str) or not path or not os.path.isabs(path)
                or task_type not in localfirst.DIGEST_TASK_TYPES):
            return {"ok": False, "error": "digest_path_refused:input_invalid"}
        if queue.backend_id == "gemma_certified" and task_type == "extract":
            return {"ok": False, "error": f"digest_task_refused:{UNSUPPORTED_KIND_REASON}"}
        if task_type not in queue.allowed_task_types:
            return {"ok": False, "error": f"digest_task_refused:{UNSUPPORTED_KIND_REASON}"}
        if queue.quality_disabled(task_type):
            return {"ok": False, "error": "digest_task_refused:quality_disabled", "reason": "quality_disabled"}
        if os.path.islink(path):
            return {"ok": False, "error": "digest_path_refused:symlink"}
        try:
            if not os.path.isfile(path):
                return {"ok": False, "error": "digest_path_refused:not_a_regular_file"}
        except OSError as exc:
            return {"ok": False, "error": f"digest_path_refused:{type(exc).__name__}"}
        real_path = os.path.realpath(path)
        local_queue_root = str(getattr(queue, "root", "") or "")
        if _under_any(real_path, (state_root, local_queue_root, *protected)):
            return {"ok": False, "error": "digest_path_refused:protected_or_state_path"}
        repo_root = gate.repo_key(real_path)
        if repo_root is None:
            return {"ok": False, "error": "digest_path_refused:not_in_a_repository"}
        try:
            policy = autoroute.load_policy(state_root)
        except autoroute.PolicyError as exc:
            return {"ok": False, "error": f"digest_path_refused:policy_unreadable:{type(exc).__name__}"}
        if not policy.local_first.enabled:
            return {"ok": False, "error": "digest_path_refused:local_first_disabled"}
        repo_policy = policy.for_repo(repo_root)
        if not repo_policy.mechanical_ok or repo_policy.classification not in autoroute.LOCAL_CLASSIFICATIONS:
            return {"ok": False, "error": "digest_path_refused:repo_not_mechanical_ok"}
        globs = localfirst.effective_globs(repo_policy, policy.local_first)
        if not localfirst.matches_any(real_path, repo_root, globs):
            # The read gate falls back from a disabled certified pilot to
            # summarize. Honor that same operator-selected file boundary.
            selected = localfirst.file_task_for_path(
                real_path, repo_root, repo_policy, policy.local_first,
                allowed_pilot_tasks=queue.allowed_task_types & {"extract", "classify"}
                if queue.backend_id == "gemma_certified" else frozenset(),
                disabled_tasks=quality.disabled_types(queue.state_root, queue.backend_id))
            if task_type != "summarize" or selected is None or selected[0] != "summarize":
                return {"ok": False, "error": "digest_path_refused:no_glob_match"}
        try:
            instruction = localfirst.render_instruction(
                task_type, max_chars=policy.local_first.digest_max_output_chars, fields=fields)
        except localfirst.TemplateError as exc:
            return {"ok": False, "error": f"digest_task_refused:{exc}"}
        # Gemma's certified adapter accepts no arbitrary digest template. An
        # absent instruction selects its fixed, attested summarize prompt.
        # Keep the effective prompt in the idempotency binding, but omit the
        # instruction key on the wire so a template cannot reach the child.
        params = {"instruction": instruction}
        if queue.backend_id == "gemma_certified":
            instruction = gemma_child.CERTIFIED_SUMMARIZE_INSTRUCTION
            params = {}
        # A single call determines the window from the file's live size and
        # reads exactly that window through the one descriptor it opens --
        # deliberately not a separate os.stat(real_path) followed by
        # read_window(real_path, ...): that shape stats and reads the name
        # twice, and a caller who can replace the file in between gets a
        # receipt for the file it validated while the job actually carries
        # the replacement's bytes (found by an adversarial review; see
        # localfirst.digest_read's docstring).
        try:
            (text, decode_replacements, size, mtime_ns,
             computed_offset, window_bytes) = localfirst.digest_read(real_path, offset_arg)
        except localfirst.WindowError as exc:
            return {"ok": False, "error": f"digest_window_refused:{exc}"}
        except localfirst.WindowReadError as exc:
            return {"ok": False, "error": f"digest_read_refused:{exc}"}
        window_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # The fixed instruction is part of the idempotency binding.  It is
        # operator-owned, but retaining it here keeps any future digest task
        # template from silently sharing an unrelated result.
        instruction_sha256 = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        idem = idempotency_key or f"digest:{caller}:{task_type}:{window_sha256}:{instruction_sha256}{at_level}"
        # Every purpose="work" call requires a checkpoint now. This mints
        # and consumes its own, keyed by the same deterministic identity
        # (``idem``) already derived above from the window and instruction
        # this call already read -- the "digest path may mint internally
        # from the already-read content" case, never a second content
        # channel: the checkpoint itself carries only the byte/line metrics,
        # never ``text``.
        nonblank_lines = sum(1 for line in text.splitlines() if line.strip())
        # File digests retain their original byte/line floor. The short
        # coordinator-chore exemption applies to work_route_local and inline
        # output, not to arbitrary small files selected for digesting.
        digest_intake = AutomaticIntake(
            queue, policy=replace(intake.policy, allow_short_chores=False), clock=intake.clock)
        try:
            checkpoint = digest_intake.checkpoint(
                task_id=idem, task_type=task_type, classification=repo_policy.classification,
                caller=caller, input_bytes=len(text.encode("utf-8")), nonblank_lines=nonblank_lines,
                risk_flags=[], idempotency_key=idem)
            intake_result = digest_intake.route(
                task_type=task_type, input=text, params=params,
                priority=priority, classification=repo_policy.classification, caller=caller,
                purpose="work", checkpoint_id=checkpoint["checkpoint_id"])
        except (AdmissionError, TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}
        if intake_result.get("decision") != "local":
            # A normal outcome, not an error: the intake refused (too small,
            # a prohibited flag), and there is nothing further to record.
            return {"ok": True, **intake_result}
        job_id = intake_result.get("job_id")
        receipt = localfirst.write_digest_receipt(
            state_root, path=real_path, repo=repo_root, size=size, mtime_ns=mtime_ns,
            offset=computed_offset, window_bytes=window_bytes, window_sha256=window_sha256,
            decode_replacements=decode_replacements, task_type=task_type,
            classification=repo_policy.classification, caller=caller,
            job_id=job_id or "", intake_receipt_id=intake_result.get("receipt_id", ""))
        if job_id:
            localfirst.record_digest_job(
                state_root, job_id, max_output_chars=policy.local_first.digest_max_output_chars)
        try:
            localfirst.retire_digest_intent(
                state_root, real_path, binding={"path": real_path, "size": size, "mtime_ns": mtime_ns})
        except OSError:
            # The digest itself already succeeded; a tidy-up failure is not
            # a reason to report this call as failed.
            pass
        return {"ok": True, "job_id": job_id, "receipt_id": intake_result.get("receipt_id"),
                "deduplicated": intake_result.get("deduplicated", False),
                "digest_receipt_created_at": receipt["created_at"],
                "window": {"offset": computed_offset, "bytes": window_bytes, "sha256": window_sha256},
                "classification": repo_policy.classification, "next_call": "work_result"}

    def certified_file(args: dict[str, Any], task_type: str) -> dict[str, Any]:
        """Submit an operator-selected certified task, bound to a stable file.

        This intentionally has no caller task, classification, instruction, or
        extraction field selection.  Extract documents are split before the
        queue call, and each is subsequently delegated independently by the
        adapter.
        """
        if state_root is None:
            return {"ok": False, "error": "local_first_unavailable"}
        if queue.quality_disabled(task_type):
            return {"ok": False, "error": f"{task_type}_path_refused:quality_disabled", "reason": "quality_disabled"}
        path, priority = args.get("path"), args.get("priority", "interactive")
        if not isinstance(path, str) or not path or not os.path.isabs(path) or os.path.islink(path):
            return {"ok": False, "error": f"{task_type}_path_refused:input_invalid"}
        real_path = os.path.realpath(path)
        if _under_any(real_path, (state_root, str(getattr(queue, "root", "")), *protected)):
            return {"ok": False, "error": f"{task_type}_path_refused:protected_or_state_path"}
        repo_root = gate.repo_key(real_path)
        if repo_root is None:
            return {"ok": False, "error": f"{task_type}_path_refused:not_in_a_repository"}
        try:
            policy = autoroute.load_policy(state_root)
            with open(real_path, "rb") as handle:
                before = os.fstat(handle.fileno())
                task_cap = (queue.caps.max_input_bytes if task_type == "extract"
                            else QueueCaps().max_input_bytes)
                if before.st_size > task_cap:
                    return {"ok": False, "error": f"{task_type}_path_refused:input_too_large"}
                raw = handle.read()
                after = os.fstat(handle.fileno())
        except (OSError, autoroute.PolicyError) as exc:
            return {"ok": False, "error": f"{task_type}_path_refused:{type(exc).__name__}"}
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            return {"ok": False, "error": f"{task_type}_path_refused:file_changed"}
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"ok": False, "error": f"{task_type}_path_refused:not_utf8"}
        repo_policy = policy.for_repo(repo_root)
        globs = repo_policy.extract_globs if task_type == "extract" else repo_policy.classify_globs
        if (not policy.local_first.enabled or not repo_policy.mechanical_ok
                or repo_policy.classification not in autoroute.LOCAL_CLASSIFICATIONS
                or "local" not in repo_policy.allowed_routes
                or not localfirst.matches_any(real_path, repo_root, globs)):
            return {"ok": False, "error": f"{task_type}_path_refused:policy"}
        if task_type not in queue.allowed_task_types:
            return {"ok": False, "error": f"{task_type}_path_refused:{UNSUPPORTED_KIND_REASON}"}
        preflight_sha = hashlib.sha256(raw).hexdigest()
        if task_type == "extract":
            separator = repo_policy.extract_document_separator
            if separator is None:
                documents_text = [text]
            else:
                documents_text, current = [], []
                for line in text.splitlines(keepends=True):
                    if line.rstrip("\r\n") == separator:
                        documents_text.append("".join(current))
                        current = []
                    else:
                        current.append(line)
                documents_text.append("".join(current))
            documents = [{"id": f"{preflight_sha}:{number}", "text": value}
                         for number, value in enumerate(documents_text)]
            params: dict[str, Any] = {"documents": documents}
            task_input = json.dumps(documents, ensure_ascii=True, separators=(",", ":"))
        else:
            params, task_input = {}, text
        nonblank = sum(1 for line in task_input.splitlines() if line.strip())
        idem = f"{task_type}:{caller}:{preflight_sha}{at_level}"
        try:
            checkpoint = intake.checkpoint(task_id=idem, task_type=task_type,
                classification=repo_policy.classification, caller=caller,
                input_bytes=len(task_input.encode()), nonblank_lines=nonblank,
                risk_flags=[], idempotency_key=idem)
            routed = intake.route(task_type=task_type, input=task_input, params=params,
                priority=priority, classification=repo_policy.classification, caller=caller,
                purpose="work", checkpoint_id=checkpoint["checkpoint_id"])
            # Detect a replacement after the preflight/read and before this
            # tool returns a route that claims to represent the file.
            with open(real_path, "rb") as handle:
                returned_sha = hashlib.sha256(handle.read()).hexdigest()
        except (AdmissionError, TypeError, ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}
        if returned_sha != preflight_sha:
            if routed.get("job_id"):
                try:
                    queue.cancel(routed["job_id"])
                except (JobNotFound, OSError, ValueError):
                    pass
            return {"ok": False, "error": f"{task_type}_path_refused:file_changed"}
        job_id = routed.get("job_id")
        try:
            localfirst.write_digest_receipt(
                state_root, path=real_path, repo=repo_root, size=before.st_size,
                mtime_ns=before.st_mtime_ns, offset=0, window_bytes=len(raw),
                window_sha256=preflight_sha, decode_replacements=0, task_type=task_type,
                classification=repo_policy.classification, caller=caller, job_id=job_id or "",
                intake_receipt_id=routed.get("receipt_id", ""))
            if job_id:
                localfirst.record_digest_job(state_root, job_id,
                    max_output_chars=policy.local_first.digest_max_output_chars)
            localfirst.retire_digest_intent(state_root, real_path,
                binding={"path": real_path, "size": before.st_size, "mtime_ns": before.st_mtime_ns})
        except OSError:
            pass
        return {"ok": True, **routed, "file_sha256": preflight_sha, "next_call": "work_result"}

    def work_result(args: dict[str, Any]) -> dict[str, Any]:
        result = call(queue.result, args)
        if state_root and result.get("ok") and result.get("ready"):
            job_id = args.get("job_id", "")
            max_chars = localfirst.digest_job_max_output_chars(state_root, job_id)
            if max_chars is not None:
                payload = result.get("result")
                output = payload.get("output") if isinstance(payload, dict) else None
                text = output.get("text") if isinstance(output, dict) else None
                if isinstance(text, str):
                    char_count = len(text)
                    truncated = char_count > max_chars
                    if truncated:
                        output["text"] = text[:max_chars]
                    output["output_char_count"] = char_count
                    output["output_truncated"] = truncated
        return result

    log_triage_chore = ("log_triage for test/CI logs (retain pass/fail and failing test names); "
                        if "log_triage" in queue.allowed_task_types else "")
    tools = {
        "work_checkpoint": {
            "description": ("Record a content-free checkpoint: bounded task id, task type, "
                            "classification, UTF-8 byte count, nonblank-line count and risk "
                            "flags, plus the deterministic eligibility decision those metrics "
                            "produce. Carries no document text and no content hash. A later "
                            "work_route_local or work_digest_file call that already holds the "
                            "content validates it against this checkpoint's exact metrics."),
            "inputSchema": checkpoint_schema,
            "handler": lambda args: call(intake.checkpoint, {
                "risk_flags": [], "idempotency_key": None, **args, "caller": caller}),
        },
        "work_checkpoint_no_eligible_unit": {
            "description": ("Record, append-only, that a search for local mechanical work found "
                            "no eligible unit. Distinct from a refusal: no content was declared "
                            "and none is invented. Only needed when local work was asked for. "
                            "Counted separately by work_checkpoint_audit."),
            "inputSchema": no_eligible_unit_schema,
            "handler": lambda args: call(intake.checkpoint, {
                "idempotency_key": None, **args, "caller": caller,
                "input_bytes": 0, "nonblank_lines": 0, "risk_flags": [], "no_eligible_unit": True}),
        },
        "work_checkpoint_audit": {
            "description": ("Content-free aggregate checkpoint counts: total, eligible, "
                            "dispatched, no_eligible_unit, and refusals grouped by a fixed, "
                            "closed set of reasons. Exposes no task id and no content hash."),
            "inputSchema": empty,
            "handler": lambda args: call(intake.audit, {}),
        },
        "work_route_local": {
            "description": (f"Send bounded mechanical text to the local model when the user asks for local work: "
                            f"{log_triage_chore}summarize for a short factual summary. "
                            "Those two may be short; other kinds keep a size floor. "
                            "Pass a prior work_checkpoint checkpoint_id for the same unit, or omit it and this call "
                            "creates the checkpoint automatically. Keep true classification and risk flags. "
                            "Certified backend contracts and opt-ins still apply. Review local output; "
                            "if doing the chore in cloud, record work_chore_waiver against the checkpoint. "
                            "Never falls back to cloud."),
            "inputSchema": route, "handler": route_local,
        },
        "work_chore_waiver": {
            "description": ("Record an explicit cloud-done coordinator chore against its checkpoint. "
                            "Needed only when local work was asked for and a log summary, execution "
                            "result summary or fact-based change draft is done in cloud instead. Records accounting only; grants no "
                            "cloud permission and never invokes a fallback. Unrouted checkpoints "
                            "without a waiver appear as unaccounted in local-status --work-split."),
            "inputSchema": _schema({
                "checkpoint_id": {"type": "string", "minLength": 1},
                "reason": {"type": "string", "enum": sorted(CHORE_WAIVER_REASONS)},
            }, ["checkpoint_id", "reason"]),
            "handler": lambda args: call(intake.waive_chore, {**args, "caller": caller}),
        },
        "work_digest_file": {
            "description": ("Digest a mechanical artifact (a log or captured test output) the "
                            "operator's policy has marked eligible, before reading it in full. "
                            "The classification and the instruction are the operator's policy and "
                            "a fixed template, never the caller's; satisfies a delegation-first "
                            "gate local_digest_required denial or runs ahead of one."),
            "inputSchema": digest, "handler": digest_file,
        },
        "work_status": {
            "description": "Read local worker job status without reading its result.",
            "inputSchema": job, "handler": lambda args: call(queue.status, args),
        },
        "work_result": {
            "description": "Read a terminal local draft and disposition. The draft remains untrusted until reviewed. A digest job's output is truncated to the policy's digest_max_output_chars, with output_truncated set.",
            "inputSchema": job, "handler": work_result,
        },
        "work_feedback": {
            "description": "Record one immutable usefulness outcome for completed production work. "
                           "Give a reason when the outcome is reworked or discarded.",
            "inputSchema": feedback, "handler": lambda args: call(queue.feedback, args),
        },
        "stage_register": {
            "description": "Register one durable stage and its permitted routes before claiming it.",
            "inputSchema": register,
            "handler": lambda args: stage_call(router.register, args, register, reserve=True),
        },
        "stage_claim": {
            "description": "Claim one registered stage on the first fresh eligible route. Paid fallback is never available.",
            "inputSchema": claim_assign,
            "handler": claim_stage,
        },
        "stage_renew": {
            "description": "Renew a stage lease only for its current owner and revision.",
            "inputSchema": claim,
            "handler": lambda args: stage_call(router.renew, args, claim, reserve=True),
        },
        "stage_complete": {
            "description": "Mark an owned stage complete using the current owner and revision.",
            "inputSchema": complete,
            "handler": lambda args: stage_call(router.complete, args, complete),
        },
        "stage_status": {
            "description": "Read one stage's ownership, route, state and revision.",
            "inputSchema": status, "handler": lambda args: stage_call(router.get, args, status),
        },
        "orchestration_status": {
            "description": "Read aggregate stage, capacity and local queue status. Contains no task content.",
            "inputSchema": empty,
            "handler": lambda args: {"ok": True, "caller": caller,
                                      "stages": router.report(),
                                      "local_queue": queue.state_report(),
                                      "disabled_for_quality": sorted(quality.disabled_types(queue.state_root, queue.backend_id)),
                                      "execution_queue": execution.state_report() if execution else {"disabled": 1},
                                      "execution_lanes": execution.lane_status() if execution else {},
                                      **(execution.wait_report() if execution else {}),
                                      "execution_worker": revision.read_record(
                                          str(execution.root / "execution-worker-status.json"))
                                      | {"state": execution.worker_state()}
                                      if execution else {"code_revision": "unavailable", "code_stale": True},
                                      **(revision_status() if revision_status is not None else {})},
        },
    }
    decide = _schema({
        **identity, "owner_id": {"type": "string"},
        "stage_revision": {"type": "integer", "minimum": 0},
        "repo": {"type": "string"},
        "reason": {"type": "string", "maxLength": gate.MAX_REASON},
        "ttl_seconds": {"type": "integer", "minimum": gate.MIN_TTL_SECONDS,
                        "maximum": gate.MAX_TTL_SECONDS},
    }, ["item_id", "stage", "owner_id", "stage_revision", "repo", "reason"])

    def decide_routing(args: dict[str, Any]) -> dict[str, Any]:
        if state_root is None:
            return {"ok": False, "error": "routing_receipts_unavailable"}
        try:
            current = router.get(args.get("item_id"), args.get("stage"))
            if (current["state"] != "owned" or current["owner_id"] != args.get("owner_id")
                    or current["revision"] != args.get("stage_revision")
                    or router.superseded(current["item_id"], current["stage"])):
                raise RoutingError("execution_stage_binding_invalid")
            if gate.handoff_has_no_builder(caller, current["owner_route"]):
                raise RoutingError(delegation.BUILD_UNAVAILABLE_ON_WINDOWS)
            # The same lock the gate holds while it decides, so a hand-made
            # receipt never lands between the gate's decision and its read.
            with gate.decision_lock(state_root, args.get("repo")):
                receipt = gate.record_decision(
                    state_root, caller=caller, stage_record=current, repo=args.get("repo"),
                    reason=args.get("reason"), ttl_seconds=args.get("ttl_seconds", 4 * 3600),
                    clock=router.clock)
            return {"ok": True, "receipt": receipt}
        except (RoutingError, TypeError, ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}

    tools["routing_decide"] = {
        "description": ("Record the routing decision for an owned stage as a durable receipt for "
                        "one repository. The delegation-first gate lets a client edit that "
                        "repository only while a fresh receipt names its route. Requires the "
                        "same stage binding as execution_dispatch."),
        "inputSchema": decide, "handler": decide_routing,
    }
    # Do not advertise a pilot task merely because the installed backend can
    # execute it.  Its presence is the operator's explicit activation.
    if queue.backend_id == "gemma_certified" and "extract" in queue.allowed_task_types:
        tools["work_extract_file"] = {
            "description": "Extract certified records from a policy-matched file. Task and classification come only from operator policy.",
            "inputSchema": certified_file_schema,
            "handler": lambda args: certified_file(args, "extract"),
        }
    if queue.backend_id == "gemma_certified" and "classify" in queue.allowed_task_types:
        tools["work_classify_file"] = {
            "description": "Classify each line of a policy-matched file. Task and classification come only from operator policy.",
            "inputSchema": certified_file_schema,
            "handler": lambda args: certified_file(args, "classify"),
        }
    if execution is not None:
        selection_fields = {
            "model": {"type": "string", "default": "auto",
                      "description": "Pin a model or use auto for subscription dispatch."},
            "effort": {"type": "string", "default": "auto",
                       "description": "Pin effort or use auto for the work profile."},
            "work_profile": _schema({
                "kind": {"type": "string", "enum": list(config.WORK_KINDS)},
                "difficulty": {"type": "string", "enum": list(config.DIFFICULTIES)},
            }, ["kind", "difficulty"]),
        }
        stage_fields = {
            "item_id": {"type": "string",
                        "description": "Leave out item_id, stage, owner_id and stage_revision unless you "
                                       "already hold a stage; then give all four."},
            "stage": {"type": "string"}, "owner_id": {"type": "string"},
            "stage_revision": {"type": "integer", "minimum": 0},
        }

        def held_stage(args: dict[str, Any]) -> dict[str, Any]:
            """The stage this request names, or {} when it names none."""
            if all(args.get(name) is None for name in stage_fields):
                return {}
            return router.require_live_execution_binding(
                args.get("item_id"), args.get("stage"), owner_id=args.get("owner_id"),
                route=args.get("provider"), revision=args.get("stage_revision"))

        dispatch = _schema({
            "provider": {"type": "string", "enum": ["claude", "codex", "gemini", "aider"]},
            "repo": {"type": "string"}, "brief": {"type": "string"},
            "base": {"type": "string"},
            **selection_fields,
            "resume_session_id": {"type": "string", "maxLength": 256,
                                  "description": "Existing Gemini session ID to resume via --conversation."},
            "parent_job_id": {"type": "string", "maxLength": 64,
                              "description": "Prior execution job_id whose Gemini session context should be resumed."},
            "target_branch": {"type": "string", "maxLength": 256,
                              "description": "Target branch for active-session/worktree conflict detection."},
            "verify_argv": {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
                            "description": "Explicit commands win. Omitted/empty Codex or Gemini build checks use .agent-bridge-verification.json; missing defaults are visible as verification_default: none in the receipt."},
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 7200},
            "verify_timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
            "cleanup_timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300},
            "total_timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 14400},
            "paid_fallback": {"type": "boolean"},
            "idempotency_key": {"type": "string", "maxLength": 256},
            **stage_fields,
        }, ["provider", "repo", "brief", "base"])

        def dispatch_execution(args: dict[str, Any]) -> dict[str, Any]:
            # classification is deliberately not a caller-supplied field (it
            # was removed from the schema above, not merely ignored): the
            # operator's routing-policy.json names the truth for a repo, the
            # same reasoning work_digest_file's own docstring states ("no
            # assistant-supplied classification ... ever reaches the local
            # model"). An adversarial review found this handler previously
            # took the caller's own "classification" argument at face value
            # and forwarded it straight to execution.submit, whose own check
            # only validates that the string is a member of a fixed set, not
            # that it is the actual classification of this repository -- a
            # caller could declare "synthetic" for a repository the operator
            # classified internal_nonclient and dispatch it to a peer's cloud
            # CLI anyway. allowed_routes and route_classifications are also
            # re-checked live here, not merely trusted from the stage's
            # original routing decision: the operator's policy can change
            # after a stage is claimed, and the gate's own read/write checks
            # already re-verify live rather than trust a receipt at face
            # value (gate.judge's stage re-check is the same reasoning).
            if delegation.is_windows():
                return {"ok": False, "error": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}
            if state_root is None:
                return {"ok": False, "error": "execution_dispatch_unavailable:no_state_root"}
            try:
                provider = args.get("provider")
                current = held_stage(args)
                try:
                    policy = autoroute.load_policy(state_root)
                except (OSError, ValueError, autoroute.PolicyError) as exc:
                    # autoroute.py's own open() only catches FileNotFoundError
                    # (an absent policy is the retain-everything default, not
                    # an error); a genuinely unreadable file (chmod 000, or a
                    # directory where the policy should be) raises a plain
                    # OSError that PolicyError alone would not catch here, and
                    # nothing enclosing this call catches it either -- it
                    # would otherwise escape as server.py's generic
                    # "internal_error" instead of this refusal, the same
                    # OSError autodecide.ensure_decision already guards
                    # against around the identical load call.
                    return {"ok": False, "error":
                            f"execution_dispatch_refused:policy_unreadable:{type(exc).__name__}"}
                named_repo = args.get("repo")
                if not isinstance(named_repo, str) or not Path(named_repo).is_absolute():
                    return {"ok": False, "error": "repo_and_brief_must_be_absolute"}
                args = {**args, "repo": autoroute.disk_path(named_repo)}
                access = policy.for_explicit_repo(args["repo"])
                refusal = access.refusal(provider, _execution_route_classifications(policy, execution, provider))
                if refusal:
                    return {"ok": False,
                            "error": "execution_dispatch_refused:classification_not_eligible_for_route",
                            **refusal}
                repo_policy = access.entry
                # Models the operator keeps for themselves. Deliberately no
                # bypass argument: a flag an assistant can set is not a
                # reservation, it is a spelling of the same choice. The only
                # way through is the operator editing their own policy file,
                # and that edit IS the operator's request -- the semantics
                # asked for is recommend it freely, never select it alone.
                #
                # What makes that edit the operator's alone is the immutable
                # flag on the policy file, not this module and not the gate;
                # see Policy.reserved_models. Unflagged, this check still
                # refuses the obvious path but does not survive an assistant
                # that decides to edit the list first.
                #
                # This is the early refusal, not the boundary. It exists here
                # because this is where an agent can be told which
                # reservation it hit, in words it reads. The rule itself is
                # enforced again in ExecutionQueue.submit, which is where a
                # job is actually created and which every caller goes
                # through, not just this one. A cross-provider review made
                # that point and it was right: a check at one caller is a
                # convention.
                reserved = autoroute.reserved_model_match(
                    args.get("model"), policy.reserved_models)
                if args.get("model") != "auto" and reserved is not None:
                    return {"ok": False, "error":
                            f"execution_dispatch_refused:model_reserved_to_operator:{reserved}"}
                router.require_execution_presence(provider)
                result = call(execution.submit, {
                    "verify_argv": None, "timeout_seconds": 900,
                    "verify_timeout_seconds": None, "cleanup_timeout_seconds": 60,
                    "total_timeout_seconds": None,
                    "paid_fallback": False, "idempotency_key": None,
                    **args, "kind": "execution", "head": None, "author_provider": None,
                    "stage_assignment": current.get("assignment"),
                    "check_active_sessions": True, "reserved_models": policy.reserved_models,
                    "classification": repo_policy.classification, "caller": caller,
                    "client_derived_admitted": repo_policy.classification == "client_derived"})
            except (RoutingError, TypeError, ValueError) as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}
            if result.get("error") == "model_unavailable":
                result["error"] = "execution_dispatch_refused:model_unavailable"
            if result.get("ok") and state_root is not None and current:
                # The gate wrote a dispatch intent when it routed this
                # repository away from its caller. The job now exists, so the
                # intent is met: retiring it here is what keeps the audit's
                # "routed but never dispatched" column meaningful instead of
                # every satisfied intent sitting in it forever.
                try:
                    # Bound to this exact job. Keyed on the repository alone,
                    # any owned stage in it could retire the intent for the
                    # stage that was actually refused, and the audit's
                    # "routed but never dispatched" column would record the
                    # unhonoured routing as met.
                    # Looked up by the caller's own spelling, which is what the
                    # gate saw when it wrote the intent.
                    autodecide.clear_intent(
                        state_root, named_repo, clock=router.clock,
                        binding={"route": current["owner_route"],
                                 "item_id": current["item_id"],
                                 "stage": current["stage"],
                                 "owner_id": current["owner_id"],
                                 "stage_revision": current["revision"]})
                except (OSError, ValueError, KeyError):
                    # A job was accepted. Failing the dispatch because its
                    # bookkeeping could not be tidied would be the worse
                    # outcome; the audit reports the stale intent instead.
                    pass
            return result

        gemini_sessions_schema = _schema({
            "repo": {"type": "string"},
            "branch": {"type": "string"},
            "base": {"type": "string"},
            "item_id": {"type": "string"},
        }, ["repo"])

        def discover_gemini(args: dict[str, Any]) -> dict[str, Any]:
            if set(args) - set(gemini_sessions_schema["properties"]):
                return {"ok": False, "error": "unknown_argument"}
            repo_arg = args.get("repo")
            if not isinstance(repo_arg, str) or not repo_arg.strip():
                return {"ok": False, "error": "repo_invalid"}
            agy_bin = None
            try:
                from .. import config as bridge_config, preflight as bridge_preflight
                agy_bin = bridge_preflight.resolve_executable(bridge_config.load(), "gemini")
            except (OSError, ValueError):
                agy_bin = None
            report = gemini_sessions.discover_antigravity_sessions(
                repo=repo_arg,
                branch=args.get("branch"),
                base=args.get("base"),
                item_id=args.get("item_id"),
                agy_bin=agy_bin,
                state_root=state_root,
            )
            report["antigravity_gui_sessions"] = [
                s for s in report["antigravity_gui_sessions"] if s.get("matches_repo")
            ]
            reg_ids = {s.get("session_id") for s in report["registered_sessions"] if s.get("session_id")}
            report["agy_cli_sessions"] = [
                s for s in report["agy_cli_sessions"] if s.get("id") in reg_ids
            ]
            conflict = gemini_sessions.check_active_conflict(
                state_root,
                repo_arg,
                base=args.get("base"),
                target_branch=args.get("branch"),
                item_id=args.get("item_id"),
                agy_bin=agy_bin,
            )
            return {"ok": True, **report, "active_conflict": conflict}

        tools.update({
            "gemini_sessions": {
                "description": "Discover active Antigravity GUI sessions, resumable agy CLI sessions, and Gemini worktree progress/conflicts before dispatching.",
                "inputSchema": gemini_sessions_schema,
                "handler": discover_gemini,
            },
            "execution_dispatch": {
                "description": "Queue implementation on a bounded subscription harness or explicitly on paid aider (non-client only). "
                               "No stage is needed. "
                               "No paid fallback, apply, commit, push or merge. The classification dispatched "
                               "comes from the operator's project access policy, never "
                               "a caller-supplied value; a repository or route the policy does not admit is "
                               "refused, whatever this call claims.",
                "inputSchema": dispatch,
                "handler": dispatch_execution,
            },
            "execution_status": {
                "description": "Read durable execution state without task or model output.",
                "inputSchema": job,
                "handler": lambda args: call(execution.status, args),
            },
            "execution_result": {
                "description": "Read a terminal harness receipt. Returned patches remain unapplied and require review.",
                "inputSchema": job,
                "handler": lambda args: call(execution.result, args),
            },
            "execution_cancel": {
                "description": "Take a job or review you sent out of the queue before it starts. "
                               "Use the owner_id you sent it with. A job that has started, or "
                               "that another chat sent, is left alone.",
                "inputSchema": _schema({"job_id": {"type": "string"}, "owner_id": {"type": "string"}},
                                       ["job_id", "owner_id"]),
                "handler": lambda args: call(
                    lambda **kwargs: execution.cancel(caller=caller, **kwargs), args),
            },
        })
        review_dispatch_schema = _schema({
            "provider": {"type": "string", "enum": ["codex", "gemini"]},
            "repo": {"type": "string"}, "brief": {"type": "string"},
            "base": {"type": "string"}, "head": {"type": "string"},
            **selection_fields,
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 7200},
            "idempotency_key": {"type": "string", "maxLength": 256},
            "author_provider": {"type": "string", "enum": ["claude", "codex", "gemini", "local"],
                                "description": "Who wrote the change. Only needed when its commits do not say."},
            **stage_fields,
        }, ["provider", "repo", "brief", "base", "head"])

        def dispatch_review(args: dict[str, Any]) -> dict[str, Any]:
            if delegation.is_windows():
                return {"ok": False, "error": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}
            if state_root is None:
                return {"ok": False, "error": "review_dispatch_unavailable:no_state_root"}
            try:
                provider = args.get("provider")
                try:
                    current = held_stage(args)
                except RoutingError as exc:
                    if str(exc) == "execution_stage_binding_invalid":
                        raise RoutingError("review_stage_binding_invalid") from None
                    raise
                author = current.get("author_route")
                # A named author counts even when the stage names another one.
                if provider in (author, args.get("author_provider")):
                    return {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
                try:
                    policy = autoroute.load_policy(state_root)
                except (OSError, ValueError) as exc:
                    return {"ok": False, "error": f"review_dispatch_refused:policy_unreadable:{type(exc).__name__}"}
                named_repo = args.get("repo")
                if not isinstance(named_repo, str) or not Path(named_repo).is_absolute():
                    return {"ok": False, "error": "repo_and_brief_must_be_absolute"}
                args = {**args, "repo": autoroute.disk_path(named_repo)}
                access = policy.for_explicit_repo(args["repo"])
                refusal = access.refusal(provider, _execution_route_classifications(policy, execution, provider))
                if refusal:
                    return {"ok": False, "error": "review_dispatch_refused:classification_not_eligible_for_route",
                            **refusal}
                repo_policy = access.entry
                base_sha, head_sha = _commit(args["repo"], args["base"]), _commit(args["repo"], args["head"])
                if base_sha is None or head_sha is None:
                    return {"ok": False, "error": "review_dispatch_refused:range_invalid"}
                args = {**args, "base": base_sha, "head": head_sha}
                # Bind the dispatch to resolved commits only after the full
                # evidence range can be computed.  The harness computes it
                # again from those immutable SHA values before invoking Codex.
                try:
                    review_range = codex_review.compute_range(Path(args["repo"]), base_sha, head_sha)
                    if provider == "codex":
                        codex_review.check_codex_range(
                            Path(args["repo"]), review_range, _brief_to_measure(args.get("brief")),
                            client_derived=repo_policy.classification == "client_derived")
                except codex_review.ReviewTooLarge as exc:
                    return {"ok": False, "error": "review_dispatch_refused:review_too_large", "detail": str(exc)}
                except (OSError, ValueError, codex_review.TaskError):
                    return {"ok": False, "error": "review_dispatch_refused:range_invalid"}
                if author is None:
                    signed = _trailer_authors(args["repo"], review_range["merge_base"], head_sha)
                    named = args.get("author_provider")
                    if named is not None and signed is not None:
                        # Naming somebody else never hides what the commits say.
                        if provider in {named, *signed}:
                            return {"ok": False,
                                    "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
                        if signed and named not in signed:
                            return {"ok": False,
                                    "error": "review_dispatch_refused:author_provider_differs_from_commits"}
                        author = named
                    elif signed is not None and len(signed) == 1:
                        author = next(iter(signed))
                if author is None:
                    return {"ok": False, "error": "review_dispatch_refused:author_provider_unknown"}
                if author == provider:
                    return {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
                reserved = autoroute.reserved_model_match(args.get("model"), policy.reserved_models)
                if args.get("model") != "auto" and reserved is not None:
                    return {"ok": False, "error": f"review_dispatch_refused:model_reserved_to_operator:{reserved}"}
                if not current:
                    # Claiming a stage checks this; a request without one has not.
                    router.require_execution_presence(provider)
                if hasattr(router, "_db") and hasattr(router, "_ceiling_enforced"):
                    with router._db() as db:
                        if provider in router._ceiling_enforced(db, router.clock()):
                            raise RoutingError("no_fresh_eligible_route")
                result = call(execution.submit, {
                    **args, "caller": caller, "classification": repo_policy.classification,
                    "verify_argv": [], "paid_fallback": False, "kind": "review",
                    "author_provider": author, "stage_assignment": current.get("assignment"),
                    "client_derived_admitted": repo_policy.classification == "client_derived",
                    "reserved_models": policy.reserved_models})
            except (RoutingError, TypeError, ValueError) as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}
            if result.get("error") == "model_unavailable":
                result["error"] = "review_dispatch_refused:model_unavailable"
            return result

        verify_review = _schema({
            "repo": {"type": "string"}, "base": {"type": "string"}, "head": {"type": "string"},
            "receipt": {"type": "string"}, "dispositions": {"type": "string"},
            "job_id": {"type": "string"},
            "chain": {"type": "array", "items": {"type": "string"}},
        }, ["repo", "base", "head", "dispositions"])

        def verify_review_result(args: dict[str, Any]) -> dict[str, Any]:
            try:
                receipt = args.get("receipt")
                job_id = args.get("job_id")
                if (receipt is None) == (job_id is None):
                    return {"ok": False, "error": "provide exactly one receipt or job_id"}
                task_root = None
                if job_id is not None:
                    outer = call(execution.result, {"job_id": job_id})
                    receipt = outer.get("harness", {}).get("review_receipt_path")
                    task_root = execution.root
                    if not isinstance(receipt, str):
                        return {"ok": False, "error": "review receipt path is unavailable"}
                return codex_review.review_verify(
                    repo=Path(args["repo"]), base=args["base"], head=args["head"], receipt=Path(receipt),
                    dispositions=Path(args["dispositions"]),
                    chain=[Path(value) for value in args.get("chain", [])] or None,
                    task_root=task_root or codex_review.DEFAULT_TASK_ROOT)
            except (OSError, ValueError, codex_review.TaskError) as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}

        tools.update({
            "review_dispatch": {
                "description": "Queue a read-only Codex or Gemini review of an explicit commit range. The author provider must differ from the reviewer and is taken from the commits, or from author_provider when they do not say. No stage is needed.",
                "inputSchema": review_dispatch_schema, "handler": dispatch_review,
            },
            "review_result": {
                "description": "Read a terminal read-only review receipt.", "inputSchema": job,
                "handler": lambda args: call(execution.result, args),
            },
            "review_verify": {
                "description": "Verify a review receipt, reviewed head, and dispositions before a merge decision.",
                "inputSchema": verify_review, "handler": verify_review_result,
            },
        })
    return tools
