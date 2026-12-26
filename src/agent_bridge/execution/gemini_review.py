"""Read-only, receipt-backed Gemini review lane (`agy`).

Mirrors `codex_review.py` using `agy --output-format stream-json --json-schema`
inside a temporary detached worktree with a read-only `PreToolUse` gate
(`--lane review` + `AGENT_BRIDGE_GEMINI_READONLY=1`), symlink and untrusted
workspace-config checks, stripped paid API/Vertex/ADC variables, and strict
worktree immutability checks (including gitignored files).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping

try:
    from .. import model_rejection, operator_settings, runner
    from ..backends import gemini_backend
    from . import claude_task, codex_review, gemini_exec_tool_gate, gemini_task
except ImportError:  # Direct invocation by execution worker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from agent_bridge import model_rejection, operator_settings, runner
    from agent_bridge.backends import gemini_backend
    from agent_bridge.execution import claude_task, codex_review, gemini_exec_tool_gate, gemini_task

from agent_bridge.orchestration import delegation
from agent_bridge.random_id import random_hex_id


TaskError = claude_task.TaskError
ALLOWED_CLASSIFICATIONS = claude_task.ALLOWED_CLASSIFICATIONS
DEFAULT_TASK_ROOT = claude_task.DEFAULT_TASK_ROOT
SCHEMA_PATH = Path(__file__).with_name("review_findings.schema.json")
EVIDENCE_CLASS = codex_review.EVIDENCE_CLASS


def _review_command(
    gemini_bin: Path,
    *,
    settings_file: Path,
    agent_name: str,
    model: str | None,
    effort: str,
    timeout: int,
) -> list[str]:
    timeout_s = max(1, int(math.ceil(max(1.0, float(timeout)))))
    argv = [
        str(gemini_bin),
        "--sandbox",
        "--no-server",
        "--disable-slash-commands",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--json-schema", str(SCHEMA_PATH),
        "--print-timeout", f"{timeout_s}s",
        "--settings", str(settings_file),
        "--agent", agent_name,
    ]
    if model:
        argv += [f"--model={model}"]
    cli_effort = gemini_task._resolve_cli_effort(model, effort)
    if cli_effort:
        argv += [f"--effort={cli_effort}"]
    return argv


def _worktree_digest(worktree: Path) -> tuple[bytes, dict[str, str]]:
    """Hash every file and symlink target inside the review worktree (plus `.git` marker)."""
    marker = (worktree / ".git").read_bytes()
    hashes: dict[str, str] = {}
    for root, dirs, files in os.walk(worktree):
        dirs.sort()
        if ".git" in dirs:
            dirs.remove(".git")
        rpath = Path(root)
        for dname in list(dirs):
            dpath = rpath / dname
            if dpath.is_symlink():
                hashes[str(dpath.relative_to(worktree))] = "dirlink:" + os.readlink(dpath)
        for name in sorted(files):
            fpath = rpath / name
            rel = str(fpath.relative_to(worktree))
            if fpath.is_symlink():
                hashes[rel] = "link:" + os.readlink(fpath)
            else:
                hashes[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return marker, hashes


def _count_stream_tool_calls(events: Any) -> int:
    if not isinstance(events, list):
        return 0
    count = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").lower()
        if ev_type in {"tool_use", "tool_call", "function_call"} or isinstance(ev.get("toolCall"), dict):
            count += 1
            continue
        if isinstance(ev.get("tool_calls"), list):
            count += len(ev["tool_calls"])
            continue
        content = ev.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and str(block.get("type") or "").lower() in {"tool_use", "tool_call", "function_call"}:
                    count += 1
        msg = ev.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and str(block.get("type") or "").lower() in {"tool_use", "tool_call", "function_call"}:
                    count += 1
    return count


def run_review(
    *,
    brief: Path,
    repo: Path,
    base: str,
    head: str = "HEAD",
    classification: str,
    author_provider: str,
    reviewer_provider: str = "gemini",
    model: str | None = None,
    reasoning_effort: str | None = None,
    gemini_bin: Path,
    task_root: Path = DEFAULT_TASK_ROOT,
    dispatch_record: Path | Mapping[str, Any] | None = None,
    timeout: int = 900,
    allowed_account_domains: tuple[str, ...] = (),
    client_derived_routes: tuple[str, ...] = (),
) -> dict[str, Any]:
    if os.name == "nt":
        raise TaskError("Gemini POSIX hook quoting does not support Windows review lane")
    if reviewer_provider != "gemini" or author_provider not in {"codex", "claude", "gemini", "local"}:
        raise TaskError("review provider is invalid")
    if author_provider == reviewer_provider:
        raise TaskError("review refused: author and reviewer providers are the same")
    if any(not path.is_absolute() for path in (brief, repo, gemini_bin, task_root)):
        raise TaskError("all paths must be absolute")
    if not repo.is_dir() or not (repo / ".git").exists():
        raise TaskError("repo must be a git checkout")
    if not gemini_bin.is_file() or not os.access(gemini_bin, os.X_OK):
        raise TaskError("Gemini executable unavailable")

    raw_brief = brief.read_bytes()
    if not raw_brief or len(raw_brief) > gemini_task.MAX_BRIEF_BYTES:
        raise TaskError("brief empty or too large")
    brief_sha256 = hashlib.sha256(raw_brief).hexdigest()
    try:
        brief_text = raw_brief.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TaskError("brief must be UTF-8") from exc

    resolved_model = gemini_task._checked_model(model)
    resolved_effort = gemini_task._checked_effort(reasoning_effort)
    gemini_task._resolve_cli_effort(resolved_model, resolved_effort)

    env = gemini_task._env()
    runtime_env = runner.env_with_script_runtime(str(gemini_bin), env)
    review = codex_review.compute_range(repo, base, head, env=env)

    # `operator_settings.client_derived_routes()` holds the global `"execution"`
    # opt-in bit; per-provider `client_derived` eligibility (`allowed_routes` /
    # `route_classifications`) is enforced by orchestration before admission and
    # bound here via the durable dispatch record (`provider == "gemini"`, repo,
    # non-null `brief_sha256`, and committed range).
    dispatch = codex_review._load_json(dispatch_record) if dispatch_record is not None else None
    client_routes = operator_settings.client_derived_routes(legacy=[client_derived_routes])
    admitted_client_derived = (
        isinstance(dispatch, Mapping)
        and dispatch.get("kind") == "review"
        and dispatch.get("provider") == "gemini"
        and dispatch.get("classification") == "client_derived"
        and dispatch.get("client_derived_admitted") is True
        and "execution" in client_routes
        and os.path.realpath(str(dispatch.get("repo") or "")) == os.path.realpath(str(repo))
        and dispatch.get("brief_sha256") == brief_sha256
        and dispatch.get("base") in (None, base, review["base"])
        and dispatch.get("head") in (None, head, review["head"])
    )
    if classification not in ALLOWED_CLASSIFICATIONS and not (
            classification == "client_derived" and admitted_client_derived):
        raise TaskError("review lane refuses client-derived material")

    task_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(task_root, 0o700)
    try:
        claude_task.wpv.require_private_directory(task_root, root=task_root)
    except claude_task.wpv.PrivacyError as exc:
        raise TaskError(f"review task root could not be protected [{exc.reason}]") from exc
    job_prefix = "review-"
    job = task_root / (job_prefix + random_hex_id(32, prefix=job_prefix, suffix="/"))
    job.mkdir(mode=0o700)
    try:
        claude_task.wpv.require_private_directory(job, root=task_root)
    except claude_task.wpv.PrivacyError as exc:
        raise TaskError(f"review job directory could not be protected [{exc.reason}]") from exc

    worktree = job / "worktree"
    rules = claude_task.rulebook_attach.read_dispatch(raw_brief)
    client_derived = classification == "client_derived"
    diff, omitted = codex_review._text_diff(repo, review, env) if client_derived else (review["diff"], [])
    prompt_bytes = rules + codex_review.build_prompt(brief_text, {**review, "diff": diff},
                                                    client_derived=client_derived, binary_omitted=bool(omitted))
    receipt: dict[str, Any] = {
        "schema": 1,
        "status": "running",
        "repo": str(repo.resolve()),
        **{key: review[key] for key in ("base", "head", "merge_base", "tree", "paths", "diff_sha256")},
        "brief_sha256": brief_sha256,
        "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
        "model_requested": model,
        "model_resolved": resolved_model or "default",
        "reasoning_effort_requested": resolved_effort,
        "model_observed": "unverified",
        "reasoning_effort_observed": "unverified",
        "evidence_class": EVIDENCE_CLASS,
        "author_provider": author_provider,
        "reviewer_provider": reviewer_provider,
        "classification": classification,
        "started_at": time.time(),
    }
    if rules:
        receipt['rulebook'] = {'attached': True}
    if client_derived:
        receipt["omitted_binary_paths"] = omitted

    cleanup = False
    pending: Exception | None = None
    guard_state: dict[str, object] | None = None
    try:
        stdin_payload = gemini_backend.stdin_message(prompt_bytes.decode("utf-8", "replace")).encode("utf-8")
        release_send = codex_review.prepare_review_send(stdin_payload, "gemini", classification, job, client_routes)
        claude_task._atomic_json(job / "receipt.json", receipt)
        version = claude_task._run([str(gemini_bin), "--version"], cwd=gemini_bin.parent, env=runtime_env, timeout=30)
        if version.returncode:
            raise TaskError("could not identify Gemini executable")
        receipt["gemini_cli_version"] = version.stdout.decode("utf-8", "replace").strip()
        receipt["auth"] = gemini_task._auth(
            gemini_bin,
            runtime_env,
            classification=classification,
            allowed_account_domains=tuple(allowed_account_domains),
        )
        worktree_res = claude_task._run(
            claude_task._git_argv("worktree", "add", "--detach", str(worktree), review["head"]),
            cwd=repo, env=env, timeout=120,
        )
        if worktree_res.returncode != 0:
            err_txt = gemini_task._redact_output(worktree_res.stderr, env).decode("utf-8", "replace").strip()
            raise TaskError(f"git worktree add failed for review: {err_txt[:200] or worktree_res.returncode}")
        state_before = _worktree_digest(worktree)
        if claude_task._git(worktree, "status", "--porcelain", env=env):
            raise TaskError("review worktree is not clean")

        agent_prefix = "agent-bridge-rev-"
        agent_name = agent_prefix + random_hex_id(16, prefix=agent_prefix)
        gate_nonce = secrets.token_hex(16)
        gate_log = job / "gate-invocations.jsonl"
        guard_state = gemini_task._install_worktree_guards(
            worktree, agent_name, readonly=True, nonce=gate_nonce, log_path=gate_log,
        )
        settings_file = gemini_task._scoped_settings(
            worktree, job / "agy-review-settings.json", readonly=True,
        )
        child_env = runner.env_with_script_runtime(
            str(gemini_bin), gemini_task._env(worktree, readonly=True),
        )
        deadline = time.monotonic() + timeout
        while True:
            release_send()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TaskError(f"command timed out after {timeout} seconds")
            argv = _review_command(
                gemini_bin,
                settings_file=settings_file,
                agent_name=agent_name,
                model=resolved_model,
                effort=resolved_effort,
                timeout=remaining,
            )
            try:
                result = gemini_task._run_checked(
                    argv, cwd=worktree, env=child_env, timeout=remaining + 15, input_bytes=stdin_payload,
                    guard=gemini_task.StepRecordGuard(gate_log, gate_nonce), job=job, receipt=receipt,
                )
                break
            except TaskError as exc:
                if str(exc) != gemini_task.UNCHECKED_STEP or not gemini_task._start_over(
                        worktree, job, receipt, gate_log, gate_nonce, env, guard_state):
                    raise
                # Each send is checked and logged on its own.
                release_send = codex_review.prepare_review_send(
                    stdin_payload, "gemini", classification, job, client_routes)
        for name, data in (("gemini.stdout", result.stdout), ("gemini.stderr", result.stderr)):
            redacted = gemini_task._redact_output(data, env)
            (job / name).write_bytes(redacted)
            os.chmod(job / name, 0o600)

        parsed = gemini_backend._parse_stream_json(result.stdout)
        res_obj = parsed["result"] if isinstance(parsed.get("result"), dict) else None
        raw_cid = (
            res_obj.get("conversation_id") or res_obj.get("session_id")
            if isinstance(res_obj, dict)
            else None
        )
        try:
            cid = gemini_task._checked_session_id(raw_cid) if isinstance(raw_cid, str) and raw_cid.strip() else None
        except TaskError:
            cid = None
        gate_entries = gemini_task._read_gate_entries(gate_log, gate_nonce)
        gate_count = len(gate_entries)
        stream_tool_calls = _count_stream_tool_calls(parsed.get("events", []))
        receipt["gate_invocations"] = gate_count
        receipt["stream_tool_calls"] = stream_tool_calls
        receipt["response_metadata"] = {
            "session_id": cid,
            "gemini_session_id": cid,
            "observed_session_ids": list(parsed.get("observed_ids") or []),
            "event_count": len(parsed.get("events", [])),
        }
        if any(row.get("decision") == "allow" and row.get("tool") in gemini_exec_tool_gate.WRITE_TOOLS for row in gate_entries):
            raise TaskError("Gemini review PreToolUse gate permitted a write tool")
        if stream_tool_calls > 0 and gate_count < stream_tool_calls:
            raise TaskError("Gemini review PreToolUse gate recorded zero invocations for tool-using stream")
        if parsed.get("agy_errors") or result.returncode:
            rejection = model_rejection.gemini(result.stdout, result.stderr, result.returncode, resolved_model)
            if rejection:
                receipt["model_rejection"] = rejection
                from agent_bridge import model_rejection_memory
                model_rejection_memory.record(rejection)
                receipt["response_metadata"] = {}
                raise claude_task.ModelUnavailable(claude_task.MODEL_UNAVAILABLE_DETAIL, rejection)
            detail_raw = gemini_task._error_detail(parsed, res_obj, result.stderr, result.returncode, label="Gemini review")
            detail = gemini_task._redact_output(detail_raw.encode("utf-8", "replace"), env).decode("utf-8", "replace")
            raise TaskError(detail[:300])
        if gemini_backend.print_timed_out(result.stderr):
            raise TaskError(f"command timed out after {math.ceil(timeout)}s")
        if not isinstance(res_obj, dict) or res_obj.get("status") != "SUCCESS":
            raise TaskError("Gemini review output failed success contract")
        structured = res_obj.get("structured_output")
        if not isinstance(structured, dict):
            resp_text = res_obj.get("response") if isinstance(res_obj.get("response"), str) else ""
            if not resp_text.strip():
                raise TaskError("review output is missing, malformed or ambiguous")
            structured = codex_review._one_json(resp_text.encode("utf-8"))
        raw_out = json.dumps(structured, sort_keys=True, separators=(",", ":")).encode("utf-8")
        receipt["raw_output_sha256"] = hashlib.sha256(raw_out).hexdigest()
        receipt["validated_findings"] = codex_review.validate_findings(
            structured,
            {item["path"] for item in review["paths"]},
        )

        gemini_task._verify_guard_integrity(guard_state)
        gemini_task._restore_worktree_guards(worktree, guard_state)
        guard_state = None
        if _worktree_digest(worktree) != state_before:
            raise TaskError("review worktree changed during run")
        if claude_task._git(worktree, "status", "--porcelain", "--ignored", env=env):
            raise TaskError("review worktree left untracked or ignored changes during run")
        if claude_task._git(worktree, "rev-parse", "HEAD^{tree}", env=env) != review["tree"]:
            raise TaskError("review worktree tree changed during run")
        receipt["status"] = "complete"
    except codex_review.ReviewSendRefused as exc:
        exc.record(receipt)
        pending = exc
    except Exception as exc:  # noqa: BLE001
        receipt.update(
            status="failed",
            error=type(exc).__name__,
            error_detail=str(exc) if isinstance(exc, TaskError) else None,
        )
        pending = exc
    finally:
        if guard_state and worktree.exists():
            try:
                gemini_task._restore_worktree_guards(worktree, guard_state)
            except Exception as exc:  # noqa: BLE001
                receipt["guard_restore_error"] = type(exc).__name__
        cleanup_error: str | None = None
        if worktree.exists():
            try:
                cleanup = bool(claude_task._remove(repo, worktree, env))
            except Exception as exc:  # noqa: BLE001
                cleanup = False
                cleanup_error = type(exc).__name__
        else:
            cleanup = True
        receipt["cleanup"] = {"worktree_removed": cleanup, **({"error": cleanup_error} if cleanup_error else {})}
        receipt["finished_at"] = time.time()
        claude_task._atomic_json(job / "receipt.json", receipt)
    if pending is not None:
        raise pending
    if not cleanup:
        raise TaskError("review worktree cleanup failed")
    return {**receipt, "job_dir": str(job), "receipt_path": str(job / "receipt.json")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("brief", type=Path)
    run.add_argument("--repo", required=True, type=Path)
    run.add_argument("--base", required=True)
    run.add_argument("--head", default="HEAD")
    run.add_argument("--classification", required=True)
    run.add_argument("--author-provider", required=True)
    run.add_argument("--reviewer-provider", default="gemini")
    run.add_argument("--model")
    run.add_argument("--reasoning-effort")
    run.add_argument("--gemini-bin", type=Path, default=Path(shutil.which("agy") or "agy"))
    run.add_argument("--tasks-dir", type=Path, default=DEFAULT_TASK_ROOT, dest="task_root")
    run.add_argument("--timeout", type=int, default=900)
    run.add_argument("--dispatch-record", type=Path)
    run.add_argument("--client-derived-routes", action="append", default=[], choices=["execution"])
    run.add_argument("--allowed-account-domain", action="append", default=[], dest="allowed_account_domains")
    args = parser.parse_args(argv)
    if delegation.is_windows():
        print(json.dumps({"ok": False, "error": "TaskError",
                          "error_detail": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}, sort_keys=True))
        return 1
    try:
        values = vars(args)
        del values["command"]
        result = run_review(**values)
    except (OSError, ValueError, TaskError, codex_review.TaskError, subprocess.SubprocessError) as exc:
        failure: dict[str, object] = {"ok": False, "error": type(exc).__name__, "error_detail": str(exc)}
        if isinstance(exc, codex_review.ReviewSendRefused):
            failure.update(exc.result(), receipt_path=str(exc.receipt_path))
        if isinstance(exc, claude_task.ModelUnavailable):
            failure["model_rejection"] = exc.model_rejection
        print(json.dumps(failure, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
