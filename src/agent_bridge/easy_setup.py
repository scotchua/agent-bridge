"""Guided setup for someone who has never used a terminal.

It adds no rule of its own. It installs what is missing, opens the sign-ins,
then runs the same stage, live check and apply steps as the manual route, and
every refusal in those steps still stops it. Running it again continues where
it stopped.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
from typing import Any, Callable, Iterator

from . import (config, onboard, operator_settings, packaged, packaged_setup, preflight, python_runtime, runner,
               setup_cmd, store)
from .errors import BrokerError
from .onboard import together

NAMES = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini"}
#: Settings like these could make a sign-in use a paid key, or save it where the
#: bridge does not look. The rest stays, because the web browser may need it.
NOT_FOR_SIGN_IN = ("ANTHROPIC_", "CLAUDE", "OPENAI_", "CODEX_", "AWS_", "GOOGLE_", "GEMINI_", "AGY_", "GCLOUD_",
                   "CLOUDSDK_", "AZURE_", "CLOUD_ML_", "VERTEX_")
RESTARTED = "AGENT_BRIDGE_SETUP_RESTARTED"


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
    return path, peer == "gemini" or setup_cmd.uses_plan(peer, path, codex_home)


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
            run: Callable[..., Any], active: config.Config) -> None:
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
            yours = "" if peer == "gemini" else " with your plan"
            if not yes(f"\nNext, sign in to {name}{yours}. A web page will open.{extra} Open it now?", ask):
                raise Stop(f"{name} is not signed in{plan_words} yet. Run this again when you are ready.")
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(NOT_FOR_SIGN_IN)}
            words = ["auth", "login", "--claudeai"] if peer == "claude" else ["login"]
            if peer == "codex":
                env["CODEX_HOME"] = codex_home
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
    if routes - new or "peer" not in new and setting.source != operator_settings.SOURCE_OPERATOR:
        with store.file_lock(os.path.join(home, ".agent-bridge", "onboarding", "install.lock")):
            if client_file(home) != before:
                raise Stop(CLIENT_DATA_CHANGED)
            before = operator_settings.with_routes(new, home)
            store.atomic_write_bytes(setting.path, before)
        if "peer" in routes:
            print("Client data is off now.")
    return before


def live_check(candidate_path: str, results_path: str, already_on: bool,
               ask: Callable[[str], str], run: Callable[..., Any]) -> None:
    candidate = config.load_effective(candidate_path)
    state = "Your earlier setup is still on." if already_on else "Setup is not finished yet."

    def passed() -> bool:
        try:
            setup_cmd.validate_promotion(candidate, store.read_json(results_path), accept_short=True)
        except (OSError, ValueError):
            return False
        return True

    if passed():
        print("The live check already passed.")
        return
    peers = list(setup_cmd._configured_versions(candidate))  # What the check itself will ask.
    counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, len(peers) * (len(peers) - 1))
    questions = sum(counts[kind] for kind in ("reachability_probes", "one_turn_calls",
                                              "three_turn_calls", "schema_pressure_calls"))
    uses = ("your Claude and Codex plans and your Gemini sign-in, and takes several minutes"
            if "gemini" in peers else "your Claude and Codex plans and takes a few minutes")
    if not yes(f"\nLast step: a live check with {questions} short made-up questions. It uses {uses}.\n"
               "Run it, then turn the bridge on?", ask):
        raise Stop(f"{state} Run this again to finish.")
    run([sys.executable, "-I", os.path.join(config.REPO_ROOT, "canaries", "run_canaries.py"),
         "--config", candidate_path, "--direction", "both", "--short", "--out", results_path], check=False)
    if not passed():
        raise Stop(f"The live check did not pass. {state} The lines above say why. Run this again to retry.")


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
    operator_settings.usable_document(home)  # Before any sign-in: no answer could be saved there.
    peers = onboard.chosen_peers({"gemini": {"enabled": bool(gemini)}})
    install_missing(peers, ask, run)
    codex_home = os.path.expanduser(str(active.peer("codex").get("codex_home", "~/.agent-bridge/codex-home")))
    keep_private(active.state_root, codex_home)
    sign_in(peers, codex_home, ask, run, active)
    client_saved = client_file(home)
    answers = choices(home, record, gemini, ask, active)
    client_saved = client_data_answer(home, answers, client_saved)
    # That answer is in its own file now. An older copy kept in these settings could count again later.
    active.raw["client_derived_routes"] = []
    (saved_settings or {}).pop("client_derived_routes", None)
    if not already_on:
        record = {**record, "answers": answers}
        save_record(home, record)
    onboard.stage(answers, candidate_path, home=home, follow_updates=True, active=active)
    # Each set of settings keeps its own result, so trying another one never costs the first its pass.
    fingerprint = config.effective_config_sha256(config.load_effective(candidate_path).raw)
    results_path = os.path.join(folder, "canary-results", f"guided-{fingerprint}.json")
    # Everything that could refuse at the end is asked now, before the live check is paid for.
    onboard.check_apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home, earlier=earlier)
    live_check(candidate_path, results_path, already_on, ask, run)
    planned = onboard.settings_bytes(setup_cmd.candidate_overlay(
        config.load_effective(candidate_path), preserve=saved_settings))
    notes = {"answers": answers, "folder": config.REPO_ROOT, "python": onboard._portable_python()}
    if "manual_answers_sha256" in record:
        notes["manual_answers_sha256"] = record["manual_answers_sha256"]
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
            onboard.apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home,
                          accept_short=True, earlier=earlier,
                          operator_settings_before=client_saved, preserve_settings=saved_settings)
    except Exception:
        if settings_now() == before:  # Else it could not all be undone, and running this again finishes it.
            save_record(home, record)
        raise
    save_record(home, {**notes, "settings": [settings_now()]})
    python_runtime.record(home=home)
    # The last look, so Done is never said over a different answer, however late it was changed. The answer
    # must be in the file itself: without it, an older setup's own setting counts again.
    setting = operator_settings.resolve(home)
    if (setting.fail_closed or setting.source != operator_settings.SOURCE_OPERATOR
            or setting.routes != frozenset(answers["client_derived_routes"])):
        raise Stop(CLIENT_DATA_CHANGED)
    apps = together([peer.title() for peer in peers])
    also = '  "Ask Gemini what it thinks of this plan."\n' if "gemini" in peers else ""
    print(f"\nDone. Quit and reopen {apps}, then ask Claude:\n"
          f'  "Ask Codex what it thinks of this plan."\n{also}'
          f"Keep this folder where it is: {config.REPO_ROOT}")
    if moved and os.path.isdir(moved):
        print(f"After that, the earlier folder is no longer needed: {moved}")
    if gemini is False and already_on and installed("gemini"):
        print("If Gemini is open, quit it too. Until then it can still use the bridge.")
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
