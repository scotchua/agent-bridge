"""Local CLI health checks, never login, refresh, or inference requests.

Only allowlisted status fields leave the subprocess. A cached login is not a
network check, and a negative result in a sandbox is not proof of revoked auth.
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from . import claude_token, preflight, runner, store
from .config import Config, effective_config_sha256
from .execution import claude_config, claude_task
from .errors import BrokerError, ErrorCategory


# This is the execution lane's contract, not a separate health-policy copy.
# Forwarding another value would make a status caller treat it as supported.
CLAUDE_SUBSCRIPTION_TYPES = claude_task.ALLOWED_SUBSCRIPTIONS


def peer_env(cfg: Config, peer: str) -> dict[str, str]:
    if peer == "gemini":
        from .backends import gemini_backend
        return gemini_backend._scrub_gemini_env(cfg)
    extra = cfg.peer_extra_env(peer)
    if peer == "codex":
        extra["CODEX_HOME"] = os.path.expanduser(cfg.peer(peer)["codex_home"])
    env = runner.scrubbed_env(extra)
    if peer == "claude":
        directory = env.get("CLAUDE_CONFIG_DIR")
        if directory == claude_config.canonical_config_path() and not claude_config.is_ready(directory):
            raise BrokerError(ErrorCategory.PEER_AUTH_FAILURE)
        env.update(claude_token.child_auth_env())
    return env


def auth_status(peer: str, executable: str, env: dict[str, str]) -> dict[str, Any]:
    # This is also called by setup checks, which pass a generic scrubbed env.
    # Do not trust a caller-provided OAuth variable; only the Keychain reader
    # may add one to a Claude child.
    env = dict(env)
    if peer == "claude":
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.update(claude_token.child_auth_env())
    argv = [executable, *(["--safe-mode", "--setting-sources", "", "auth", "status"]
                         if peer == "claude"
                         else ["login", "--status"] if peer == "gemini"
                         else ["login", "status"])]
    # No caller cwd, stdin, raw output, or credentials enter the report.
    with tempfile.TemporaryDirectory(prefix="agent-bridge-health-") as cwd:
        result = runner.run(argv, cwd=cwd, env=runner.env_with_script_runtime(executable, env), stdin_data="", timeout=20,
                            grace=1, stdout_cap=32768, stderr_cap=32768)
    report: dict[str, Any] = {"state": "unknown", "returncode": result.returncode,
                              "network_verified": False}
    if result.spawn_failed or result.timed_out or result.cap_exceeded or result.descendant_held_pipes:
        report["probe_error"] = ("spawn_failed" if result.spawn_failed else
                                 "timeout" if result.timed_out else "output_incomplete")
        return report
    if peer == "claude":
        report["credential_source"] = "setup_token" if env.get("CLAUDE_CODE_OAUTH_TOKEN") else "login"
        try:
            value = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            return report
        if not isinstance(value, dict):
            return report
        signed = value.get("loggedIn")
        if signed is True and result.returncode == 0:
            report["state"] = "signed_in"
        elif signed is False and result.returncode in (0, 1):
            report["state"] = "not_signed_in"
        # Never forward account IDs, email addresses, or unknown values.
        for key, allowed in {
            "authMethod": ("claude.ai", "oauth_token", "api_key", "api-key", "none"),
            "apiProvider": ("firstParty", "bedrock", "vertex", "foundry"),
            "subscriptionType": CLAUDE_SUBSCRIPTION_TYPES,
        }.items():
            if isinstance(value.get(key), str) and value[key] in allowed:
                report[key] = value[key]
            elif value.get(key) is not None:
                report["unrecognized"] = True  # So a missing value never stands for one nobody knows.
    elif peer == "gemini":
        text = (result.stdout + result.stderr).decode("utf-8", "replace").lower()
        if "not authenticated" in text or "not logged in" in text or "not signed in" in text:
            report["state"] = "not_signed_in"
        elif result.returncode == 0:
            report.update(state="signed_in", authMethod="agy_login")
    else:
        text = (result.stdout + result.stderr).decode("utf-8", "replace").lower()
        if "not logged in" in text or "no credentials" in text:
            report["state"] = "not_signed_in"
        elif result.returncode == 0 and "logged in using chatgpt" in text:
            report.update(state="signed_in", authMethod="chatgpt")
        elif result.returncode == 0 and "logged in using an api key" in text:
            report.update(state="signed_in", authMethod="api_key")
    return report


def inspect_peer(cfg: Config, peer: str) -> dict[str, Any]:
    spec = cfg.peer(peer)
    path_cli = preflight.discover_executable(peer)
    executable = preflight.resolve_executable(cfg, peer)
    report: dict[str, Any] = {
        "peer": peer, "executable": executable,
        "realpath": os.path.realpath(executable) if executable else None,
        "path_executable": path_cli,
        "path_differs": bool(path_cli and executable and
                             os.path.realpath(path_cli) != os.path.realpath(executable)),
        "allowed_versions": spec.get("allowed_versions") or [],
        "context": {},
        "auth": {"state": "not_checked", "network_verified": False},
    }
    validated: dict[str, Any] | None = None
    env = {}
    try:
        env = peer_env(cfg, peer)
        report["context"] = runner.credential_context(env)
        # check_peer verifies the resolved executable and its version policy.
        validated = preflight.check_peer(cfg, peer)
        if peer == "codex":
            preflight.assert_peer_home_has_no_config(env["CODEX_HOME"])
        report.update(
            executable=validated["executable"],
            realpath=validated["realpath"],
            observed_version=validated["observed_version"],
        )
        report["preflight"] = "ok"
    except BrokerError as exc:
        report["preflight"] = exc.category.value
    if report["preflight"] == "ok":
        validated_target = validated["realpath"]
        env = runner.env_with_script_runtime(validated["executable"], env)
        report["auth"] = auth_status(peer, validated_target, env)
        report["operator_login_argv"] = [
            validated_target,
            *(["auth", "login", "--claudeai"] if peer == "claude" else ["login"]),
        ]
    else:
        report["operator_login_argv"] = None
    if peer == "claude":
        report["credential_source"] = report["auth"].get("credential_source", claude_token.source())
        issue = claude_token.diagnostic()
        if issue == "keychain_locked":
            report["keychain_diagnostic"] = "Claude setup-token Keychain item is locked; using login fallback."
        elif issue in {"keychain_access_denied", "keychain_access_failed"}:
            report["keychain_diagnostic"] = "Claude setup-token Keychain access was denied; using login fallback."
        storage = env.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
        if storage is None:
            storage = env.get("CLAUDE_CONFIG_DIR")
        storage = storage or os.path.join(env.get("HOME", os.path.expanduser("~")), ".claude")
        report["fallback_file_present"] = os.path.isfile(os.path.join(storage, ".credentials.json"))
        report["recovery"] = (
            "If sign-in is absent, repeat this health check in a normal Terminal with "
            "macOS Keychain access before changing the login. If it works there, "
            "investigate the launching process's Keychain access. If it fails there too, "
            "an operator can authorize login using the pinned executable and the context above. "
            "Repeated refresh failures need investigation; restarting desktop apps is not a repair. "
            "Sign in within this config directory; never copy a login from another home, "
            "because two homes holding one refresh grant can invalidate each other."
        )
        if report["credential_source"] == "setup_token" and report["auth"]["state"] == "not_signed_in":
            # A rejected/revoked token is distinct from the calendar warning.
            report["recovery"] = "The Claude bridge token was rejected or expired. Run `claude setup-token` and store the new token (see docs/bridge-health.md)."
    elif peer == "gemini":
        report["recovery"] = (
            "Gemini peer runs use the configured agy executable with --sandbox --no-server "
            "--disable-slash-commands and paid API/Vertex/ADC variables stripped. Run `agy login` "
            "if signed out."
        )
    else:
        report["auth_file_present"] = bool(env.get("CODEX_HOME")) and os.path.isfile(
            os.path.join(env["CODEX_HOME"], "auth.json"))
        report["recovery"] = (
            "Use the isolated CODEX_HOME shown above when checking or authorizing login. "
            "The desktop/default-home login is separate. File presence alone does not "
            "prove a usable token. Do not copy credentials between homes: two homes "
            "holding one refresh grant can invalidate each other."
        )
    return report


def cmd_health(cfg: Config, args: Any) -> int:
    default_peers = (
        ("claude", "codex", "gemini")
        if (hasattr(cfg, "peer_enabled") and cfg.peer_enabled("gemini"))
        else ("claude", "codex")
    )
    peers = (args.peer,) if args.peer else default_peers
    reports = [inspect_peer(cfg, peer) for peer in peers]
    report = {"checked_at": store.utc_now(),
              "effective_config_sha256": effective_config_sha256(cfg.raw),
              "scope": "local credential visibility; no network or token-refresh test",
              "peers": reports}
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("Bridge health: local checks only; a live consultation is needed to verify connectivity.")
        for row in reports:
            print(f"\n{row['peer']}: {row['auth']['state']} (preflight: {row['preflight']})")
            print(f"  Bridge CLI: {row['executable']} ({row.get('observed_version', 'unknown')})")
            if row["path_differs"]:
                print(f"  Different PATH CLI: {row['path_executable']}")
                print("  The bridge keeps its tested pin; it does not follow PATH upgrades.")
            print(f"  Credential context: {json.dumps(row['context'], sort_keys=True)}")
            if row.get("credential_source"):
                print(f"  Credential source: {row['credential_source']}")
            if row.get("keychain_diagnostic"):
                print(f"  {row['keychain_diagnostic']}")
            print(f"  {row['recovery']}")
        print("\nNo login or configuration changes were requested by this check.")
    return 0 if all(r["preflight"] == "ok" and r["auth"]["state"] == "signed_in"
                    for r in reports) else 1
