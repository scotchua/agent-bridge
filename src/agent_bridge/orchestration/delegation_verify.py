"""Live synthetic verification for the automatic-delegation opt-in.

Exercises exactly three synthetic, non-client directions: Codex-to-Claude
bounded execution, Claude-to-Codex bounded execution, and eligible work to
the configured local model. It never applies a patch, commits, pushes,
merges, downloads a model, enables paid API fallback, or admits
client-derived/confidential input. It requires this machine's own signed-in
provider CLIs and a supported platform for the execution harnesses, so it
cannot be exercised from an offline test; ``delegation.validate_evidence``
is what an offline test checks against a fixed, synthetic result document.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import config as bridge_config, preflight, setup_cmd, store
from ..execution import codex_task
from . import delegation
from .config import load as load_orchestration_config
from .execution_queue import (
    ExecutionAdmissionError,
    ExecutionQueue,
    Harnesses,
    SubprocessHarnessExecutor,
    reserve_nothing,
)

SYNTHETIC_BRIEF = (
    "This is a synthetic, non-client verification brief for agent-bridge automatic "
    "delegation. Append exactly one line, the text 'agent-bridge synthetic "
    "verification ok', to a file named VERIFICATION.md in this disposable worktree, "
    "creating the file if it does not exist. Do not read, modify, or reference any "
    "other file. Then reply that the bounded harness executed successfully, and stop.\n"
)
LOCAL_MODEL_INPUT = "\n".join(
    f"Synthetic verification line {i}: agent-bridge automatic delegation local-model check."
    for i in range(1, 16)
) + "\n"
TERMINAL_STATES = frozenset({"complete", "failed", "blocked"})
MAX_DRAIN_ATTEMPTS = 50


def _empty_row(reason: str) -> dict[str, Any]:
    return {"attempted": False, "reason": reason, "state": None, "returncode": None,
            "harness_ok": None, "harness_status": None, "harness_verdict": None,
            "source_classification": None, "worktree_removed": None,
            "permission_to_apply": None, "permission_to_commit": None,
            "permission_to_push": None, "permission_to_merge": None}


def _disposable_repo() -> Path:
    directory = Path(tempfile.mkdtemp(prefix="agent-bridge-delegation-verify-"))
    subprocess.run(["git", "init", "--quiet", str(directory)], check=True, shell=False)
    (directory / "README.md").write_text("synthetic verification fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(directory), "add", "README.md"], check=True, shell=False)
    subprocess.run(["git", "-C", str(directory), "-c", "user.email=verify@example.invalid",
                    "-c", "user.name=agent-bridge-verify", "commit", "--quiet", "-m", "synthetic"],
                   check=True, shell=False)
    return directory


def _verification_queue_root() -> Path:
    """A queue root that exists only for this one synthetic job.

    Never the configured production queue. ``run_once`` selects the oldest
    queued job in whatever root it was given, not the job that was just
    submitted, so draining the production queue here would execute the user's
    real queued work, send it to a provider, and consume its receipt as a side
    effect of an opt-in check. An isolated root makes that structurally
    impossible rather than merely unlikely.
    """

    return Path(tempfile.mkdtemp(prefix="agent-bridge-verify-queue-"))


def _remove_tree(path: Path, *, ignore_errors: bool = False) -> bool:
    """Remove one verifier-owned tree, including read-only Git files on Windows."""

    def make_writable_and_retry(function: Any, blocked_path: str,
                                _error: Any) -> None:
        os.chmod(blocked_path, stat.S_IWRITE)
        function(blocked_path)

    try:
        shutil.rmtree(path, onerror=make_writable_and_retry)
    except OSError:
        if not ignore_errors:
            raise
    return not path.exists()


def select_executor(cfg: Any, *, platform_name: str | None = None,
                    peer_config: bridge_config.Config | None = None) -> tuple[Any, str]:
    """The executor this machine actually dispatches through.

    Windows has none, so every direction is reported with the refusal rather
    than verified against a POSIX harness nobody would run there.
    """

    if delegation.is_windows(platform_name):
        return None, delegation.BUILD_UNAVAILABLE_ON_WINDOWS

    if cfg.execution_queue_root is None:
        return None, "execution_configuration_missing"
    codex = (peer_config or bridge_config.load()).peer("codex")
    try:
        return SubprocessHarnessExecutor(Harnesses(
            codex=cfg.codex_task_executable, claude=cfg.claude_task_executable,
            python=cfg.python_executable,
            claude_config_dir=cfg.claude_config_dir,
            codex_home=codex_task.configured_codex_home(codex.get("codex_home")),
            provider_executable=(None if peer_config is None else
                                 lambda peer: preflight.resolve_executable(peer_config, peer)))), ""
    except ExecutionAdmissionError as exc:
        return None, str(exc) or type(exc).__name__


def _run_direction(executor: Any, _unused_queue_root: Any,
                   *, caller: str, provider: str) -> dict[str, Any]:
    """Submit and drain exactly one synthetic job for one direction.

    Never applies, commits, pushes, or merges: the harness only returns an
    unapplied receipt, and this function does nothing to the disposable
    repository beyond removing it afterward. The queue it drains is created
    here and destroyed here; the configured queue root is deliberately not
    used, and is accepted only so callers do not have to change.
    """
    repo = _disposable_repo()
    brief = repo / ".agent-bridge-verify-brief.txt"
    brief.write_text(SYNTHETIC_BRIEF, encoding="utf-8")
    verify_argv = [["git", "status"]]
    queue_root = _verification_queue_root()
    try:
        # reserve_nothing, deliberately: this queue is created and destroyed
        # here, drains exactly one fixed synthetic job with model="default",
        # and is not a surface anything can steer a model choice through. It
        # also has no cfg to read a policy from.
        queue = ExecutionQueue(queue_root, executor, recover_interrupted=False,
                               model_reserved=reserve_nothing)
        submitted = queue.submit(
            caller=caller, provider=provider, repo=str(repo), brief=str(brief),
            base="HEAD", classification="synthetic", model="default", effort="low",
            item_id="delegation-verify", stage="synthetic-check", owner_id="delegation-verify",
            stage_revision=0, verify_argv=verify_argv, timeout_seconds=300,
            idempotency_key=f"delegation-verify-{caller}-{int(time.time())}")
        job_id = submitted["job_id"]
        for _ in range(MAX_DRAIN_ATTEMPTS):
            if queue.status(job_id)["state"] in TERMINAL_STATES:
                break
            queue.run_once(f"delegation-verify-{caller}")
        receipt = queue.result(job_id)
    except ExecutionAdmissionError as exc:
        _remove_tree(repo, ignore_errors=True)
        _remove_tree(queue_root, ignore_errors=True)
        return _empty_row(str(exc) or type(exc).__name__)
    finally:
        # The receipt is already read; the queue was only ever scaffolding.
        _remove_tree(queue_root, ignore_errors=True)
    removed = _remove_tree(repo, ignore_errors=True)
    harness = receipt.get("harness") or {}
    return {
        "attempted": True, "reason": None, "state": receipt.get("state"),
        "returncode": harness.get("returncode"),
        # The harness's own verdict, carried through rather than re-derived.
        # A zero exit code is a fact about a process; these are the fact about
        # the task, and the evidence gate reads them through the same
        # ``outcome_is_success`` the queue used to set ``state``.
        "harness_ok": harness.get("harness_ok"),
        "harness_status": harness.get("harness_status"),
        "harness_verdict": harness.get("harness_verdict"),
        "source_classification": receipt.get("classification"),
        "worktree_removed": removed,
        "permission_to_apply": receipt.get("permission_to_apply", False),
        "permission_to_commit": receipt.get("permission_to_commit", False),
        "permission_to_push": receipt.get("permission_to_push", False),
        "permission_to_merge": receipt.get("permission_to_merge", False),
    }


#: The one fixed instruction every local-model verification run
#: sends. It matches the certified delegate's own certified summarize
#: prompt (``gemma_child.CERTIFIED_SUMMARIZE_INSTRUCTION``) exactly, so a
#: run against ``gemma_certified`` sends the certified prompt rather than a
#: second, separately-invented one.
_LOCAL_MODEL_INSTRUCTION = "Summarize in one sentence."


def _local_model_params(cfg: Any) -> dict[str, Any]:
    """The params object this check actually sends, matching
    whichever backend ``cfg`` configures rather than a hard-coded provider.

    ``gemma_certified`` accepts no "provider" key at all -- nothing here
    selects Qwen, Apple, or any other route for it -- so it is simply
    omitted for that backend; the private worker keeps sending the explicit
    "auto" it always effectively meant, exercising its own automatic
    Apple/Qwen selection precisely as before.
    """
    params: dict[str, Any] = {"instruction": _LOCAL_MODEL_INSTRUCTION}
    if getattr(cfg, "local_backend", "private_worker") != "gemma_certified":
        params["provider"] = "auto"
    return params


def _local_model_check(cfg: Any) -> dict[str, Any]:
    backend = getattr(cfg, "local_backend", "private_worker")
    if backend != "gemma_certified":
        worker = Path(cfg.worker_executable)
        if worker.name == delegation.NO_WORKER_SENTINEL or not worker.is_file():
            return {"status": "not_configured"}
    from ..localq.service import Service  # deferred: only needed on this path
    # Same isolation as the provider directions, for the same reason:
    # ``service.once()`` runs whatever is queued, and the user's own local
    # queue is not this check's to consume.
    queue_root = Path(tempfile.mkdtemp(prefix="agent-bridge-verify-localq-"))
    try:
        # The private-worker branch keeps the exact three-positional-argument
        # construction this always used, unchanged: existing callers (and
        # tests that substitute a fake ``Service``) keep working without
        # having to know about ``for_config``. Only "gemma_certified" needs
        # that classmethod, to build the certified delegate's own backend.
        service = (Service.for_config(cfg, root=str(queue_root)) if backend == "gemma_certified"
                  else Service(str(queue_root), str(cfg.worker_executable), str(cfg.worker_state)))
        return _local_model_check_in(cfg, service)
    finally:
        shutil.rmtree(queue_root, ignore_errors=True)


def _local_model_check_in(cfg: Any, service: Any) -> dict[str, Any]:
    submitted = service.queue.submit(
        task_type="summarize", input=LOCAL_MODEL_INPUT,
        params=_local_model_params(cfg),
        priority="interactive", classification="synthetic", caller="codex", purpose="test",
        idempotency_key=f"delegation-verify-local-{int(time.time())}")
    job_id = submitted["job_id"]
    for _ in range(MAX_DRAIN_ATTEMPTS):
        if service.queue.status(job_id)["status"] in ("complete", "failed"):
            break
        service.once()
    outcome = service.queue.result(job_id)
    if outcome.get("status") != "complete":
        return {"status": outcome.get("status", "failed"), "detail": outcome.get("error")}
    return {"status": "complete", "source_classification": "synthetic"}


def run(config_path: str, *, callers: tuple[str, ...],
        peer_config: bridge_config.Config | None = None) -> dict[str, Any]:
    cfg = load_orchestration_config(config_path)
    cfg_doc = store.read_json(config_path)
    required = delegation.required_directions_for(callers)
    directions: dict[str, Any] = {d: _empty_row("not_requested") for d in delegation.DIRECTIONS}

    executor, executor_error = select_executor(cfg, peer_config=peer_config)

    for direction in required:
        caller, provider = direction.split("->")
        if executor is None:
            directions[direction] = _empty_row(executor_error or "execution_harness_unavailable")
            continue
        directions[direction] = _run_direction(
            executor, None, caller=caller, provider=provider)

    local_model = _local_model_check(cfg)

    return {
        "verification_profile": delegation.VERIFICATION_PROFILE,
        "effective_config_sha256": delegation.config_sha256(cfg_doc),
        "created_at": store.utc_now(),
        "directions": directions,
        "local_model": local_model,
        "no_patches_applied": True,
        "no_commits": True,
        "no_pushes": True,
        "no_merges": True,
        "no_paid_fallback": True,
        "no_client_data": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live synthetic verification for the automatic-delegation opt-in. "
                    "Never applies, commits, pushes, or merges.")
    # Kept directly on the main parser, and not required here, so the
    # documented invocation (INSTALL.md: no subcommand, --config/--callers/
    # --out) keeps working unchanged. The default branch below enforces that
    # all three are present exactly as ``required=True`` used to.
    parser.add_argument("--config", help="Private orchestration config path.")
    parser.add_argument("--callers",
                        help="Comma-separated subset of codex,claude naming which side is verified.")
    parser.add_argument("--out", help="Durable path for the result artifact.")
    args = parser.parse_args(argv)
    store.set_umask()

    if not args.config or not args.callers or not args.out:
        parser.error("--config, --callers and --out are required")
    callers = tuple(sorted({part.strip() for part in args.callers.split(",") if part.strip()}))
    if not callers or any(c not in ("codex", "claude") for c in callers):
        parser.error("--callers must name codex, claude, or both")
    if not setup_cmd.is_durable(args.out):
        parser.error("--out must be outside temporary directories")
    if delegation.is_windows():
        print(delegation.BUILD_UNAVAILABLE_ON_WINDOWS, file=sys.stderr)
        return 1
    try:
        results = run(args.config, callers=callers)
    except Exception as exc:  # noqa: BLE001 - always leave a durable, honest record
        store.atomic_write_json(args.out, {
            "verification_profile": delegation.VERIFICATION_PROFILE,
            "created_at": store.utc_now(), "error": f"{type(exc).__name__}: {exc}",
        })
        print(f"delegation verification failed: {exc}", file=sys.stderr)
        return 1
    store.atomic_write_json(args.out, results)
    print(f"wrote {args.out}")
    cfg_doc = store.read_json(args.config)
    if cfg_doc.get("local_backend") == "gemma_certified":
        # ``orchestration.config.load`` already required every gemma_*
        # path to exist before this config could load at all, so the local
        # lane is unconditionally required and there is no
        # "not_configured" state for it to have.
        local_required = True
    else:
        worker_path = cfg_doc.get("worker_executable", "")
        local_required = (isinstance(worker_path, str)
                          and Path(worker_path).is_file()
                          and Path(worker_path).name != delegation.NO_WORKER_SENTINEL)
    try:
        delegation.validate_evidence(
            results, cfg_doc,
            required_directions=delegation.required_directions_for(callers),
            local_worker_required=local_required)
    except delegation.DelegationVerificationError as exc:
        print(f"delegation verification incomplete: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
