"""`agent-bridge-setup`: find the peer CLIs, check them, and pin them.

Written for someone who has not read the rest of this repository. It answers the
three questions that actually stop a first run: where are the two CLIs, are they
signed in, and what versions am I pinning.

It stages a complete effective candidate without activating it, then promotes
only the machine-local overlay after version-bound canary evidence passes.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import sys
from typing import Any

from . import config, preflight, python_runtime, store

#: Places a peer CLI commonly lands, beyond whatever is on PATH.
EXTRA_LOOKUP = {
    "claude": [
        "~/.local/bin/claude",
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ],
    "codex": [
        "~/.local/bin/codex",
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
    ],
    "gemini": [
        "~/.local/bin/agy",
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ],
}


#: Where winget leaves each program, below its Packages folder. The Codex
#: package holds helper programs too, so only the exact names count.
WINGET_FILES = {"claude": [("Anthropic.ClaudeCode_*", "claude.exe")],
                "codex": [("OpenAI.Codex_*", f"codex-{cpu}-pc-windows-msvc.exe")
                          for cpu in ("x86_64", "aarch64")]}


#: Directories whose contents are periodically cleaned by the OS, or created
#: fresh per session by tooling. A CLI found here works right now and may not
#: exist tomorrow.
def _ephemeral_roots() -> list[str]:
    roots = {tempfile.gettempdir(), "/tmp", "/var/tmp", "/private/tmp",
             "/var/folders", "/private/var/folders"}
    return [os.path.realpath(r) for r in roots if r]


def is_durable(path: str) -> bool:
    """Whether a discovered CLI is somewhere that will still exist tomorrow.

    Wrapper shims commonly live in the per-user temp directory, and they are
    first on PATH precisely because they are meant to intercept. Pinning one
    creates two problems: the path is cleaned periodically, so every job later
    fails with a missing executable; and a shim is not the binary whose
    behaviour this project measured, so the facts in
    docs/verified-cli-behaviour.md may simply not hold for it, while the version
    string still matches.
    """
    real = os.path.realpath(path)
    return not any(real == root or real.startswith(root + os.sep)
                   for root in _ephemeral_roots())


def find_all(peer: str) -> list[str]:
    """Every candidate binary for a peer, PATH first.

    Keeps the path as found rather than its realpath, and de-duplicates on the
    realpath. Resolving would pin a version-numbered directory or an internal
    shim, both of which break on the next CLI update; the conventional path is
    the stable name and the one a person recognises.
    """
    found: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            return
        real = os.path.realpath(candidate)
        if real in seen:
            return
        seen.add(real)
        found.append(candidate)

    on_path = shutil.which(preflight.DEFAULT_EXECUTABLE_NAMES[peer])
    if on_path:
        add(on_path)
    for candidate in EXTRA_LOOKUP.get(peer, []):
        add(os.path.expanduser(candidate))
    # winget unpacks Codex as codex-<cpu>-pc-windows-msvc.exe, and an ordinary
    # Windows account gets no "codex" command for it.
    local = os.environ.get("LOCALAPPDATA")
    if local:
        # Claude is here too, because a window opened before the install does
        # not see its command yet.
        for pattern in WINGET_FILES.get(peer, []):
            for candidate in sorted(glob.glob(os.path.join(
                    glob.escape(local), "Microsoft", "WinGet", "Packages", *pattern))):
                add(candidate)
    # nvm installs are easy to miss and are often where a working CLI lives.
    nvm = os.path.expanduser("~/.nvm/versions/node")
    if os.path.isdir(nvm):
        for version in sorted(os.listdir(nvm)):
            add(os.path.join(nvm, version, "bin",
                             preflight.DEFAULT_EXECUTABLE_NAMES[peer]))
    return found


#: One command that installs each CLI, from the vendor's own Windows package.
WINGET_IDS = {"claude": "Anthropic.ClaudeCode", "codex": "OpenAI.Codex"}
INSTALL_PAGES = {"claude": "https://code.claude.com/docs/en/setup",
                 "codex": "https://developers.openai.com/codex/cli",
                 "gemini": "https://antigravity.google/download"}


def install_help(peer: str, windows: bool) -> list[str]:
    """What to type when a CLI is missing."""
    if not windows or peer not in WINGET_IDS:
        return [f"NOT FOUND. Install it from {INSTALL_PAGES[peer]}, then run this again."]
    return ["NOT FOUND. To install it, run:",
            f"  winget install --id {WINGET_IDS[peer]} --exact",
            "If that seems stuck, look for a permission box waiting in the taskbar.",
            "Then open a new terminal window and run this again."]


def login_help(peer: str, path: str, codex_home: str, windows: bool) -> list[str]:
    """The sign-in command for the shell people use on this system."""
    words = {"claude": "auth login"}.get(peer, "login")
    if windows:
        def quote(text: str) -> str:
            # PowerShell ends the text at a curly quote as well.
            return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", text) + "'"
        command = f"& {quote(path)} {words}"
        if peer != "codex":
            return [command]
        return [f"$env:CODEX_HOME = {quote(os.path.normpath(codex_home))}", command,
                "Remove-Item Env:CODEX_HOME"]
    command = f"{shlex.quote(path)} {words}"
    return [f"CODEX_HOME={shlex.quote(codex_home)} {command}" if peer == "codex" else command]


def version_of(path: str) -> str:
    from .runner import env_with_script_runtime
    try:
        proc = subprocess.run([path, "--version"], capture_output=True,
                              env=env_with_script_runtime(path, dict(os.environ)),
                              timeout=30, check=False, shell=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[0].strip() if text else ""


def claude_signed_in(path: str, active: config.Config | None = None) -> bool | None:
    """True, False, or None when the CLI does not report it."""
    from .health import auth_status
    from .runner import scrubbed_env
    state = auth_status("claude", path, scrubbed_env(active.peer_extra_env("claude") if active else None))["state"]
    return {"signed_in": True, "not_signed_in": False}.get(state)


def codex_signed_in(path: str, codex_home: str) -> bool | None:
    """CLI-reported login visibility in the isolated home; not token validity."""
    from .health import auth_status
    from .runner import scrubbed_env
    state = auth_status("codex", path, scrubbed_env(
        {"CODEX_HOME": os.path.expanduser(codex_home)}))["state"]
    return {"signed_in": True, "not_signed_in": False}.get(state)


def uses_plan(peer: str, path: str, codex_home: str, active: config.Config | None = None) -> bool:
    """Whether the CLI reports a plan sign-in. Anything unclear is not a plan."""
    from .execution.claude_task import subscription_auth
    from .health import auth_status
    from .runner import scrubbed_env
    extra = {"CODEX_HOME": os.path.expanduser(codex_home)} if peer == "codex" else (
        active.peer_extra_env("claude") if active else None)
    status = auth_status(peer, path, scrubbed_env(extra))
    if peer == "codex":
        return status.get("authMethod") == "chatgpt"
    return (status.get("state") == "signed_in" and status.get("apiProvider") == "firstParty"
            and subscription_auth(status, setup_token=status.get("credential_source") == "setup_token"))


def gemini_signed_in(path: str, cfg: config.Config) -> bool | None:
    """Use agy's status command only; never inspect a credential store."""
    from .backends import gemini_backend
    try:
        proc = subprocess.run([path, "login", "--status"], capture_output=True,
                              timeout=30, check=False, shell=False,
                              env=gemini_backend._scrub_gemini_env(cfg))
    except (OSError, subprocess.SubprocessError):
        return None
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode("utf-8", "replace").lower()
    if proc.returncode != 0 or "not authenticated" in text or "not logged in" in text:
        return False
    return True if text.strip() else None


def write_candidate(path: str, proposed_overlay: dict[str, Any],
                    active: config.Config | None = None) -> config.Config:
    """Write one complete candidate without changing the active overlay."""
    target = os.path.realpath(os.path.abspath(path))
    protected = {
        os.path.realpath(config.DEFAULT_CONFIG_PATH),
        os.path.realpath(config.local_config_path()),
    }
    if target in protected:
        raise ValueError("candidate path must not be an active config path")
    current = active or config.load()
    raw = config.merge(current.raw, proposed_overlay)
    for peer, spec in proposed_overlay.get("peers", {}).items():
        # Easy setup lets versions change. That choice must not outlive it and
        # quietly switch off a version pinned here.
        if "allowed_versions" in spec and "follow_updates" not in spec:
            raw["peers"][peer].pop("follow_updates", None)
    candidate = config.Config(raw, path)
    store.atomic_write_json(path, candidate.raw)
    return candidate


def _overlay_from_effective(base: dict[str, Any],
                            effective: dict[str, Any],
                            preserve: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the deep-merge overlay that reproduces an effective config."""
    missing = [key for key in base if key not in effective]
    if missing:
        raise ValueError(
            "candidate cannot remove committed config keys: " + ", ".join(missing))
    overlay: dict[str, Any] = {}
    preserve = preserve or {}
    for key, value in effective.items():
        if key not in base:
            overlay[key] = value
        elif isinstance(value, dict) and isinstance(base[key], dict):
            previous = preserve.get(key)
            child = _overlay_from_effective(base[key], value, previous if isinstance(previous, dict) else None)
            if child:
                overlay[key] = child
        elif value != base[key] or key in preserve:
            overlay[key] = value
    return overlay


def _configured_versions(cfg: config.Config) -> dict[str, list[str]]:
    peers = ("claude", "codex", "gemini") if cfg.peer_enabled("gemini") else ("claude", "codex")
    return {peer: list(cfg.peer(peer).get("allowed_versions") or [])
            for peer in peers}


def validate_promotion(candidate: config.Config, results: dict[str, Any], *,
                       accept_short: bool = False) -> None:
    """Refuse evidence that is not a complete, version-bound PASS.

    Only the guided setup accepts the short live check.
    """
    if not isinstance(results, dict):
        raise ValueError("canary results must be an object")
    if results.get("verdict") != "PASS":
        raise ValueError("canary results verdict is not PASS")
    expected_hash = config.effective_config_sha256(candidate.raw)
    if results.get("effective_config_sha256") != expected_hash:
        raise ValueError("canary results do not match the candidate config hash")

    configured = _configured_versions(candidate)
    if results.get("configured_versions") != configured:
        raise ValueError("canary results configured versions do not match the candidate")
    observed = results.get("observed_versions")
    if not isinstance(observed, dict):
        raise ValueError("canary results have no observed versions")
    for peer, allowed in configured.items():
        values = observed.get(peer)
        if len(allowed) != 1 or not isinstance(allowed[0], str):
            raise ValueError(f"candidate must pin exactly one {peer} version")
        if (not isinstance(values, list)
                or not all(isinstance(value, str) for value in values)
                or sorted(set(values)) != allowed):
            raise ValueError(f"canary results are not bound to the {peer} version")

    validate_canary_evidence(results, peers=tuple(configured), accept_short=accept_short)


CANARY_VERIFICATION_PROFILE = "full-both-peers-v1"
#: Every kind of control in the full check, each once per direction. It proves
#: each service answers, keeps a conversation, and is stopped when it hangs. It
#: does not measure how often a service gives an unusable answer.
SHORT_CANARY_PROFILE = "short-setup-v2"  # v1 let an unanswered first question pass.
#: Fewest separate questions and three-question conversations per direction.
CANARY_REPEATS = {CANARY_VERIFICATION_PROFILE: (10, 3), SHORT_CANARY_PROFILE: (1, 1)}


def canary_minimums(profile: str, directions: int) -> dict[str, int]:
    one_turn, three_turn = CANARY_REPEATS[profile]
    per_direction = {
        "reachability_probes": 1,
        "one_turn_calls": one_turn,
        "three_turn_conversations": three_turn,
        "three_turn_calls": three_turn * 3,
        "schema_pressure_calls": 1,
        "timeout_canaries": 1,
    }
    return {name: count * directions for name, count in per_direction.items()}


MINIMUM_CANARY_CONTROLS = canary_minimums(CANARY_VERIFICATION_PROFILE, 2)


def validate_canary_evidence(results: dict[str, Any], *, peers: tuple[str, ...] = ("claude", "codex"),
                             accept_short: bool = False) -> None:
    """Require full both-peer controls and successful underlying evidence.

    This checks a local report for completeness, not authenticity against a
    malicious local user who can manufacture the report or edit this program.
    """
    profile = results.get("verification_profile")
    if profile != CANARY_VERIFICATION_PROFILE and not (accept_short and profile == SHORT_CANARY_PROFILE):
        raise ValueError("canary results use an unsupported verification profile")
    requested = results.get("controls_requested")
    executed = results.get("controls_executed")
    if not isinstance(requested, dict) or not isinstance(executed, dict):
        raise ValueError("canary results have no requested/executed control counts")
    if results.get("skipped_controls") or results.get("blocked"):
        raise ValueError("canary results contain skipped or blocked controls")
    directions = tuple(f"{source}->{target}" for source in peers for target in peers if source != target)
    if len(directions) < 2:
        raise ValueError("canary evidence requires at least two peer directions")
    minimum = canary_minimums(profile, len(directions))
    least_singles, least_conversations = CANARY_REPEATS[profile]
    if set(requested) != set(minimum) or set(executed) != set(requested):
        raise ValueError("canary results do not name every required control")
    for name, required in minimum.items():
        count = requested[name]
        if type(count) is not int or count < required or type(executed[name]) is not int or executed[name] != count:
            raise ValueError(f"canary control {name!r} was not fully executed")
    rows, timeouts = results.get("rows"), results.get("timeouts")
    if not isinstance(rows, list) or not isinstance(timeouts, list):
        raise ValueError("canary results omit underlying evidence")
    totals = {name: 0 for name in minimum}
    totals["reachability_probes"] = len(directions)
    if any(not isinstance(r, dict) or r.get("direction") not in directions for r in rows + timeouts):
        raise ValueError("canary evidence has an invalid direction")
    import re
    for direction in directions:
        subset = [r for r in rows if r["direction"] == direction]
        singles, conversations, pressures = set(), {}, []
        for row in subset:
            kind = row.get("kind", "")
            if not isinstance(kind, str):
                raise ValueError("canary evidence has an invalid kind")
            single = re.fullmatch(r"one-turn ([1-9][0-9]*)", kind)
            turn = re.fullmatch(r"3-turn ([1-9][0-9]*) t([123])", kind)
            if kind == "schema-pressure":
                pressures.append(row)
                schema_rejections = {"peer_output_schema_invalid", "peer_output_malformed", "retry_exhausted"}
                accepted_success = row.get("status") == "complete" and row.get("contract_valid") is True
                accepted_rejection = row.get("status") == "failed" and row.get("error_category") in schema_rejections
                if row.get("acceptable") is not True or not (accepted_success or accepted_rejection):
                    raise ValueError("schema-pressure control was not acceptable")
                continue
            if row.get("status") != "complete" or row.get("contract_valid") is not True:
                raise ValueError("canary evidence contains an unsuccessful ordinary call")
            if single:
                if single[1] in singles:
                    raise ValueError("duplicate one-turn control")
                singles.add(single[1])
            elif turn:
                turns = conversations.setdefault(turn[1], {})
                if turn[2] in turns:
                    raise ValueError("duplicate continuation control")
                turns[turn[2]] = row
            else:
                raise ValueError("unknown canary control kind")
        if (len(singles) < least_singles or len(conversations) < least_conversations
                or len(pressures) != 1):
            raise ValueError("canary evidence does not cover both peers fully")
        for turns in conversations.values():
            if set(turns) != {"1", "2", "3"}:
                raise ValueError("canary continuation sequence is incomplete")
            session = turns["1"].get("peer_session_id")
            if not isinstance(session, str) or not session or any(
                turns[t].get("session_id_as_intended") is not True
                or turns[t].get("peer_session_id") != session for t in ("2", "3")
            ):
                raise ValueError("canary continuation did not preserve its peer session")
        timeout_rows = [r for r in timeouts if r["direction"] == direction]
        if len(timeout_rows) != 1 or any(
            r.get("status") != "timed_out" or type(r.get("orphans")) is not int
            or r["orphans"] != 0 or r.get("cleanup_errors") for r in timeout_rows
        ):
            raise ValueError("timeout containment control did not pass")
        totals["one_turn_calls"] += len(singles)
        totals["three_turn_conversations"] += len(conversations)
        totals["three_turn_calls"] += len(conversations) * 3
        totals["schema_pressure_calls"] += len(pressures)
        totals["timeout_canaries"] += len(timeout_rows)
    if totals != executed:
        raise ValueError("canary counts disagree with the underlying evidence")


def candidate_overlay(candidate: config.Config, *, preserve: dict[str, Any] | None = None) -> dict[str, Any]:
    """The local settings that activating this candidate writes."""
    base = store.read_json(config.DEFAULT_CONFIG_PATH)
    overlay = _overlay_from_effective(base, candidate.raw, preserve)
    if config.merge(base, overlay) != candidate.raw:
        raise ValueError("candidate cannot be represented by a local overlay")
    return overlay


def promote_candidate(candidate_path: str, results_path: str,
                      destination: str | None = None) -> dict[str, Any]:
    """Atomically activate only the overlay from a version-bound candidate."""
    if not is_durable(results_path):
        raise ValueError("canary results must be stored outside temporary directories")
    candidate = config.load_effective(candidate_path)
    results = store.read_json(results_path)
    if not isinstance(results, dict):
        raise ValueError("canary results must be an object")
    validate_promotion(candidate, results)

    overlay = candidate_overlay(candidate)
    store.atomic_write_json(destination or config.local_config_path(), overlay)
    return overlay


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-bridge-setup",
        description="Find the Claude, Codex, and enabled Gemini CLIs, check them, and pin them.")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--write", action="store_true",
                         help="Deprecated direct activation mode (always refused).")
    actions.add_argument("--candidate", metavar="PATH",
                         help="Write a complete candidate config without activating it.")
    actions.add_argument("--promote", metavar="PATH",
                         help="Promote this candidate after a version-bound PASS.")
    parser.add_argument("--results",
                        help="Durable canary results required with --promote.")
    parser.add_argument("--claude", help="Force a specific claude binary.")
    parser.add_argument("--codex", help="Force a specific codex binary.")
    parser.add_argument("--gemini", help="Force a specific agy binary when Gemini is enabled.")
    args = parser.parse_args(argv)
    store.set_umask()
    home = os.path.abspath(os.path.expanduser(os.environ.get("HOME", "~")))
    if python_runtime.record(home=home) is None:
        print("launcher_python_record_failed", file=sys.stderr)

    if args.write:
        print("Direct --write activation is disabled. Emit a --candidate, run "
              "the full canaries, then use --promote with --results.")
        return 2
    if args.promote:
        if not args.results:
            print("--promote requires --results from the full canary run.")
            return 2
        try:
            promote_candidate(args.promote, args.results)
        except (OSError, ValueError) as exc:
            print(f"Promotion refused: {exc}")
            return 1
        print(f"Promoted the candidate overlay to {config.local_config_path()}")
        return 0
    if args.results:
        print("--results is only valid with --promote.")
        return 2

    active = config.load()
    codex_home = os.path.expanduser(active.raw["peers"]["codex"]["codex_home"])
    # Codex refuses to start when CODEX_HOME names a directory that does not
    # exist, and it will not create one. Until this ran here, the only thing
    # that created it was the first consultation, which needs a signed-in home,
    # which needs the login, which needs the directory. A clean machine could
    # not complete the documented order at all.
    #
    # secure_mkdir rather than a plain mkdir: auth.json is about to land here.
    store.secure_mkdir(codex_home)
    chosen: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    logins: list[str] = []
    windows = sys.platform == "win32"

    print("agent-bridge setup\n" + "=" * 60)

    # Catch a state root that cannot keep permissions before anything is
    # written to it. On WSL this is the /mnt/c mistake.
    from .errors import BrokerError, hint as error_hint
    try:
        perms = preflight.assert_state_root_secure(active)
        # Windows reports an access-list check, not the mode bits of Mac and Linux.
        kept = (f"dir {perms['directory_mode']}, files {perms['file_mode']}"
                if "directory_mode" in perms else "readable only by you and this PC's administrators")
        print(f"\nstate root: {perms['state_root']}  ({kept})")
    except BrokerError as exc:
        print(f"\nSTATE ROOT PROBLEM\n  {error_hint(exc.category)}")
        problems.append("state root does not keep owner-only permissions")
    peers = ("claude", "codex", "gemini") if active.peer_enabled("gemini") else ("claude", "codex")
    for peer in peers:
        forced = getattr(args, peer)
        candidates = [os.path.expanduser(forced)] if forced else find_all(peer)
        print(f"\n{peer}:")
        if not candidates:
            for line in install_help(peer, windows):
                print(f"  {line}")
            problems.append(f"{peer} CLI not found")
            continue

        rows = []
        for path in candidates:
            version = version_of(path)
            if peer == "claude":
                signed = claude_signed_in(path, active)
            elif peer == "codex":
                signed = codex_signed_in(path, codex_home)
            else:
                signed = gemini_signed_in(path, active)
            rows.append((path, version, signed))
            flag = {True: "signed in", False: "NOT signed in",
                    None: "sign-in unknown"}[signed]
            durability = "" if is_durable(path) else "  [TEMPORARY PATH]"
            print(f"  {path}{durability}")
            print(f"      version: {version or 'unknown'}   ({flag})")

        # Prefer reported credential visibility, then a durable path. Multiple
        # installs may share credentials; this is not an independent login
        # per executable. Neither status nor file presence proves refresh works.
        def rank(row: tuple[str, str, bool | None]) -> tuple[int, int]:
            signed_rank = {True: 0, None: 1, False: 2}[row[2]]
            return (signed_rank, 0 if is_durable(row[0]) else 1)

        ordered = sorted(rows, key=rank)
        preferred = ordered[0]
        if preferred[2] is not True:
            problems.append(
                f"{peer}: no install is confirmed signed in "
                f"(picked {preferred[0]})")
            logins.append(peer)
        if len(rows) > 1:
            print(f"  -> {len(rows)} installs found; pinning {preferred[0]}")
        if not is_durable(preferred[0]):
            durable_alternatives = [r[0] for r in rows if is_durable(r[0])]
            print(f"  -> WARNING: {preferred[0]}")
            print("     is inside a temporary directory. It will not survive a")
            print("     cleanup, and every job will then fail with a missing")
            print("     executable. Re-running setup would pin another")
            print("     temporary path and appear to fix it.")
            print("     A wrapper shim there is also not the binary this")
            print("     project measured, so documented CLI behaviour may not")
            print("     hold for it even though --version matches.")
            if durable_alternatives:
                print(f"     Prefer: --{peer} {durable_alternatives[0]}")
            problems.append(f"{peer}: pinned path is in a temporary directory")
        chosen[peer] = {"executable": preferred[0],
                        "allowed_versions": [preferred[1]] if preferred[1] else []}

    overlay: dict[str, Any] = {"peers": chosen}
    print("\n" + "=" * 60)
    print("config/local.json would contain:\n")
    print(json.dumps(overlay, indent=2, sort_keys=True))

    if problems:
        print("\nBefore this will work:")
        for item in problems:
            print(f"  - {item}")
        for peer in logins:
            print(f"\nTo sign {peer} in, run:")
            for line in login_help(peer, chosen[peer]["executable"], codex_home, windows):
                print(f"  {line}")

    if args.candidate and not problems:
        try:
            candidate = write_candidate(args.candidate, overlay, active)
        except (OSError, ValueError) as exc:
            print(f"\nCandidate refused: {exc}")
            return 1
        print(f"\nWrote complete candidate config to {args.candidate}")
        print(f"Effective config sha256: "
              f"{config.effective_config_sha256(candidate.raw)}")
        print("The active config/local.json was not changed.")
    elif args.candidate:
        print(f"\nCandidate not written because setup found {len(problems)} problem(s).")
    else:
        print("\nNothing written. Re-run with --candidate PATH to stage it.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
