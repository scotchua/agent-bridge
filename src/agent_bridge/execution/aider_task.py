"""Explicit paid implementation lane. Every patch requires independent Claude review.

Briefs start with: AIDER_FILES: ["relative/file.py", "tests/test_file.py"]
The rest is the implementation instruction. Tests are separate explicit argv.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_bridge.orchestration import delegation
from agent_bridge.random_id import random_hex_id
from agent_bridge.execution import claude_task as common, hostenv
from agent_bridge.platform import platform as agent_platform
from agent_bridge.orchestration import windows_privacy as wpv

TaskError = common.TaskError
NoPatchError = common.NoPatchError
ALLOWED_CLASSIFICATIONS = hostenv.AIDER_CLASSIFICATIONS
DEFAULT_MODEL = "openrouter/deepseek/deepseek-v4-pro"
US_ENDPOINT = "https://us.openrouter.ai/api/v1"
REGULAR_ENDPOINT = "https://openrouter.ai/api/v1"
CONFIG_NAMES = (".env", ".aider.conf.yml", ".aider.model.settings.yml", ".aider/oauth-keys.env")


def declared_files(raw: bytes) -> list[str]:
    try:
        first = raw.decode("utf-8-sig").splitlines()[0]
        if not first.startswith("AIDER_FILES: "):
            raise ValueError
        files = json.loads(first[len("AIDER_FILES: "):])
        if not isinstance(files, list) or not files or len(set(files)) != len(files):
            raise ValueError
        for name in files:
            if (not isinstance(name, str) or not name or name.startswith("-")
                    or "\\" in name or any(ord(c) < 32 for c in name)
                    or Path(name).is_absolute() or Path(name).as_posix() != name
                    or any(p in {"..", ".git"} for p in Path(name).parts)
                    or any(p.startswith(".aider") or p == ".env" for p in Path(name).parts)):
                raise ValueError
        return files
    except (ValueError, TypeError, IndexError, UnicodeError):
        raise TaskError("brief requires AIDER_FILES: JSON list of safe relative file paths") from None


def refuse_configs(*locations: Path) -> None:
    for folder in locations:
        for name in CONFIG_NAMES:
            if os.path.lexists(folder / name):
                raise TaskError("aider refuses workspace/home config or dotenv override")


def settings(path: Path | None) -> dict:
    result = {"models": [DEFAULT_MODEL], "per_job_usd": 1.0, "per_day_usd": 10.0}
    if path is not None:
        try:
            raw = json.loads(path.read_text())
            if not isinstance(raw, dict) or set(raw) - set(result):
                raise ValueError
            result.update(raw)
        except (OSError, ValueError):
            raise TaskError("aider config unreadable or invalid") from None
    models = result["models"]
    if (not isinstance(models, list) or not models
            or any(not isinstance(m, str) or not re.fullmatch(r"openrouter/[a-zA-Z0-9_.:/-]+", m) for m in models)):
        raise TaskError("aider model allow list invalid")
    for field in ("per_job_usd", "per_day_usd"):
        value = result[field]
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
            raise TaskError("aider spend cap invalid")
    return result


def keychain_key() -> str:
    try:
        result = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", "scottedwards",
                                 "-s", "openrouter-api-key", "-w"],
                                capture_output=True, timeout=15, check=False, shell=False,
                                env={"PATH": "/usr/bin:/bin"})
        key = result.stdout.decode().strip()
        if result.returncode or not key or any(c.isspace() for c in key):
            raise ValueError
        return key
    except (OSError, ValueError, subprocess.SubprocessError):
        raise TaskError("OpenRouter Keychain credential unavailable") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(endpoint: str, key: str, payload: dict | None = None):
    req = urllib.request.Request(endpoint,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + key, "User-Agent": "agent-bridge-aider/1",
                 "Content-Type": "application/json"})
    # Ignore caller proxy variables and redirects: credentials go only to the fixed address.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=30) as response:
            return response.status, response.read(65536)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(65536)
    except (OSError, ValueError):
        raise TaskError("OpenRouter request unavailable") from None


def preflight(key: str, model: str) -> None:
    status, body = request(REGULAR_ENDPOINT + "/chat/completions", key,
        {"model": model.removeprefix("openrouter/"), "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1})
    # A generic WAF/auth 403 is not evidence of the account's data-region guardrail.
    text = body.decode("utf-8", "replace").lower()
    if status != 403 or not ("data region" in text or "data-region" in text or "data_region" in text):
        raise TaskError("OpenRouter US guardrail absent or unverified: regular address must refuse with 403 data-region message")


def usage(key: str) -> float | None:
    try:
        status, body = request(US_ENDPOINT + "/key", key)
        value = json.loads(body)["data"]["usage"] if status == 200 else None
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            return None
        return float(value)
    except (TaskError, ValueError, KeyError, TypeError):
        return None


@contextlib.contextmanager
def budget(ledger: Path, config: dict):
    """Reserve the full cap durably. A crash keeps that charge. Serialize key deltas."""
    ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(ledger.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with agent_platform.lock_exclusive(fd, str(ledger), 1.0):
            day = time.strftime("%Y-%m-%d", time.gmtime())
            try:
                state = json.loads(ledger.read_text())
                if not isinstance(state, dict) or not isinstance(state.get("days"), dict):
                    raise ValueError
            except FileNotFoundError:
                state = {"days": {}}
            except (OSError, ValueError):
                raise TaskError("aider spend ledger unreadable") from None
            spent = state["days"].get(day, 0)
            if isinstance(spent, bool) or not isinstance(spent, (float, int)) or not math.isfinite(spent) or spent < 0:
                raise TaskError("aider spend ledger invalid")
            cap = config["per_job_usd"]
            if spent + cap > config["per_day_usd"]:
                raise TaskError("aider daily spend cap reached")
            # A previous overrun blocks all further work until the next UTC day.
            if state.get("over_cap_day") == day:
                raise TaskError("aider per-job spend cap exceeded earlier today")
            state["days"][day] = spent + cap
            common._atomic_json(ledger, state)
            charge = {"cost_usd": cap, "cost_source": "unknown_charged_at_cap"}
            try:
                yield charge
            finally:
                cost = charge["cost_usd"]
                state["days"][day] = spent + cost
                if cost > cap:
                    state["over_cap_day"] = day
                common._atomic_json(ledger, state)
    finally:
        os.close(fd)


def environment(home: Path, key: str | None = None) -> dict[str, str]:
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "LANG": "en_US.UTF-8", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "PYTHONNOUSERSITE": "1"}
    if key is not None:
        env.update(OPENROUTER_API_KEY=key, OPENROUTER_API_BASE=US_ENDPOINT,
                   TMPDIR=str(home), XDG_CACHE_HOME=str(home/"cache"))
    return env


def result_files(tree: Path, base: str, files: list[str], env: dict) -> list[str]:
    changed = common._run(common._git_argv("diff", "--name-only", "-z", base), cwd=tree, env=env, timeout=30)
    if changed.returncode:
        raise TaskError("aider changed file inventory unavailable")
    touched = changed.stdout.decode("utf-8").strip("\0").split("\0")
    if not touched or touched == [""]:
        raise TaskError("aider produced empty diff")
    for name in touched:
        if name not in files:
            raise TaskError("aider touched a file outside the brief declaration")
        p = tree / name
        if p.is_symlink() or not p.is_file() or not p.read_bytes().strip():
            raise TaskError("aider produced empty, deleted or nonregular file")
        data = p.read_bytes()
        old = common._run(common._git_argv("show", f"{base}:{name}"), cwd=tree, env=env, timeout=30)
        if old.returncode == 0 and len(data) < len(old.stdout) / 2:
            raise TaskError("aider result lost more than half of an existing file; possible truncation")
        if b"\x00" in data or b"<<<<<<< SEARCH" in data or b">>>>>>> REPLACE" in data:
            raise TaskError("aider produced truncated or unfinished content")
        if p.suffix == ".py":
            try:
                ast.parse(data)
            except (SyntaxError, ValueError):
                raise TaskError("aider produced invalid or truncated Python") from None
    return touched


# Shared containment and patch primitives, with a separate credential-free environment.
_git = common._git
_git_bin = common._git_bin
_run = common._run
_git_argv = common._git_argv
_pinned_source = common._pinned_source
_source_state = common._source_state
_require_confinement = common._require_confinement
_atomic_json = common._atomic_json
_source_checkpoint = common._source_checkpoint
_add_pinned_worktree = common._add_pinned_worktree
_worktree_checkpoint = common._worktree_checkpoint
_patch = common._patch
_remove = common._remove
_sandboxed = common._sandboxed
_source_reasons = common._source_reasons
_source_integrity_reasons = common._source_integrity_reasons
verification_diagnostics = common.verification_diagnostics
MAX_BRIEF_BYTES = common.MAX_BRIEF_BYTES


def run_task(*,brief:Path,repo:Path,task_root:Path,aider_bin:Path,
             classification:str,model:str=DEFAULT_MODEL,config:Path|None=None,
             verify_argv:list[list[str]],base:str="HEAD",timeout:int=900,verify_timeout:int=300,
             cleanup_timeout:int=60,job_source:Path|None=None):
    if classification not in ALLOWED_CLASSIFICATIONS:
        raise TaskError("aider refuses client_derived and unclassified material")
    if platform.system() != "Darwin":
        raise TaskError("aider lane currently requires macOS")
    explicit_config = config is not None
    config = (config or Path.home()/".agent-bridge"/"aider.json").resolve()
    if config.resolve().is_relative_to(repo.resolve()) or not config.is_absolute():
        raise TaskError("aider config must be outside the repository")
    cfg = settings(config if explicit_config or config.exists() else None)
    if config.name != "aider.json":
        raise TaskError("aider config must be named aider.json for shared spend accounting")
    if model not in cfg["models"]:
        raise TaskError("aider model not allowlisted")
    refuse_configs(Path.home(), repo, Path.cwd())
    if (any(isinstance(value,bool) or not isinstance(value,int) or value < 1
            for value in (timeout,verify_timeout,cleanup_timeout))):
        raise TaskError("execution deadline invalid")
    paths=(brief,repo,task_root,aider_bin) + ((job_source,) if job_source is not None else ())
    if any(not p.is_absolute() for p in paths): raise TaskError("all paths must be absolute")
    if job_source is None and (not repo.is_dir() or not (repo/".git").is_dir()): raise TaskError("repo must be a primary git checkout")
    if not aider_bin.is_file() or not os.access(aider_bin,os.X_OK): raise TaskError("Aider executable unavailable")
    raw=brief.read_bytes()
    if not raw or len(raw)>MAX_BRIEF_BYTES: raise TaskError("brief empty or too large")
    try: raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc: raise TaskError("brief must be UTF-8") from exc
    files = declared_files(raw)
    checks = common._verify_argv(verify_argv)
    if not checks:
        raise TaskError("aider requires explicit test command")
    env = environment(Path.home())
    manifest,manifest_sha256,pinned_git_dir=_pinned_source(job_source,base)
    source_before=None if manifest is not None else _source_state(repo,env)
    source_checks=[]
    # The host is probed only after the REQUEST has been validated. Ordering
    # matters for the message an operator sees: with the probe first, a
    # refused verification command on a host with no confinement backend
    # reported the host refusal and buried the real mistake, which broke a
    # pre-existing test and would have misdirected anybody reading the
    # receipt. Validate what was asked, then interrogate the machine.
    backend=_require_confinement(classification)
    base_sha=manifest["commit"] if manifest is not None else _git(repo,"rev-parse","--verify",f"{base}^{{commit}}",env=env)
    task_root.mkdir(mode=0o700,parents=True,exist_ok=True); os.chmod(task_root,0o700)
    # mkdir(mode=) and chmod are no-ops on Windows; without this, task_root and
    # every job directory under it inherit whatever their parent grants there.
    try: wpv.require_private_directory(task_root,root=task_root)
    except wpv.PrivacyError as exc: raise TaskError(f"execution task root could not be protected [{exc.reason}]") from exc
    job = task_root / random_hex_id(32, prefix="/harness/", suffix="/generation-worktree")
    job.mkdir(mode=0o700)
    gen = job / "generation-worktree"
    fresh = job / "verification-worktree"
    try: wpv.require_private_directory(job,root=task_root)
    except wpv.PrivacyError as exc: raise TaskError(f"execution job directory could not be protected [{exc.reason}]") from exc
    receipt={"schema":2,"job_id":job.name,"status":"running","route":"aider", "independent_reviewer":"claude","classification":classification,
             "base_sha":base_sha,"brief_sha256":hashlib.sha256(raw).hexdigest(),"model_requested":model,"model_resolved":model,
             "permission_to_land":False,"started_at":time.time(),"executable_realpath":str(aider_bin.resolve()),
             "host_platform":platform.system(),
             "git_executable":str(_git_bin()),"verification_confinement":backend.name,
             "confinement_denies_network":backend.denies_network,
             "confinement_confines_reads":backend.confines_reads,
             "confinement_confines_writes":backend.confines_writes,
             "executable_sha256":common._sha(aider_bin.resolve()),
             "source_mode":"pinned_job_source" if manifest is not None else "operator_checkout",
             "credential_source":"macos-keychain"}
    if manifest is not None:
        receipt.update(job_source_manifest_sha256=manifest_sha256,job_source_checks=source_checks)
    else:
        receipt["source_before"]=source_before
    _atomic_json(job/"receipt.json",receipt)
    pending_exc=None
    try:
        if manifest is not None:
            _source_checkpoint(job_source,manifest,"before_generation_worktree",source_checks)
            _add_pinned_worktree(pinned_git_dir,gen,base_sha,env)
        else:
            _git(repo,"worktree","add","--detach",str(gen),base_sha,timeout=120,env=env)
        marker=(gen/".git").read_bytes()
        refuse_configs(gen)
        common._refuse_hard_links(gen)
        if any(p.is_symlink() for p in gen.rglob("*")):
            raise TaskError("aider generation refuses symlinks")
        home = job/"home"; home.mkdir(mode=0o700)
        env = environment(home)
        key = keychain_key()
        redact = lambda data: data.replace(key.encode(), b"[REDACTED]")
        preflight(key, model)
        message = home/"brief.txt"
        rules = common.rulebook_attach.read_dispatch(raw)
        if rules:
            receipt['rulebook'] = {'attached': True}
        message.write_bytes(rules + raw)
        model_settings = home/"models.json"
        model_settings.write_text(json.dumps([{
            "name": m, "edit_format": "diff", "extra_params": {"extra_body": {
                "provider": {"data_collection": "deny", "ignore": [
                    "DeepSeek", "Moonshot AI", "Alibaba", "SiliconFlow", "Baidu", "Zhipu"]}}}}
            for m in cfg["models"]]))
        command = [str(aider_bin), "--model", model, "--weak-model", model,
            "--editor-model", model, "--model-settings-file", str(model_settings),
            "--message-file", str(message), "--yes-always", "--no-auto-commits",
            "--no-dirty-commits", "--no-gitignore", "--no-check-update",
            "--no-show-release-notes", "--no-analytics", "--no-pretty", "--no-stream",
            "--no-auto-test", "--no-auto-lint", "--no-detect-urls", "--no-git",
            "--chat-history-file", str(home/"chat.md"), "--input-history-file", str(home/"input"),
            "--max-chat-history-tokens", "8192",
            "--map-tokens", "0", "--no-suggest-shell-commands", *files]
        # Fence all child writes, including Git metadata; only the private home and tree are writable.
        profile = job/"generation.sb"
        profile.write_text(common._generation_fence(gen, home, None, home) +
                           f'\n(deny file-write* (literal "{gen}/.git"))\n')
        receipt["generation_write_fence"] = hostenv.MACOS_SANDBOX_EXEC
        with budget(config.with_suffix(".spend.json"), cfg) as charge:
            before = usage(key)
            try:
                r = _run([hostenv.SANDBOX_EXEC, "-f", str(profile), *command],
                         cwd=gen, env=environment(home, key), timeout=timeout)
            finally:
                after = usage(key)
                if before is not None and after is not None and after >= before:
                    charge.update(cost_usd=after-before, cost_source="OpenRouter_key_usage_delta")
                receipt.update(charge)
        for name, data in (("aider.stdout", r.stdout), ("aider.stderr", r.stderr)):
            (job/name).write_bytes(redact(data)); os.chmod(job/name, 0o600)
        if r.returncode:
            raise TaskError("aider process failed")
        if charge["cost_usd"] > cfg["per_job_usd"]:
            raise TaskError("aider per-job spend cap exceeded")
        if re.search(rb"token limit|context window|maximum context|output.*truncat|finish_reason.*length", r.stdout+r.stderr, re.I):
            raise TaskError("aider reported token limit or truncated output")
        if manifest is not None:
            _worktree_checkpoint(gen,pinned_git_dir,base_sha,"generation_worktree_before_patch",source_checks,env,
                                  marker_bytes=marker)
        elif (gen/".git").read_bytes()!=marker: raise TaskError("Claude altered git metadata")
        common._refuse_hard_links(gen)
        if any(p.is_symlink() for p in gen.rglob("*")):
            raise TaskError("aider result contains symlinks")
        patch=_patch(gen,base_sha,env)
        receipt["modified_paths"] = result_files(gen, base_sha, files, env)
        if key.encode() in patch:
            raise TaskError("aider patch contains credential")
        pp=job/"changes.patch"; pp.write_bytes(patch); os.chmod(pp,0o600)
        _remove(repo,gen,env,cleanup_timeout,git_dir=pinned_git_dir if manifest is not None else None)
        if manifest is not None:
            _source_checkpoint(job_source,manifest,"before_verification_worktree",source_checks)
            _add_pinned_worktree(pinned_git_dir,fresh,base_sha,env)
        else:
            _git(repo,"worktree","add","--detach",str(fresh),base_sha,timeout=120,env=env)
        fresh_marker=(fresh/".git").read_bytes()
        a=_run(_git_argv("apply","--binary","--whitespace=nowarn",str(pp)),cwd=fresh,env=env,timeout=60)
        if a.returncode: raise TaskError("exact patch did not apply to fresh worktree")
        # An empty replay of a nonempty patch is an integrity failure, never no_patch.
        try: applied=_patch(fresh,base_sha,env)
        except NoPatchError: raise TaskError("fresh patch differs from generated patch") from None
        if hashlib.sha256(applied).digest()!=hashlib.sha256(patch).digest(): raise TaskError("fresh patch differs from generated patch")
        evidence=[]; capability_skips={}
        for i,c in enumerate(checks,1):
            scratch=job/f"verify-{i}-scratch"
            if manifest is not None:
                v=_sandboxed(c,fresh,scratch,env,verify_timeout,backend,
                             extra_canaries=(str(repo),))
            else:
                v=_sandboxed(c,fresh,scratch,env,verify_timeout,backend)
            outlog=job/f"verify-{i}.stdout"; errlog=job/f"verify-{i}.stderr"
            outlog.write_bytes(redact(v.stdout)); errlog.write_bytes(redact(v.stderr)); os.chmod(outlog,0o600); os.chmod(errlog,0o600)
            skipped=verification_diagnostics.skip_counts(
                scratch / verification_diagnostics.SKIP_RECORD_NAME)
            for reason, count in skipped.items():
                capability_skips[reason]=capability_skips.get(reason,0)+count
            evidence.append({"argv":c,"returncode":v.returncode,"sandbox":v.sandbox_backend,
                             "sandbox_profile_sha256":v.sandbox_profile_sha256,"duration_seconds":v.duration_seconds,
                             "stdout_sha256":hashlib.sha256(v.stdout).hexdigest(),"stderr_sha256":hashlib.sha256(v.stderr).hexdigest(),
                             "capability_skips":skipped})
        if manifest is not None:
            _worktree_checkpoint(fresh,pinned_git_dir,base_sha,"verification_worktree_after_verification",source_checks,env,
                                  marker_bytes=fresh_marker)
            _source_checkpoint(job_source,manifest,"after_verification",source_checks)
        # The delivered patch is a file path, and verification ran between
        # writing it and returning it. Confinement is what stops a verify
        # command reaching the job directory, and this is the check that does
        # not depend on confinement being correct: re-read the bytes and
        # compare them to what was generated. Without it the receipt could
        # record one digest while the caller applied different bytes.
        if hashlib.sha256(pp.read_bytes()).digest()!=hashlib.sha256(patch).digest():
            raise TaskError("delivered patch changed during verification")
        receipt.update(status="verification_passed_pending_integrity" if all(x["returncode"]==0 for x in evidence) else "verification_failed_pending_integrity",
                       generated_patch_sha256=hashlib.sha256(patch).hexdigest(),applied_patch_sha256=hashlib.sha256(applied).hexdigest(),
                       patch_sha256=hashlib.sha256(patch).hexdigest(),patch_bytes=len(patch),verification=evidence,
                       verification_capability_skips=capability_skips,
                       fresh_worktree_patch_match=True,finished_at=time.time())
    except Exception as exc:
        pending_exc=exc
        # Only fixed harness diagnostics enter receipts.
        detail=str(exc) if isinstance(exc,TaskError) else None
        receipt.update(status="failed_pending_integrity",error=type(exc).__name__,
                       error_detail=detail,finished_at=time.time())
    finally:
        generation_removed=_remove(repo,gen,env,cleanup_timeout,git_dir=pinned_git_dir if manifest is not None else None)
        verification_removed=_remove(repo,fresh,env,cleanup_timeout,git_dir=pinned_git_dir if manifest is not None else None)
        shutil.rmtree(job/"home", ignore_errors=True)
        cleanup_ok=generation_removed and verification_removed and not (job/"home").exists()
        receipt["cleanup"]={"generation_worktree":str(gen),"generation_removed":generation_removed,
                            "verification_worktree":str(fresh),"verification_removed":verification_removed}
    if manifest is not None:
        reasons=_source_reasons(job_source,manifest)
        source_checks.append({"checkpoint":"after_cleanup","reasons":reasons})
        source_reasons=[]
        for check in source_checks:
            for reason in check["reasons"]:
                if reason not in source_reasons: source_reasons.append(reason)
        source_match=not source_reasons
        receipt["source_integrity_reasons"]=source_reasons
    else:
        try:
            source_after=_source_state(repo,env)
            source_match=source_after==source_before
            receipt["source_after"]=source_after
            if not source_match:
                receipt["source_integrity_reasons"]=_source_integrity_reasons(source_before,source_after)
        except Exception:
            source_match=False
            receipt["source_integrity_reasons"]=["source_snapshot_unavailable"]
    receipt["source_integrity_match"]=source_match
    if not cleanup_ok:
        receipt.update(status="failed",error="WorktreeCleanupError",finished_at=time.time())
    elif not source_match:
        if pending_exc is not None:
            # Keep the first fixed harness diagnostic beside the authoritative
            # integrity failure, rather than replacing it with a bare class.
            receipt["prior_harness_failure"]={key:receipt[key] for key in ("error","error_detail")
                                                if key in receipt}
        receipt.update(status="failed",error="SourceIntegrityError",finished_at=time.time())
    elif isinstance(pending_exc, NoPatchError):
        # A provider may say it is done without changing anything.  That is
        # useful review evidence, but it is never an approval or completion.
        receipt.update(status="no_patch", error=type(pending_exc).__name__,
                       finished_at=time.time())
    elif pending_exc is not None:
        receipt.update(status="failed",error=type(pending_exc).__name__,finished_at=time.time())
    elif receipt["status"]=="verification_passed_pending_integrity":
        receipt["status"]="complete"
    elif receipt["status"]=="verification_failed_pending_integrity":
        receipt["status"]="verification_failed"
    _atomic_json(job/"receipt.json",receipt)
    if not cleanup_ok: raise TaskError("disposable worktree cleanup failed")
    if not source_match: raise TaskError("source repository integrity changed: "+",".join(receipt["source_integrity_reasons"]))
    if pending_exc is not None: raise TaskError(str(pending_exc) if isinstance(pending_exc, TaskError) else "aider harness failed") from None
    result={**receipt,"job_dir":str(job)}
    if receipt["status"] != "no_patch": result["patch"]=str(job/"changes.patch")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("brief", type=Path)
    for name in ("repo", "task-root", "aider-bin"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--job-source", type=Path)
    parser.add_argument("--classification", required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--verify-timeout", type=int, default=300)
    parser.add_argument("--cleanup-timeout", type=int, default=60)
    parser.add_argument("--verify-json", action="append", default=[])
    args = vars(parser.parse_args(argv))
    if delegation.is_windows():
        print(json.dumps({"ok": False, "error": "TaskError",
                          "error_detail": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}, sort_keys=True))
        return 1
    try:
        checks = [json.loads(raw) for raw in args.pop("verify_json")]
        result = run_task(**args, verify_argv=checks)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__,
                          "error_detail": str(exc) if isinstance(exc, TaskError) else "aider harness failed"}))
        return 1
    ok = result["status"] == "complete"
    print(json.dumps({"ok": ok, **result}, sort_keys=True))
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
