"""Guided setup for someone who has never used a terminal.

It adds no rule of its own. It installs what is missing, opens the sign-ins,
then runs the same stage, live check and apply steps as the manual route, and
every refusal in those steps still stops it. Running it again continues where
it stopped.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, Callable, Iterator
from xml.parsers.expat import ExpatError

from . import (answer_peer_check, config, drift, onboard, operator_settings, packaged, packaged_setup, preflight, python_runtime,
               qualification, restart_worker, runner, setup_cmd, store)
from .backends import grok_backend
from .capacity_router import StageRouter
from .errors import BrokerError, ErrorCategory
from .execution import claude_config, verify_policy
from .onboard import together
from .orchestration import config as orchestration_config, delegation, delegation_verify, gate

NAMES = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini"}
#: Settings like these could make a sign-in use a paid key, or save it where the
#: bridge does not look. The rest stays, because the web browser may need it.
#: The first version whose release notes name the hook the card answers through.
CARD_NEEDS_CLAUDE = (2, 1, 333)
NOT_FOR_SIGN_IN = ("ANTHROPIC_", "CLAUDE", "OPENAI_", "CODEX_", "AWS_", "GOOGLE_", "GEMINI_", "AGY_", "GCLOUD_",
                   "CLOUDSDK_", "AZURE_", "CLOUD_ML_", "VERTEX_")
RESTARTED = "AGENT_BRIDGE_SETUP_RESTARTED"
DAILY_QUESTION = ("Check every night that your assistants still work together after they update? "
                  "A changed app gets a few small test questions.")


class Stop(Exception):
    """A plain sentence that says what happened and the one next step."""


CLIENT_DATA_CHANGED = ("The client data setting changed while setup was running, so setup left it as it is and "
                       "stopped. Run this again.")


def yes(question: str, ask: Callable[[str], str], default: bool = True) -> bool:
    for _ in range(3):
        answer = ask(f"{question} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
        if answer in {"y", "yes"} or (default and not answer):
            return True
        if answer in {"n", "no", ""}:
            return False
        print("Please type y or n.")
    raise Stop("No answer was given, so nothing more was changed. Run this again when you are ready.")


def installed(peer: str) -> list[str]:
    return [path for path in setup_cmd.find_all(peer) if setup_cmd.is_durable(path)]


def on_a_plan(peer: str, codex_home: str, active: config.Config) -> tuple[str | None, bool]:
    """The signed-in program the bridge would use, and whether it uses a plan.

    agy can't say which kind of sign-in it has, so for Gemini signed in is enough:
    the bridge strips the paid key variables itself.
    """
    try:
        path = onboard._peer_pin(peer, active)["executable"]
    except ValueError:
        return None, False
    return path, peer == "gemini" or setup_cmd.uses_plan(peer, path, codex_home, active)


def record_path(home: str) -> str:
    """This setup's own notes, apart from the answers file of the manual route."""
    return os.path.join(home, ".agent-bridge", "onboarding", onboard.GUIDED_NOTES)


def save_record(home: str, record: dict[str, Any]) -> None:
    """Keep two copies, so one damaged file does not lock anyone out.

    Each carries a checksum, so any damage shows, whatever it looks like.
    """
    for path in (record_path(home), record_path(home) + ".copy"):
        store.atomic_write_json(path, {**record, "checksum": onboard.notes_checksum(record)})


def load_record(home: str) -> dict[str, Any]:
    try:
        return onboard.read_notes(record_path(home))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise Stop(str(exc)) from None


def other_folder(record: dict[str, Any]) -> str | None:
    """The folder the bridge was set up from, when it was not this one."""
    folder = record.get("folder")
    if not record.get("settings") or not isinstance(folder, str):
        return None
    return folder if not onboard._same_directory(folder, config.REPO_ROOT) else None


def settings_now(folder: str | None = None) -> str | None:
    """A fingerprint of the bridge's settings, or None when it has none."""
    content = onboard._bytes(config.local_config_path(folder))
    return hashlib.sha256(content).hexdigest() if content is not None else None


def existing_setup(home: str, record: dict[str, Any]) -> dict[str, Any] | None:
    """Check the notes, or read what an earlier manual setup left behind."""
    if os.environ.get(config.CONFIG_ENV):
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   f"Its settings come from {config.CONFIG_ENV}. Remove that, then run this again.")
    if packaged.enabled() or os.path.lexists(packaged.config_path(home)):
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   "Ask Claude or Codex to update the Agent Bridge plugin.")
    if record.get("settings"):
        if other_folder(record) and record["answers"].get("automatic_delegation", {}).get("enabled"):
            raise cannot_move_delegation()
        # In another folder these are the settings of the copy the apps start now.
        if settings_now(other_folder(record)) in {None, *record["settings"]}:
            return None  # None: a new copy took the folder's place, so its settings must be made again.
        raise Stop("Agent Bridge is already set up, and its settings have changed since. Nothing was "
                   "changed now. If something is wrong, ask Claude or Codex to check Agent Bridge.")
    return manual_setup(home)


def cannot_move_entry(path: str, name: str, answers_path: str) -> Stop:
    return Stop(f"Agent Bridge is set up another way and nothing was changed. The {name} entry in {path} "
                f"could not be matched to the earlier setup. Ask Claude or Codex to check that entry "
                f"and restore the original answers file at {answers_path}, then run setup again.")


def cannot_move_delegation() -> Stop:
    return Stop("This setup can't move background building yet. Ask Claude or Codex to upgrade Agent Bridge "
                'by following "Upgrading from an earlier version" in README.md.')


def manual_entries(paths: dict[str, str], answers_path: str) -> tuple[str, dict[tuple[str, str], Any]]:
    """Read the personal lists and keep only entries that could belong to the bridge."""
    codex = ""
    entries: dict[tuple[str, str], Any] = {}
    for key in ("codex_toml", "claude_json", "desktop_json"):
        try:
            text = (onboard._bytes(paths[key]) or b"").decode("utf-8-sig")
            if key == "codex_toml":
                codex = text
                servers = tomllib.loads(text).get("mcp_servers", {})
            else:
                servers = json.loads(text if text.strip() else "{}").get("mcpServers", {})
        except (OSError, ValueError, AttributeError):
            raise Stop(f"Setup can't read the server list in {paths[key]}. "
                       "Ask Claude or Codex to fix that file, then run setup again.") from None
        if not isinstance(servers, dict):
            raise cannot_move_entry(paths[key], "server list", answers_path)
        for name, entry in servers.items():
            if name == "agent-bridge-orchestration":
                raise cannot_move_delegation()
            if name in {"claude-peer", "codex-peer", "local-peer"} or onboard.looks_like_a_bridge(entry):
                entries[key, name] = entry
    return codex, entries


def manual_setup(home: str) -> dict[str, Any] | None:
    paths = onboard._paths(home)
    answers_path = onboard.default_answers_path(home)
    codex, entries = manual_entries(paths, answers_path)
    if competing := packaged_setup.find_competing_registration(home, include_personal=False):
        raise cannot_move_entry(competing, "codex-peer", answers_path)
    if not entries:
        if settings_now() is None:
            return None
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   "If something is wrong, ask Claude or Codex to check Agent Bridge.")
    key, name = next((position for position in entries if position[1] in {"claude-peer", "codex-peer"}),
                     next(iter(entries)))
    try:
        saved = onboard._bytes(answers_path)
        if saved is None:
            raise FileNotFoundError(answers_path)
        answers = onboard.load_answers(answers_path)
        if onboard._bytes(answers_path) != saved:
            raise ValueError("answers changed while being read")
    except (OSError, ValueError):
        raise cannot_move_entry(paths[key], name, answers_path) from None
    if answers["automatic_delegation"]["enabled"]:
        raise cannot_move_delegation()
    entry = entries[key, name]
    if (not isinstance(entry, dict) or not isinstance(entry.get("command"), str)
            or not isinstance(entry.get("args"), list) or not entry["args"]
            or not isinstance(entry["args"][0], str)
            or not all(map(os.path.isabs, (entry["command"], entry["args"][0])))):
        raise cannot_move_entry(paths[key], name, answers_path)
    python, folder = entry["command"], os.path.dirname(entry["args"][0])
    earlier = onboard.Earlier(python, folder)
    targets = {"Codex": "codex_toml", "Claude Code": "claude_json",
               "Claude Desktop": "desktop_json", "Gemini": "gemini_json"}
    expected = {(targets[row["target"]], row["name"]): onboard.started_by(
        {"command": row["command"], "args": row["args"]}, earlier)
        for row in onboard.plan(answers, config.REPO_ROOT)["registrations"]}
    for name, entry in onboard.gemini_servers(home).items():
        if name == "agent-bridge" or onboard.looks_like_a_bridge(entry):
            entries["gemini_json", name] = entry
    for key, name in dict.fromkeys([*entries, *expected]):
        command = expected.get((key, name))
        if (command is None or entries.get((key, name)) != command
                or key == "codex_toml" and onboard._remove_toml_registration(
                    paths[key], name, command, codex) is None):
            raise cannot_move_entry(paths[key], name, answers_path)
    settings = settings_now(folder)
    if settings is not None:
        active = config.load(config.local_config_path(folder))
        if active.peer_enabled("gemini") != ("gemini" in onboard.chosen_peers(answers)):
            raise cannot_move_entry(paths["gemini_json"], "agent-bridge", answers_path)
    return {"answers": answers, "folder": folder, "python": python, "settings": [settings],
            "manual_upgrade": True, "manual_answers_sha256": store.sha256_bytes(saved)}


def restart_with_its_python(record: dict[str, Any], run: Callable[..., Any]) -> int | None:
    """Keep using the Python that Claude and Codex were told to start."""
    python = record.get("python")
    if not record.get("settings") or python == onboard._portable_python() or RESTARTED in os.environ:
        return None
    if not os.path.isfile(str(python)):
        return None  # It was replaced, for example by a newer version. This one takes its place.
    done = run([python, "-I", os.path.join(config.REPO_ROOT, "setup_bridge.py"), "start"],
               check=False, env={**os.environ, RESTARTED: "1"})
    return int(done.returncode)


def earlier_start(record: dict[str, Any]) -> onboard.Earlier:
    """What the apps may still be told to start: a Python that is gone, another folder, or both."""
    python = record.get("earlier_python") or record.get("python")
    folder = record.get("earlier_folder") or other_folder(record)
    return onboard.Earlier(
        python if record.get("settings") and isinstance(python, str) and not os.path.isfile(python) else None,
        os.path.realpath(folder) if folder else None)  # As the apps' lists spell it.


def use_this_folder(record: dict[str, Any], ask: Callable[[str], str]) -> None:
    """A newer download lands in a folder of its own, so ask before the apps are pointed at it."""
    folder = other_folder(record)
    if not folder:
        return
    if not os.path.isfile(os.path.join(folder, "setup_bridge.py")):
        print("The earlier Agent Bridge folder was moved or deleted. This copy takes its place.")
    elif not yes(f"Agent Bridge was set up from another folder: {folder}\n"
                 f"Use this copy instead: {config.REPO_ROOT}?", ask):
        raise Stop("Nothing was changed.")


def turn_off_gemini(home: str, record: dict[str, Any], folder: str | None = None) -> dict[str, Any]:
    """Make a no hold at once, whatever happens in the rest of setup. Returns the notes that go with it.

    When another folder is still the one in use, the no is written there."""
    path = config.local_config_path(folder)
    record = {**record, "answers": {**record["answers"], "gemini": {"enabled": False}}}
    while True:
        before = settings_now(folder)
        overlay = store.read_json(path)
        peers = overlay.get("peers", {})
        overlay["peers"] = {**peers, "gemini": onboard.gemini_off(peers.get("gemini", {}))}
        planned = onboard.settings_bytes(overlay)
        # Both fingerprints first, so a window closed in between can still be continued.
        new = hashlib.sha256(planned).hexdigest()
        save_record(home, {**record, "settings": [sha for sha in (before, new) if sha]})
        if settings_now(folder) == before:
            break  # Else something was saved just now, so start again from that.
    store.atomic_write_bytes(path, planned)
    record = {**record, "settings": [new]}
    save_record(home, record)
    print("Gemini is off now.")
    return record


def wants_gemini(record: dict[str, Any], ask: Callable[[str], str]) -> bool | None:
    """The answer about Gemini, or None where it is not offered."""
    if sys.platform == "win32":
        print("Gemini isn't part of the Windows setup yet.")
        return None
    saved = record.get("answers") or {}
    if saved.get("directions", "both") != "both":
        return None
    last = saved.get("gemini")
    return yes("Do you also want to use Google's Gemini?", ask,
               last["enabled"] if last else not saved and bool(installed("gemini")))


def answer_peer_offers(active: config.Config, last: dict[str, bool], ask: Callable[[str], str]):
    """Only offer installed programs. Keep the last answer even if a check fails."""
    paths, route = {}, None
    last = dict(last)
    for peer in config.ANSWER_ONLY_PEERS:
        path = preflight.discover_executable(peer)
        if not path:
            continue
        if peer == "hermes":
            try:
                route = answer_peer_check.hermes_route(active, path)
            except (BrokerError, OSError, ValueError):
                print("Hermes is off because the bridge could not tell which service it uses, so run hermes model.")
                paths[peer] = None
                continue
            intro = f"Hermes is set to {route[1]}."
        else:
            intro = ("Grok is being tested. It uses your own plan. "
                     "We don't know what Grok does when your plan runs out.")
        selected = last[peer] = yes(f"{intro} Do you want to ask {peer.capitalize()} questions?",
                                    ask, last.get(peer) is True)
        paths[peer] = os.path.abspath(path) if selected else None
    return paths, route, last


def allow_hermes_client(route, home: str, ask: Callable[[str], str]):
    service, display = route
    choice = {"allow": True, **service}
    return choice if yes(f"Hermes decides which service each question goes to. It is set to {display}, and it can "
                         "also use others you set up in Hermes. May it get client questions?", ask,
                         operator_settings.peer_client_choice("hermes", home) == choice) else None


def finish_answer_peers(candidate: config.Config, specs: dict[str, Any], paths: dict[str, str | None],
                        route, clients: bool, home: str, ask: Callable[[str], str]):
    choices, tested = {}, {}
    for peer in config.ANSWER_ONLY_PEERS:
        path = paths.get(peer)
        if not path:
            if peer in specs or peer in paths:
                specs.setdefault(peer, {})["enabled"] = False
            continue
        spec = specs.setdefault(peer, {})
        needs_check = spec.get("enabled") is not True or spec.get("executable") != path
        spec.update(enabled=True, executable=path, follow_updates=True)
        cfg = config.Config(config.merge(candidate.raw, {"peers": {peer: spec}}), candidate.path)
        category = ErrorCategory.OK
        if needs_check:
            print(f"Asking {peer.capitalize()} a test question. The first answer can take a few minutes.")
            category, identity = answer_peer_check.ask(peer, cfg, expected_service=route[0] if peer == "hermes" else None)
            if identity is not None:
                tested[peer] = identity
        elif peer == "grok":
            try:
                grok_backend.require_plan(cfg, path)
            except BrokerError as exc:
                category = exc.category
            except OSError:
                category = ErrorCategory.PEER_SPAWN_FAILURE
        if category is not ErrorCategory.OK:
            reason = answer_peer_check.problem(peer, category)
            print(f"{peer.capitalize()} is off because {reason}.")
            spec["enabled"] = False
        elif clients:
            if peer == "hermes":
                choice = allow_hermes_client(route, home, ask)
                if choice:
                    choices[peer] = choice
            elif yes("May Grok send client questions to xAI?", ask,
                     operator_settings.peer_client_choice(peer, home) is True):
                choices[peer] = True
    return choices, tested


def wants_background(record: dict[str, Any], ask: Callable[[str], str]) -> bool:
    if sys.platform != "darwin":
        return False
    saved = record.get("answers", {})
    last = saved.get("automatic_delegation", {}).get("enabled", False)
    work = {"codex_to_claude": "Claude to do work for Codex",
            "claude_to_codex": "Codex to do work for Claude"}.get(
                saved.get("directions"), "Claude and Codex to do work for each other")
    return yes(f"Do you also want {work} in the background? "
               "Background jobs make changes in a separate copy of a project you allow "
               "and return those changes for review.", ask, record.get("background_choice", last))


def developer_tools(ask: Callable[[str], str], run: Callable[..., Any]) -> bool:
    """Background jobs use Git, and a new Mac has only a stand-in that opens Apple's installer."""
    if verify_policy.macos_developer_dir():
        return True
    if not yes("Background work needs Apple's free developer tools, which this Mac doesn't have yet. "
               "Open Apple's installer now?", ask):
        print("Background work stays off. The rest of setup goes on.")
        return False
    run(["/usr/bin/xcode-select", "--install"], check=False)
    # Its window can open behind the others. Once it is there, this brings it to the front.
    time.sleep(2)
    run(["/usr/bin/open", "/System/Library/CoreServices/Install Command Line Developer Tools.app"],
        check=False, stderr=subprocess.DEVNULL)
    raise Stop("Click Install in Apple's window. It can take a while. When it says the software was installed, "
               "run this again.")


def background_claude(active: config.Config, home: str, building: bool, was_building: bool) -> None:
    """Point the consultation candidate at the same sign-in as build jobs."""
    if not building and not was_building:
        return
    spec = active.raw["peers"]["claude"]
    extra = dict(spec.get("extra_env") or {})
    directory = claude_config.canonical_config_path(home)
    if building:
        try:
            if not os.path.lexists(directory):
                store.secure_mkdir(directory)
            claude_config.checked_config_dir(directory, home=home)
        except (OSError, claude_config.ConfigDirError):
            raise Stop("Setup couldn't open a private Claude sign-in folder. "
                       "Ask Claude or Codex to check the bridge's Claude sign-in folder, then run setup again.") from None
        extra.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR", None)
        extra["CLAUDE_CONFIG_DIR"] = directory
    elif extra.get("CLAUDE_CONFIG_DIR") == directory:
        extra.pop("CLAUDE_CONFIG_DIR")
    if extra:
        spec["extra_env"] = extra
    else:
        spec.pop("extra_env", None)


def start_background(home: str) -> bool:
    """Start the service, or load it again: a running one keeps the version and the Python it started with.

    launchd's own state decides each step. Its commands can time out and still have worked.
    """
    plist = delegation.launch_agent_path(home)

    def becomes(*wanted: str, start: bool = False) -> str:
        deadline = time.monotonic() + 10
        while True:
            if start:
                delegation.activate_launch_agent(plist, apply=True)
            status = str(delegation.launch_agent_status(home).get("status"))
            if status in wanted or time.monotonic() >= deadline:
                return status
            time.sleep(0.2)

    status = becomes("active", "inactive")
    if status == "active":
        queue = Path(delegation.paths_for(home, config.REPO_ROOT)["execution_queue_root"])
        # After this request the service takes no more jobs, so a slow unload can't cut one off. A service
        # that can't be unloaded acts on it too: it closes, and launchd starts it again with the new version.
        request = queue / ".execution-restart-request.json"
        try:
            with store.file_lock(str(queue / ".execution-restart.lock"), timeout=10):
                idle = restart_worker._running_jobs(str(queue)) == 0
                if idle:
                    store.atomic_write_json(str(request), {"restart": True})
        except OSError:
            idle = False
        if not idle:
            print("\nA background job may still be running, so the background service wasn't updated. "
                  "Run setup again when that job has finished.")
            return True
        delegation.deactivate_launch_agent(plist, apply=True)
        status = becomes("inactive")
        if status != "inactive":
            print("\nThe background service may still be the earlier version. Restart this Mac to finish the update.")
            return True
        with contextlib.suppress(OSError):  # If it stays, the new service only starts once more.
            request.unlink(missing_ok=True)
    return status == "inactive" and becomes("active", start=True) == "active"


def stop_background(home: str, answers: dict[str, Any]) -> None:
    root = config.REPO_ROOT
    paths = onboard._paths(home, root=root)
    answers = {**answers, "automatic_delegation": {"enabled": True}}
    report = onboard.uninstall(answers, root, home=home, delegation_only=True)
    receipt = store.read_json_or_none(paths["delegation_receipt"]) or {}
    installed_config = onboard._bytes(paths["delegation_config"])
    owns_service = (receipt.get("launch_agent_plist_path") == paths["launch_agent"]
                    and installed_config is not None
                    and receipt.get("config_sha256") == store.sha256_bytes(installed_config))
    if report["launch_agent_deactivation"] is not None or owns_service:
        if delegation.launch_agent_status(home)["status"] != "inactive":
            running = restart_worker._running_jobs(delegation.paths_for(home, root)["execution_queue_root"])
            if running is None:
                raise Stop("Setup couldn't tell whether a background job is running, so background work is still on. "
                           "Ask Claude or Codex to check Agent Bridge.")
            if running:
                raise Stop("A background job is still running, so background work is still on. "
                           "Run setup again when that job has finished.")
        # launchd answers before the service has closed, and allows it 20 seconds. Its state decides.
        delegation.deactivate_launch_agent(paths["launch_agent"], apply=True)
        deadline = time.monotonic() + 30
        while (left := delegation.launch_agent_status(home)["status"]) != "inactive" and time.monotonic() < deadline:
            time.sleep(0.2)
        if left != "inactive":
            raise Stop("The background service couldn't stop. Ask Claude or Codex to check Agent Bridge.")
    elif delegation.launch_agent_status(home)["status"] not in {"inactive", "unsupported_platform"}:
        raise Stop("Setup couldn't confirm it owns the background service. Ask Claude or Codex to check Agent Bridge.")
    report = onboard.uninstall(answers, root, home=home, apply_changes=True, delegation_only=True)
    if paths["launch_agent"] in report["would_change"] and os.path.lexists(paths["launch_agent"]):
        raise Stop("Setup couldn't remove the file that starts background building. Run setup again to retry.")
    gate_receipt = store.read_json_or_none(gate.install_paths(home)["receipt"]) or {}
    if gate_receipt.get("config") == os.path.realpath(paths["delegation_config"]):
        for client in ("claude", "codex"):
            try:
                gate.install(home, root, paths["delegation_config"], (client,), apply=True, remove=True)
            except ValueError:
                print(f"Setup kept a {client.title()} hook that it couldn't match to the earlier setup.")
    if report["preserved_conflicts"]:
        print("Setup kept background building settings that had been changed.")


def approval_card(on: bool, run: Callable[..., Any], folders: list[str] | None = None) -> bool:
    """Add or remove the yes or no card in the person's own Claude app. Setup never depends on it.

    ``folders`` are the bridge folders setup added a card from. False means one may still be there.
    """
    name, ours = "agent-bridge-approvals", False
    cards = {os.path.realpath(os.path.join(folder, "approval-card")) for folder in folders or []}

    def claude(*args: str) -> str:
        return run([program, *args], check=True, timeout=120, stdin=subprocess.DEVNULL, text=True,
                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   env=runner.env_with_script_runtime(program, env)).stdout

    def whose() -> bool | None:
        """True when the list with the card's name is setup's own, False for someone else's, None for no such list."""
        for one in json.loads(claude("plugin", "marketplace", "list", "--json")):
            if one.get("name") == name:
                return one.get("source") == "directory" and os.path.realpath(str(one.get("path"))) in cards
        return None

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(NOT_FOR_SIGN_IN)}
    try:
        program = installed("claude")[0]
        if on:
            version = re.match(r"(\d+)\.(\d+)\.(\d+)", claude("--version"))
            if not version or tuple(map(int, version.groups())) < CARD_NEEDS_CLAUDE:
                raise ValueError("this Claude can't run the card")
            # Adding a name twice would take it from whoever has it now.
            if whose() is False:
                raise ValueError("another list has this name")
            claude("plugin", "marketplace", "add", os.path.join(config.REPO_ROOT, "approval-card"))
            claude("plugin", "install", f"{name}@{name}")
            return True
        # Someone else's list may have the same name. Remove only the one setup added.
        ours = whose() is True
        if ours:
            claude("plugin", "marketplace", "remove", name)  # This removes the card too.
        return True
    except (AttributeError, IndexError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        if on:
            print("\nClaude couldn't add the card that asks for your permission, so you'll be given a command "
                  "to run instead. Update Claude and run setup again to add the card.")
        elif ours:
            print("\nClaude couldn't remove the card that asks for your permission. Run setup again to remove it.")
        return False


def refuse_other_gemini_entry(home: str, first_time: bool, earlier: onboard.Earlier | None = None) -> None:
    """Only after a yes to Gemini. Its own list is of no concern to anyone who doesn't use it."""
    ours = onboard._command("gemini", config.REPO_ROOT)
    for name, value in onboard.gemini_servers(home).items():
        if ((name == "agent-bridge" or first_time and onboard.looks_like_a_bridge(value))
                and value != ours and value != (onboard.started_by(ours, earlier) or ours)):
            raise Stop(f"Gemini already has a different connection named {name}, so nothing was changed. Run this "
                       "again and answer no to Gemini, or first remove that connection from this file: "
                       + onboard._paths(home)["gemini_json"])


def install_missing(peers: tuple[str, ...], ask: Callable[[str], str], run: Callable[..., Any]) -> None:
    missing = [peer for peer in peers if not installed(peer)]
    if not missing:
        return
    names = together([NAMES[peer] for peer in missing])
    winget = shutil.which("winget") if sys.platform == "win32" else None
    if not winget:
        pages = "\n".join(f"  {NAMES[peer]}: {setup_cmd.INSTALL_PAGES[peer]}" for peer in missing)
        raise Stop(f"{names} must be installed first:\n{pages}\nThen run this again.")
    if not yes(f"{names} must be installed. Do it now with Windows' own installer?", ask):
        raise Stop("Nothing was installed. Run this again when you are ready.")
    for peer in missing:
        print(f"\nInstalling {NAMES[peer]}. If it seems stuck, look for a permission box in the taskbar.")
        run([winget, "install", "--id", setup_cmd.WINGET_IDS[peer], "--exact", "--source", "winget"],
            check=False)
        if not installed(peer):
            raise Stop(f"{NAMES[peer]} did not install. Get it from {setup_cmd.INSTALL_PAGES[peer]}, "
                       "then run this again.")


def keep_private(*folders: str) -> None:
    """The sign-in and the settings go here, so check first that only this person can read them."""
    for folder in folders:
        try:
            preflight.assert_folder_secure(folder)
        except BrokerError:
            raise Stop("Other people who use this computer may be able to read this folder, so setup "
                       "stopped. Ask whoever looks after this computer to make it readable only by you, "
                       f"then run this again: {folder}") from None


def sign_in(peers: tuple[str, ...], codex_home: str, ask: Callable[[str], str],
            run: Callable[..., Any], active: config.Config, *, building: bool = False) -> None:
    for peer in peers:
        name = NAMES[peer]
        plan_words = "" if peer == "gemini" else " with a plan"
        path, plan = on_a_plan(peer, codex_home, active)
        if not plan:
            extra = (" The bridge keeps its own Codex sign-in, so this is needed even if you already use Codex."
                     if peer == "codex" else "")
            if path:
                extra = (" It is signed in now, but not clearly with a plan, so questions could cost extra. "
                         "This replaces that sign-in.")
            if peer == "claude" and building:
                extra = " The bridge keeps one private Claude sign-in for both questions and background work."
            yours = "" if peer == "gemini" else " with your plan"
            if not yes(f"\nNext, sign in to {name}{yours}. A web page will open.{extra} Open it now?", ask):
                raise Stop(f"{name} is not signed in{plan_words} yet. Run this again when you are ready.")
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(NOT_FOR_SIGN_IN)}
            words = ["auth", "login", "--claudeai"] if peer == "claude" else ["login"]
            if peer == "codex":
                env["CODEX_HOME"] = codex_home
            elif peer == "claude" and building:
                env["CLAUDE_CONFIG_DIR"] = active.peer_extra_env(peer)["CLAUDE_CONFIG_DIR"]
            program = path or installed(peer)[0]
            run([program, *words], check=False, env=runner.env_with_script_runtime(program, env))
            if not on_a_plan(peer, codex_home, active)[1]:
                raise Stop(f"{name} is not signed in{plan_words} yet. Run this again to retry.")
        print(f"{name}: signed in.")


def choices(home: str, record: dict[str, Any], gemini: bool | None,
            ask: Callable[[str], str], active: config.Config | None = None) -> dict[str, Any]:
    saved = onboard.validate_answers(record["answers"]) if record.get("answers") else None
    # Where Gemini isn't offered, a yes from before must not stay.
    third = ({"gemini": {"enabled": bool(gemini)}} if gemini is not None or "gemini" in (saved or {}) else {})
    # That file belongs to the person. What it says stays until they answer again, and other routes there
    # are left alone. The first time, a yes that was already there is not offered as their answer.
    legacy = [active.raw.get("client_derived_routes", [])] if active and record.get("settings") else None
    routes = sorted(operator_settings.client_derived_routes(home, legacy=legacy))
    clients = bool(saved) and "peer" in routes
    # An answer from an unfinished run that the file doesn't agree with is asked again, never offered.
    outdated = saved and not any(record.get("settings") or ()) and ("peer" in saved["client_derived_routes"]) != clients
    names = together([peer.title() for peer in onboard.chosen_peers(third)])
    # Adding Gemini shows work to one more company, so the whole question is asked again.
    one_more = saved and gemini and "gemini" not in onboard.chosen_peers(saved)
    if saved and not one_more and not outdated:
        last = {"baseline": f"{names} may share your own work, {'and' if clients else 'but not'} client data",
                "strict": "the bridge refuses anything marked as your own work"
                + (", but not client data" if clients else " or client data"),
                "custom": "you chose what each assistant can see. Client data sharing is "
                + ("on" if clients else "off")}[saved["privacy"]["mode"]]
        if yes(f"\nYour choice last time: {last}. Keep that choice?", ask):
            return {**saved, "client_derived_routes": routes, **third}
    who = ("belong to three companies, Anthropic, OpenAI and Google. They can ask each other, so "
           "count every question as seen by all three" if gemini else
           "belong to two companies, Anthropic and OpenAI. When one asks the other, both see the question")
    share = yes(f"\n{names} {who}, and Codex may be able to read other files on this computer.\n"
                "The bridge can't spot passwords, so leave those out.\n"
                "May they share your own work? If not, the bridge refuses anything marked as your work or "
                "client data, but it goes by that mark, not by what the text says.", ask)
    companies = "Anthropic, OpenAI and Google" if gemini else "Anthropic and OpenAI"
    clients = share and yes(
        f"\nMay they share client data too? It goes to {companies} through your own accounts.\n"
        "Even then, the bridge refuses a client question when it finds an ID, account or phone number or an "
        "email address in it.\nTo change this later, open setup again.", ask, clients and not one_more)
    routes = sorted({*routes, "peer"} if clients else {*routes} - {"peer"})
    desktop = (saved["targets"]["claude_desktop"] if saved
               else os.path.isdir(os.path.dirname(onboard._paths(home)["desktop_json"])))
    return onboard.validate_answers({
        "version": onboard.ANSWERS_VERSION, "directions": "both",
        "targets": {"codex": True, "claude_code": True, "claude_desktop": desktop},
        "local_ollama": {"enabled": False}, "automatic_delegation": {"enabled": False},
        **(saved or {}), "privacy": {"mode": "baseline" if share else "strict", "peers": {}},
        "client_derived_routes": routes, **third})


def client_file(home: str) -> bytes | None:
    """What the client data setting's file holds now. One that can't be used stops setup."""
    operator_settings.usable_document(home)
    text = operator_settings.read_text(home)
    return None if text is None else text.encode()


def client_data_answer(home: str, answers: dict[str, Any], before: bytes | None) -> bytes | None:
    """What that file must still hold at the end. A no is saved at once, a yes only then."""
    if client_file(home) != before:  # First, because the steps below make its folder private again.
        raise Stop(CLIENT_DATA_CHANGED)
    setting = operator_settings.resolve(home)
    routes, new = setting.routes, frozenset(answers["client_derived_routes"])
    if new - routes:
        keep_private(os.path.dirname(setting.path))
    # Where the file doesn't decide, an older setup's own setting still counts, so a no is written there too.
    stale_choices = "peer" not in new and any(
        operator_settings.peer_client_choice(peer, home) is not None for peer in config.ANSWER_ONLY_PEERS)
    if routes - new or "peer" not in new and (setting.source != operator_settings.SOURCE_OPERATOR or stale_choices):
        with store.file_lock(os.path.join(home, ".agent-bridge", "onboarding", "install.lock")):
            if client_file(home) != before:
                raise Stop(CLIENT_DATA_CHANGED)
            before = operator_settings.with_routes(new, home)
            store.atomic_write_bytes(setting.path, before)
        if "peer" in routes:
            print("Client data is off now.")
    return before


def live_check(candidate_path: str, results_path: str, already_on: bool,
               ask: Callable[[str], str], run: Callable[..., Any], *, jobs: int = 0,
               confirmed: bool = False) -> None:
    candidate = config.load_effective(candidate_path)
    state = "Your earlier setup is still on." if already_on else "Setup is not finished yet."

    def passed() -> bool:
        try:
            setup_cmd.validate_promotion(candidate, store.read_json(results_path), accept_short=True)
        except (OSError, ValueError):
            return False
        return True

    ready = passed()
    if ready and not jobs:
        print("The live check already passed.")
        return
    peers = list(setup_cmd._configured_versions(candidate))  # What the check itself will ask.
    counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, len(peers) * (len(peers) - 1))
    questions = sum(counts[kind] for kind in ("reachability_probes", "one_turn_calls",
                                              "three_turn_calls", "schema_pressure_calls"))
    uses = ("your Claude and Codex plans and your Gemini sign-in, and takes several minutes"
            if "gemini" in peers else "your Claude and Codex plans and takes a few minutes")
    work = f"{0 if ready else questions} short made-up questions"
    if jobs:
        work += f" and {jobs} small made-up test jobs"
    if not confirmed and not yes(f"\nLast step: a live check with {work}. It uses {uses}.\n"
                                "Run it, then finish setup?", ask):
        raise Stop(f"{state} Run this again to finish.")
    if ready:
        return
    run([sys.executable, "-I", os.path.join(config.REPO_ROOT, "canaries", "run_canaries.py"),
         "--config", candidate_path, "--direction", "both", "--short", "--out", results_path], check=False)
    if not passed():
        raise Stop(f"The live check did not pass. {state} The lines above say why. Run this again to retry.")


def building_passed(results: Any, staged: dict[str, Any], directions: tuple[str, ...]) -> bool:
    try:
        return delegation.validate_evidence(results, staged, required_directions=directions,
                                            local_worker_required=False)["overall"] == "enabled"
    except ValueError:
        return False


def building_check(path: str, staged: dict[str, Any], callers: tuple[str, ...],
                   candidate: config.Config, evidence_path: str) -> str | None:
    directions = delegation.required_directions_for(callers)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            results = delegation_verify.run(path, callers=callers, peer_config=candidate)
        if building_passed(results, staged, directions):
            store.atomic_write_json(evidence_path, results)
            return None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return "Setup couldn't finish the background test."
    failed = [direction.split("->")[1] for direction in directions
              if not building_passed(results, staged, (direction,))]
    names = together([name.title() for name in failed])
    return f"The small background test for {names} didn't pass."


def is_inside(path: str, folder: str) -> bool:
    """Whether reaching ``path`` needs ``folder``, by any spelling and before or after links."""
    return os.path.isdir(folder) and any(
        os.path.isdir(parent) and os.path.samefile(parent, folder)
        for start in (os.path.abspath(path), os.path.realpath(path)) for parent in Path(start).parents)


def offer_daily_check(home: str, ask: Callable[[str], str], notes: dict[str, Any], moved: str | None = None) -> bool:
    """Whether the nightly check matches the answer and needs nothing from ``moved``, the earlier folder."""
    try:
        windows = sys.platform == "win32"
        original = read_error = None
        if windows:
            try:
                original = drift.read_schedule(home)
            except OSError as exc:
                read_error = exc
        present = original is not None if windows else os.path.lexists(drift.schedule_path(home))
        opted_out = qualification._settings(home).get("auto_requalify") is False
        enabled = yes(DAILY_QUESTION, ask, not opted_out and (present or not notes.get("daily_check_offered")))
        notes["daily_check_offered"] = True
        save_record(home, notes)
        if read_error is not None:
            raise read_error
        try:
            if not windows:
                original = drift.read_schedule(home)
            settings = drift.existing_schedule(original) if original is not None else None
        except (IsADirectoryError, ValueError, plistlib.InvalidFileException, ExpatError, OverflowError, TypeError):
            print("The nightly check schedule was left alone because it was edited.")
            return False
        if enabled:
            if settings and not os.path.isfile(settings):
                print(f"The nightly check was left as it is because its settings file can't be found: {settings}\n"
                      "Put the file back and run setup again. To use the usual settings instead, run setup and say no "
                      "to the nightly check, then run it again and say yes.")
                return False
            drift.install_schedule(settings, home=home)
            settings = drift.existing_schedule(drift.read_schedule(home))
            if settings and moved and is_inside(settings, moved):
                print(f"Keep the earlier folder too. The nightly check uses a settings file in it: {settings}")
                return False
        elif original is not None or not windows:  # A Mac job can be loaded after its file is gone.
            drift.remove_schedule(home=home)
    except (drift.ScheduleBusy, drift.ScheduleNoPythonw, drift.ScheduleEdited) as exc:
        print(exc)
        return False
    except (Exception, KeyboardInterrupt):
        print("Setup couldn't change the nightly check.")
        return False
    return True


def setup(home: str, ask: Callable[[str], str] = input, run: Callable[..., Any] = subprocess.run) -> int:
    if not setup_cmd.is_durable(config.REPO_ROOT):
        raise Stop("This folder is in a temporary place. Move it to your home folder, then run this again.")
    record = load_record(home)
    manual = existing_setup(home, record)
    if manual:
        if not yes(f"Agent Bridge is already set up on this computer, from {manual['folder']}. "
                   "Upgrade it and keep its settings?", ask):
            raise Stop("Nothing was changed.")
        with only_window(home):
            if manual != existing_setup(home, load_record(home)):
                raise Stop("The earlier setup changed while this window was open. Run setup again.")
            save_record(home, manual)
        record = manual
    restarted = restart_with_its_python(record, run)
    if restarted is not None:
        return restarted
    with only_window(home):
        return finish(home, ask, run)


@contextlib.contextmanager
def only_window(home: str) -> Iterator[None]:
    """Two windows would share one plan, so an answer in one could start the other's live check."""
    held = store.file_lock(os.path.join(home, ".agent-bridge", "onboarding", "guided-setup.lock"), timeout=1)
    try:
        held.__enter__()
    except TimeoutError:
        raise Stop("Another Agent Bridge setup window is open. Finish or close that one, then run this again.") from None
    try:
        yield
    finally:
        held.__exit__(None, None, None)


def finish(home: str, ask: Callable[[str], str], run: Callable[..., Any]) -> int:
    folder = os.path.join(home, ".agent-bridge")
    candidate_path = os.path.join(folder, "candidates", "guided.json")  # Never the manual route's file.
    record = load_record(home)  # Another window may just have finished.
    if existing_setup(home, record):
        raise Stop("An earlier setup was found while this window was open. Run setup again.")
    if not record.get("manual_upgrade"):
        use_this_folder(record, ask)
    before = settings_now()
    moved = other_folder(record)
    if record.get("earlier_settings") and settings_now(moved) != record["settings"][-1]:
        # Setup wrote its notes, then closed before the new settings were saved. Go back to the earlier
        # folder's notes: from here on it is an ordinary move, or no move when this is that folder.
        if settings_now(record["earlier_folder"]) not in {None, record["earlier_settings"]}:
            raise Stop("The earlier Agent Bridge settings changed while setup was running. "
                       "Ask Claude or Codex to check Agent Bridge.")
        record = {**{key: value for key, value in record.items() if key not in {"earlier_folder", "earlier_settings"}},
                  "folder": record["earlier_folder"], "settings": [record["earlier_settings"]]}
        moved = other_folder(record)
    source_before = settings_now(moved)
    already_on = bool(record.get("settings")) and source_before is not None
    if record.get("manual_upgrade") and not already_on:
        print("The earlier Agent Bridge settings file is missing, so its settings can't be kept.")
    earlier = earlier_start(record)
    gemini = wants_gemini(record, ask)
    building = wants_background(record, ask)
    if gemini:
        refuse_other_gemini_entry(home, first_time=not record.get("settings"), earlier=earlier)
    elif gemini is False and already_on and config.load(config.local_config_path(moved)).peer_enabled("gemini"):
        record = turn_off_gemini(home, record, moved)
        source_before = settings_now(moved)
        if not moved:
            before = source_before
    source = config.local_config_path(moved)
    active = config.load(source) if source_before is not None else config.load()
    saved_settings = store.read_json(source) if source_before is not None else None
    answer_paths, hermes_route, last_answers = answer_peer_offers(active, record.get("answer_peers", {}), ask)
    if last_answers != record.get("answer_peers", {}):
        record = {**record, "answer_peers": last_answers}
        save_record(home, record)
    answer_specs = {peer: active.raw["peers"].pop(peer)
                    for peer in config.ANSWER_ONLY_PEERS if peer in active.raw["peers"]}
    saved_hashes = record.get("settings") or []
    was_building = bool(saved_hashes and record["answers"].get("automatic_delegation", {}).get("enabled"))
    if len(saved_hashes) > 1 and source_before != saved_hashes[-1]:
        # The window can close after removing the service but before the switch back to ordinary sign-in.
        was_building |= active.peer_extra_env("claude").get("CLAUDE_CONFIG_DIR") == (
            claude_config.canonical_config_path(home))
    if sys.platform == "darwin":
        record = {**record, "background_choice": building}
        save_record(home, record)
        if building and not developer_tools(ask, run):
            building = False
            record = {**record, "background_choice": False}
            save_record(home, record)
        if was_building and not building:
            stop_background(home, record["answers"])
    earlier_active = copy.deepcopy(active) if building else active
    background_claude(active, home, building, was_building)
    operator_settings.usable_document(home)  # Before any sign-in: no answer could be saved there.
    peers = onboard.chosen_peers({"gemini": {"enabled": bool(gemini)}})
    install_missing(peers, ask, run)
    codex_home = os.path.expanduser(str(active.peer("codex").get("codex_home", "~/.agent-bridge/codex-home")))
    keep_private(active.state_root, codex_home)
    sign_in(peers, codex_home, ask, run, active, building=building)
    client_saved = client_file(home)
    answers = choices(home, record, gemini, ask, active)
    client_saved = client_data_answer(home, answers, client_saved)
    # That answer is in its own file now. An older copy kept in these settings could count again later.
    (saved_settings or {}).pop("client_derived_routes", None)
    fallback = False
    while True:
        answers["automatic_delegation"] = {"enabled": building}
        active.raw["client_derived_routes"] = []
        if not already_on:
            record = {**record, "answers": answers}
            save_record(home, record)
        try:
            plan = onboard.stage(answers, candidate_path, config.REPO_ROOT, home=home,
                                 follow_updates=True, active=active)
            candidate = config.load_effective(candidate_path)
            results_path = os.path.join(folder, "canary-results", f"guided-{plan['effective_config_sha256']}.json")
            onboard.check_apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home, earlier=earlier,
                                keep_disabled_background_entries=sys.platform == "darwin" and not building)
        except (OSError, ValueError):
            if building or was_building:
                raise Stop("Setup couldn't prepare the bridge's settings for background building. "
                           "Ask Claude or Codex to check the Agent Bridge settings.") from None
            raise
        building_results = None
        jobs = 0
        if building:
            callers = onboard.CALLERS[answers["directions"]]
            directions = delegation.required_directions_for(callers)
            building_path = plan["delegation_config_path"]
            staged = store.read_json(building_path)
            building_results = results_path.removesuffix(".json") + f"-{plan['delegation_config_sha256']}.json"
            try:
                cached = store.read_json(building_results)
            except (OSError, ValueError):
                cached = None
            if not building_passed(cached, staged, directions):
                jobs = len(directions)
        if building or fallback:
            live_check(candidate_path, results_path, already_on, ask, run, jobs=jobs, confirmed=fallback)
        else:
            live_check(candidate_path, results_path, already_on, ask, run)
        if not jobs:
            break
        problem = building_check(building_path, staged, callers, candidate, building_results)
        if not problem:
            break
        if not yes(f"{problem} Finish with background building off? "
                   "The ordinary Claude sign-in may need another check with the same made-up questions.", ask, False):
            raise Stop("Setup stopped. Run it again to retry the background test.")
        building, fallback = False, True
        record = {**record, "background_choice": False}
        save_record(home, record)
        if was_building:
            stop_background(home, record["answers"])
        active = earlier_active
        background_claude(active, home, False, was_building)
        sign_in(("claude",), codex_home, ask, run, active)
    if client_file(home) != client_saved:
        raise Stop(CLIENT_DATA_CHANGED)
    candidate = config.load_effective(candidate_path)
    answer_choices, answer_tested = finish_answer_peers(candidate, answer_specs, answer_paths, hermes_route,
                                                        "peer" in answers["client_derived_routes"], home, ask)
    planned = onboard.settings_bytes(onboard.activation_overlay(candidate, saved_settings, answer_specs))
    notes = {"answers": answers, "folder": config.REPO_ROOT, "python": onboard._portable_python()}
    if last_answers:
        notes["answer_peers"] = last_answers
    for key in ("manual_answers_sha256", "daily_check_offered", "approval_card"):
        if key in record:
            notes[key] = record[key]
    if client_file(home) != client_saved:
        raise Stop(CLIENT_DATA_CHANGED)
    if settings_now() != before or settings_now(moved) != source_before:
        raise Stop("The bridge's settings changed while setup was running, so nothing was changed now. "
                   "Ask Claude or Codex to check Agent Bridge.")
    # Written first, with both fingerprints, so a window closed halfway can still be continued.
    unfinished = {"earlier_python": earlier.python, "earlier_folder": earlier.folder,
                  "earlier_settings": source_before if moved else None,
                  "manual_upgrade": record.get("manual_upgrade")}
    save_record(home, {**notes, **{key: value for key, value in unfinished.items() if value}, "settings": [
        sha for sha in (before, hashlib.sha256(planned).hexdigest()) if sha]})
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # its report is for the manual route
            background = onboard.apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home,
                                       accept_short=True, earlier=earlier, delegation_results=building_results,
                                       operator_settings_before=client_saved, preserve_settings=saved_settings,
                                       answer_peers=answer_specs, answer_peer_choices=answer_choices,
                                       keep_disabled_background_entries=sys.platform == "darwin" and not building)
    except Exception:
        if settings_now() == before:  # Else it could not all be undone, and running this again finishes it.
            save_record(home, record)
        if building:
            raise Stop("Setup couldn't save the settings for background building. "
                       "Ask Claude or Codex to check the Agent Bridge settings.") from None
        raise
    final_notes = {**notes, "settings": [settings_now()]}
    save_record(home, final_notes)
    if answer_specs:
        drift.record_answer_peer_setup(home, answer_specs, answer_tested)
    python_runtime.record(home=home)
    # The last look, so Done is never said over a different answer, however late it was changed. The answer
    # must be in the file itself: without it, an older setup's own setting counts again.
    setting = operator_settings.resolve(home)
    if (setting.fail_closed or setting.source != operator_settings.SOURCE_OPERATOR
            or setting.routes != frozenset(answers["client_derived_routes"])
            or any(operator_settings.peer_client_choice(peer, home) != answer_choices.get(peer)
                   for peer in config.ANSWER_ONLY_PEERS)):
        raise Stop(CLIENT_DATA_CHANGED)
    if building:
        hook = (background or {}).get("gate") or {}
        if not hook.get("installed") or hook.get("policy_error"):
            raise Stop("Setup couldn't finish installing the background building hook. Run setup again to retry.")
        # Without these two, the service's first look raises an alert.
        settings = onboard._paths(home)["delegation_config"]
        with contextlib.suppress(Exception):
            StageRouter(orchestration_config.load(settings).capacity_db)
        with contextlib.suppress(Exception):
            drift.scheduled_baseline(settings, home=home)
        if not start_background(home):
            raise Stop("The background service couldn't start, so run setup again to retry.")
        # Noted first and until it is gone, so a later run can still remove it.
        final_notes["approval_card"] = sorted({*final_notes.get("approval_card", []), config.REPO_ROOT})
        save_record(home, final_notes)
        approval_card(True, run, final_notes["approval_card"])
    elif final_notes.get("approval_card") and approval_card(False, run, final_notes["approval_card"]):
        del final_notes["approval_card"]
        save_record(home, final_notes)
    daily_finished = sys.platform not in {"darwin", "win32"} or offer_daily_check(home, ask, final_notes, moved)
    apps = together([peer.title() for peer in peers])
    also = '  "Ask Gemini what it thinks of this plan."\n' if "gemini" in peers else ""
    for peer, spec in answer_specs.items():
        if spec["enabled"]:
            also += f'  "Ask {peer.capitalize()} what it thinks of this plan."\n'
    print(f"\nDone. Quit and reopen {apps}, then ask Claude:\n"
          f'  "Ask Codex what it thinks of this plan."\n{also}'
          f"Keep this folder where it is: {config.REPO_ROOT}")
    if moved and daily_finished and os.path.isdir(moved):
        print(f"After that, the earlier folder is no longer needed: {moved}")
    if gemini is False and already_on and installed("gemini"):
        print("If Gemini is open, quit it too. Until then it can still use the bridge.")
    if building:
        print("Open Codex once and accept the Agent Bridge hook when it asks.")
        print("The first time an assistant tries to hand off work in a new project, it will ask you to allow it.")
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv:
        print("usage: setup_bridge.py start")
        return 0 if argv[0] in {"-h", "--help"} else 2
    print("Agent Bridge setup\n")
    try:
        return setup(os.path.expanduser("~"))
    except Stop as stop:
        print(f"\n{stop}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nStopped. Run this again to continue.")
        return 1
    except (OSError, ValueError) as exc:
        print(f"\nSetup stopped: {exc}\nRun this again after fixing that.")
        return 1
