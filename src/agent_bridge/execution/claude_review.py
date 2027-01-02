"""Generate an exact commit-diff review receipt through Claude's subscription CLI.

The CLI receives the bounded text diff on stdin in an empty directory. It has
no tools, MCP servers, plugins or hooks. Git reads and receipt writes stay in
the harness, outside the model's available tools.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

try:
    from .. import model_rejection, model_rejection_memory, preflight, runner
    from ..backends.base import looks_like_auth_failure
    from . import claude_task, codex_review, codex_task
except ImportError:  # Direct invocation by the execution worker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from agent_bridge import model_rejection, model_rejection_memory, preflight, runner
    from agent_bridge.backends.base import looks_like_auth_failure
    from agent_bridge.execution import claude_task, codex_review, codex_task

from agent_bridge.orchestration import delegation
from agent_bridge.random_id import random_hex_id


TaskError = claude_task.TaskError
MAX_PROMPT_BYTES = 512 * 1024


def _check_dispatch(record: Path | Mapping[str, Any] | None, **expected: Any) -> None:
    if record is None:
        return
    dispatch = _review_json(record.read_bytes()) if isinstance(record, Path) else record
    if (not isinstance(dispatch, Mapping) or dispatch.get("paid_fallback") is not False
            or dispatch.get("client_derived_admitted") is not False
            or dispatch.get("base_commit", expected["base"]) != expected["base"]
            or any(key not in dispatch or dispatch[key] != value for key, value in expected.items())):
        raise TaskError("Claude review inputs do not match the dispatch record")


def _checked_range(repo: Path, base: str, head: str) -> dict[str, Any]:
    env = {**codex_task._env(), "GIT_NO_REPLACE_OBJECTS": "1"}
    review = codex_review.compute_range(repo, base, head, env=env)
    change = f"{review['merge_base']}..{review['head']}"
    # The shared range helper builds the receipt evidence. Check successful
    # Git reads independently so empty or failed output cannot become approval.
    args = ("diff", "--no-ext-diff", "--no-textconv")
    patch = codex_task._run(codex_task._git_argv(*args, "--binary", change),
                            cwd=repo, env=env, timeout=120)
    names = codex_task._run(codex_task._git_argv(*args, "--name-only", "-z", change),
                             cwd=repo, env=env, timeout=60)
    expected_names = b"".join(item["path"].encode("utf-8", "surrogateescape") + b"\0"
                              for item in review["paths"])
    diff = patch.stdout
    if (patch.returncode or names.returncode or diff != review["diff"]
            or names.stdout != expected_names or not diff or not expected_names):
        raise TaskError("Claude review could not read the complete committed diff")
    if b"\nGIT binary patch\n" in diff or b"\nBinary files " in diff or b"\0" in diff:
        raise TaskError("Claude review requires a text diff with no binary changes")
    try:
        diff.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskError("Claude review requires a UTF-8 diff") from exc
    return review


def _review_command(executable: Path, session: str, model: str | None,
                    effort: str | None) -> list[str]:
    # Match the tool-free consultation command in backends/claude_backend.py.
    # Supplying the schema in the prompt avoids enabling a tool for structured output.
    argv = [str(executable), "-p", "--output-format", "json", "--session-id", session,
            "--no-session-persistence", "--safe-mode", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--settings", '{"plugins":{},"hooks":{}}',
            "--setting-sources", "", "--tools", ""]
    if model not in (None, "default"):
        argv += ["--model", model]
    if effort not in (None, "default"):
        argv += ["--effort", effort]
    return argv


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


def _review_json(value: str | bytes) -> Any:
    try:
        string = value.decode("utf-8") if isinstance(value, bytes) else value
        return json.loads(string, object_pairs_hook=_unique_fields,
                          parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise TaskError("Claude review output is missing, malformed or ambiguous") from exc


def _check_finished(envelope: dict[str, Any], session: str) -> None:
    if (envelope.get("type") != "result" or envelope.get("subtype") != "success"
            or envelope.get("is_error") is not False or envelope.get("session_id") != session):
        raise TaskError("Claude review output failed the success and session contract")
    if (any(envelope.get(key) for key in ("permission_denials", "tool_calls", "tool_use"))
            or envelope.get("stop_reason") in ("tool_use", "pause_turn")):
        raise TaskError("Claude review reported a tool attempt")
    usage = envelope.get("usage")
    web = usage.get("server_tool_use") if isinstance(usage, dict) else None
    subagents = envelope.get("subagent_stats")
    if ((isinstance(web, dict) and any(web.values()))
            or (isinstance(subagents, dict) and subagents.get("spawned"))):
        raise TaskError("Claude review reported a tool attempt")
    if (envelope.get("stop_reason") not in (None, "end_turn", "stop_sequence")
            or envelope.get("terminal_reason") not in (None, "success", "end_turn", "completed")):
        raise TaskError("Claude review output did not finish normally")


def _finished_answer(raw: bytes, session: str) -> dict[str, Any] | None:
    """Only the review itself, and only from a turn Claude says it finished."""
    try:
        envelope = _review_json(raw)
        if not isinstance(envelope, dict):
            return None
        _check_finished(envelope, session)
    except TaskError:
        return None
    # A sign-in message can arrive in the same place as an answer. Only a review has a verdict.
    return {key: envelope[key] for key in ("result", "structured_output")
            if '"verdict"' in (envelope[key] if isinstance(envelope.get(key), str)
                               else json.dumps(envelope.get(key)))} or None


def _reason(stdout: bytes, stderr: bytes, *, answered: bool) -> str:
    """Name a limit or a sign-in problem without repeating what Claude printed.

    A finished answer may itself discuss limits, so only stderr counts then.
    """
    text = (b"" if answered else stdout + b"\n") + stderr
    text = text.decode("utf-8", "replace").lower()
    status = r"(?:http(?:/[\d.]+)?|status|error)\W{0,4}(?:code\W{0,4})?"
    if looks_like_auth_failure(text) or re.search(
            status + r"401\b|\b401 unauthorized|token has expired|authentication_error|invalid bearer token|log ?in again|sign in", text):
        return ". Sign in to Claude again, then retry"
    if re.search(status + r"429\b|hit your (?:[\w-]+ )?limit|(?:usage|session|weekly)[ _-]limit|"
                 r"\brate[ _-]limit(?:s|ed|_error)?\b|too many requests", text):
        return ". Claude has reached its usage limit, so retry after it resets"
    return ""


def _read_result(raw: bytes, session: str) -> tuple[dict[str, Any], dict[str, Any]]:
    envelope = _review_json(raw)
    if not isinstance(envelope, dict):
        raise TaskError("Claude review output failed the success and session contract")
    _check_finished(envelope, session)
    structured = envelope.get("structured_output")
    plain = envelope.get("result")
    if isinstance(plain, str) and plain.strip():
        fenced = re.fullmatch(r"\s*(`{3,}|~{3,})(?:json)?[ \t]*\r?\n(.*)\n[ \t]*\1\s*", plain, re.S)
        plain = _review_json(fenced.group(2) if fenced else plain)
        if not isinstance(plain, dict):
            raise TaskError("Claude review output is missing, malformed or ambiguous")
    elif plain == "":
        plain = None
    # Compared as text, because Python counts true and 1 as equal.
    if (structured is not None and plain is not None
            and json.dumps(structured, sort_keys=True) != json.dumps(plain, sort_keys=True)):
        raise TaskError("Claude review output is missing, malformed or ambiguous")
    payload = structured if structured is not None else plain
    if not isinstance(payload, dict):
        raise TaskError("Claude review output is missing, malformed or ambiguous")
    models = envelope.get("modelUsage")
    observed = sorted(models) if isinstance(models, dict) else []
    return payload, {"session_id": session, "observed_models": observed}


def run_review(*, brief: Path, repo: Path, base: str, head: str = "HEAD",
               classification: str, author_provider: str, reviewer_provider: str = "claude",
               model: str | None = None, reasoning_effort: str | None = None,
               claude_bin: Path, claude_config_dir: Path, task_root: Path = claude_task.DEFAULT_TASK_ROOT,
               dispatch_record: Path | Mapping[str, Any] | None = None,
               timeout: int = 900) -> dict[str, Any]:
    if classification not in claude_task.ALLOWED_CLASSIFICATIONS:
        raise TaskError("Claude review lane refuses client-derived material")
    if reviewer_provider != "claude" or author_provider not in {"codex", "gemini", "local"}:
        raise TaskError("review requires a different, valid author provider")
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise TaskError("review deadline invalid")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model):
        raise TaskError("Claude review model invalid")
    if reasoning_effort not in {None, "default", "low", "medium", "high", "xhigh", "max"}:
        raise TaskError("Claude review effort invalid")
    if any(not path.is_absolute() for path in (brief, repo, claude_bin, claude_config_dir, task_root)):
        raise TaskError("all paths must be absolute")
    if not repo.is_dir() or not (repo / ".git").exists():
        raise TaskError("repo must be a git checkout")
    if not claude_bin.is_file() or not os.access(claude_bin, os.X_OK):
        raise TaskError("Claude executable unavailable")
    with brief.open("rb") as stream:
        raw_brief = stream.read(claude_task.MAX_BRIEF_BYTES + 1)
    if not raw_brief or len(raw_brief) > claude_task.MAX_BRIEF_BYTES:
        raise TaskError("brief empty or too large")
    try:
        brief_text = raw_brief.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TaskError("brief must be UTF-8") from exc
    brief_sha = hashlib.sha256(raw_brief).hexdigest()
    review = _checked_range(repo, base, head)
    _check_dispatch(dispatch_record, kind="review", provider=reviewer_provider,
                    classification=classification, author_provider=author_provider,
                    brief_sha256=brief_sha, repo=str(repo.resolve()), base=review["base"],
                    head=review["head"], model=model, effort=reasoning_effort, timeout_seconds=timeout)
    rules = claude_task.rulebook_attach.read_dispatch(raw_brief)
    prompt = (rules + b"Return a single JSON object with no Markdown or surrounding prose. Schema:\n"
              + codex_review.SCHEMA_PATH.read_bytes() + b"\n\n"
              + codex_review.build_prompt(brief_text, review))
    if len(prompt) > MAX_PROMPT_BYTES:
        raise TaskError("Claude review prompt exceeds 512 KiB. Review smaller commit ranges separately.")

    task_root = task_root.resolve()
    if any((ancestor / ".git").exists() for ancestor in (task_root, *task_root.parents)):
        raise TaskError("Claude review workspace must be outside a git checkout")
    task_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        claude_task.wpv.require_private_directory(task_root, root=task_root)
        prefix = "review-"
        job = task_root / (prefix + random_hex_id(32, prefix=prefix, suffix="/"))
        job.mkdir(mode=0o700)
        claude_task.wpv.require_private_directory(job, root=task_root)
    except claude_task.wpv.PrivacyError as exc:
        raise TaskError(f"review job directory could not be protected [{exc.reason}]") from exc
    workspace = job / "workspace"
    workspace.mkdir(mode=0o700)
    workspace_identity = workspace.stat()
    session = str(uuid.uuid4())
    receipt: dict[str, Any] = {
        "schema": 1, "status": "running", "repo": str(repo.resolve()),
        **{key: review[key] for key in ("base", "head", "merge_base", "tree", "paths", "diff_sha256")},
        "brief_sha256": brief_sha, "prompt_sha256": hashlib.sha256(prompt).hexdigest(),
        "model_requested": model, "model_resolved": model or "default",
        "reasoning_effort_requested": reasoning_effort, "model_observed": "unverified",
        "reasoning_effort_observed": "unverified", "evidence_class": codex_review.CLAUDE_EVIDENCE_CLASS,
        "author_provider": author_provider, "reviewer_provider": reviewer_provider,
        "classification": classification, "started_at": time.time(),
    }
    if rules:
        receipt["rulebook"] = {"attached": True}
    receipt_path = job / "receipt.json"
    try:
        claude_task._atomic_json(receipt_path, receipt)
        release = codex_review.prepare_review_send(prompt, "claude", classification, job, ())
        config = claude_task._checked_config_dir(claude_config_dir)
        env = runner.env_with_script_runtime(str(claude_bin), claude_task._env(config))
        env["AGENT_BRIDGE_DEPTH"] = "1"
        command = _review_command(claude_bin, session, model, reasoning_effort)
        preflight.assert_peer_mcp_disabled("claude", command, env)
        version = claude_task._run([str(claude_bin), "--version"], cwd=workspace, env=env, timeout=30)
        raw_version = runner.redact_child_output(version.stdout, env).decode("utf-8", "replace").strip()
        if version.returncode or not raw_version or len(raw_version) > 200 or not raw_version.isprintable():
            raise TaskError("could not identify Claude executable")
        receipt["claude_cli_version"] = raw_version
        try:
            receipt["auth"] = claude_task._auth(claude_bin, env)
        except TaskError as exc:
            raise TaskError(f"{exc}. Sign in to Claude with your plan, then retry") from exc
        release()
        result = claude_task._run(command, cwd=workspace, env=env, timeout=timeout, input_bytes=prompt)
        rejection = model_rejection.claude(result.stdout, result.stderr, result.returncode, model)
        if rejection:
            receipt["model_rejection"] = rejection
            model_rejection_memory.record(rejection)
            raise claude_task.ModelUnavailable(claude_task.MODEL_UNAVAILABLE_DETAIL, rejection)
        answer = _finished_answer(runner.redact_child_output(result.stdout, env), session)
        if answer is not None:
            # Kept so a person can still read an answer this lane can't accept.
            claude_task._atomic_json(job / "answer.json", answer)
        if result.returncode:
            raise TaskError("Claude review process did not complete successfully"
                            + _reason(result.stdout, result.stderr, answered=answer is not None))
        # The raw provider response can include CLI metadata and credentials.
        # Validate exactly the review payload we will retain and fail on a token echo.
        raw = runner.redact_child_output(result.stdout, env)
        if raw != result.stdout:
            raise TaskError("Claude review output contained authentication data")
        try:
            payload, metadata = _read_result(raw, session)
        except TaskError as exc:
            raise TaskError(str(exc) + _reason(raw, result.stderr, answered=answer is not None)) from exc
        receipt["response_metadata"] = metadata
        models = metadata["observed_models"]
        if len(models) == 1:
            receipt["model_observed"] = models[0]
        receipt["raw_output_sha256"] = hashlib.sha256(raw).hexdigest()
        try:
            receipt["validated_findings"] = codex_review.validate_findings(
                payload, {item["path"] for item in review["paths"]})
        except TypeError as exc:
            raise TaskError("Claude review output has invalid field types") from exc
    except Exception as exc:
        receipt.update(status="failed", error=type(exc).__name__,
                       error_detail=str(exc) if isinstance(exc, (TaskError, codex_review.TaskError)) else None)
        raise
    else:
        receipt["status"] = "complete"
    finally:
        # Only remove our empty directory. Preserve unexpected files for inspection.
        removed = False
        try:
            current = workspace.lstat()
            if (stat.S_ISDIR(current.st_mode)
                    and os.path.samestat(workspace_identity, current)):
                workspace.rmdir()
                removed = True
        except OSError:
            pass
        if not removed and receipt["status"] == "complete":
            receipt.update(status="failed", error="TaskError",
                           error_detail="Claude review workspace changed or could not be removed")
        receipt["cleanup"] = {"workspace_removed": removed}
        receipt["finished_at"] = time.time()
        claude_task._atomic_json(receipt_path, receipt)
    if not removed:
        raise TaskError(receipt["error_detail"])
    return {**receipt, "job_dir": str(job), "receipt_path": str(receipt_path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("brief", type=Path)
    run.add_argument("--repo", required=True, type=Path)
    run.add_argument("--base", required=True)
    run.add_argument("--head", default="HEAD")
    run.add_argument("--classification", required=True)
    run.add_argument("--author-provider", required=True)
    run.add_argument("--reviewer-provider", default="claude")
    run.add_argument("--model")
    run.add_argument("--reasoning-effort")
    run.add_argument("--claude-bin", required=True, type=Path)
    run.add_argument("--claude-config-dir", required=True, type=Path)
    run.add_argument("--tasks-dir", type=Path, default=claude_task.DEFAULT_TASK_ROOT, dest="task_root")
    run.add_argument("--dispatch-record", type=Path)
    run.add_argument("--timeout", type=int, default=900)
    values = vars(parser.parse_args(argv))
    del values["command"]
    if delegation.is_windows():
        print(json.dumps({"ok": False, "error": "TaskError",
                          "error_detail": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}, sort_keys=True))
        return 1
    try:
        result = run_review(**values)
    except (OSError, ValueError, TaskError, codex_review.TaskError,
            preflight.BrokerError, subprocess.SubprocessError) as exc:
        failure = {"ok": False, "error": type(exc).__name__, "error_detail": str(exc)}
        if isinstance(exc, claude_task.ModelUnavailable):
            failure["model_rejection"] = exc.model_rejection
        print(json.dumps(failure, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
