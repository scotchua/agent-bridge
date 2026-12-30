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


def on_a_plan(peer: str, codex_home: str) -> tuple[str | None, bool]:
    """The signed-in program the bridge would use, and whether it uses a plan.

    agy can't say which kind of sign-in it has, so for Gemini signed in is enough:
    the bridge strips the paid key variables itself.
    """
    try:
        path = onboard._peer_pin(peer, config.load())["executable"]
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
    return folder if os.path.realpath(folder) != os.path.realpath(config.REPO_ROOT) else None


def settings_now(folder: str | None = None) -> str | None:
    """A fingerprint of the bridge's settings, or None when it has none."""
    try:
        with open(config.local_config_path(folder), "rb") as source:
            return hashlib.sha256(source.read()).hexdigest()
    except FileNotFoundError:
        return None


def refuse_existing_setup(home: str, record: dict[str, Any]) -> None:
    """Stop before any cost when another setup already owns this computer."""
    if os.environ.get(config.CONFIG_ENV):
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   f"Its settings come from {config.CONFIG_ENV}. Remove that, then run this again.")
    if record.get("settings"):
        # In another folder these are the settings of the copy the apps start now.
        if settings_now(other_folder(record)) in {None, *record["settings"]}:
            return  # None: a new copy took the folder's place, so its settings must be made again.
        raise Stop("Agent Bridge is already set up, and its settings have changed since. Nothing was "
                   "changed now. If something is wrong, ask Claude or Codex to check Agent Bridge.")
    codex = tomllib.loads(onboard._read_text(onboard._paths(home)["codex_toml"])).get("mcp_servers", {})
    if (settings_now() or os.path.exists(packaged.config_path(home)) or packaged_setup.find_competing_registration(home)
            or "claude-peer" in codex or any(map(onboard.looks_like_a_bridge, codex.values()))):
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   "If something is wrong, ask Claude or Codex to check Agent Bridge.")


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
        overlay["peers"] = {**overlay.get("peers", {}), "gemini": {"enabled": False}}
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
    last = (record.get("answers") or {}).get("gemini")
    return yes("Do you also want to use Google's Gemini?", ask,
               last["enabled"] if last else bool(installed("gemini")))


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
            run: Callable[..., Any]) -> None:
    for peer in peers:
        name = NAMES[peer]
        plan_words = "" if peer == "gemini" else " with a plan"
        path, plan = on_a_plan(peer, codex_home)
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
            if not on_a_plan(peer, codex_home)[1]:
                raise Stop(f"{name} is not signed in{plan_words} yet. Run this again to retry.")
        print(f"{name}: signed in.")


def choices(home: str, record: dict[str, Any], gemini: bool | None,
            ask: Callable[[str], str]) -> dict[str, Any]:
    saved = onboard.validate_answers(record["answers"]) if record.get("answers") else None
    # Where Gemini isn't offered, a yes from before must not stay.
    third = ({"gemini": {"enabled": bool(gemini)}} if gemini is not None or "gemini" in (saved or {}) else {})
    # That file belongs to the person. What it says stays until they answer again, and other routes there
    # are left alone. The first time, a yes that was already there is not offered as their answer.
    routes = sorted(operator_settings.client_derived_routes(home))
    clients = bool(saved) and "peer" in routes
    # An answer from an unfinished run that the file doesn't agree with is asked again, never offered.
    outdated = saved and not record.get("settings") and ("peer" in saved["client_derived_routes"]) != clients
    names = together([peer.title() for peer in onboard.chosen_peers(third)])
    # Adding Gemini shows work to one more company, so the whole question is asked again.
    one_more = saved and gemini and "gemini" not in onboard.chosen_peers(saved)
    if saved and not one_more and not outdated:
        last = (f"{names} may share your own work, {'and' if clients else 'but not'} client data"
                if saved["privacy"]["mode"] == "baseline" else "the bridge refuses anything marked as your own work"
                + (", but not client data" if clients else " or client data"))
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
        "privacy": {"mode": "baseline" if share else "strict", "peers": {}},
        "local_ollama": {"enabled": False}, "automatic_delegation": {"enabled": False},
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
    refuse_existing_setup(home, record)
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
    refuse_existing_setup(home, record)
    use_this_folder(record, ask)
    moved = other_folder(record)
    already_on = bool(record.get("settings")) and settings_now(moved) is not None
    python_runtime.record(home=home)
    earlier = earlier_start(record)
    gemini = wants_gemini(record, ask)
    if gemini:
        refuse_other_gemini_entry(home, first_time=not record.get("settings"), earlier=earlier)
    elif gemini is False and already_on and config.load(config.local_config_path(moved)).peer_enabled("gemini"):
        record = turn_off_gemini(home, record, moved)
    operator_settings.usable_document(home)  # Before any sign-in: no answer could be saved there.
    peers = onboard.chosen_peers({"gemini": {"enabled": bool(gemini)}})
    install_missing(peers, ask, run)
    codex_home = os.path.expanduser(str(config.load().peer("codex").get("codex_home", "~/.agent-bridge/codex-home")))
    keep_private(config.load().state_root, codex_home)
    sign_in(peers, codex_home, ask, run)
    client_saved = client_file(home)
    answers = choices(home, record, gemini, ask)
    client_saved = client_data_answer(home, answers, client_saved)
    if not already_on:
        record = {**record, "answers": answers}
        save_record(home, record)
    before = settings_now()
    onboard.stage(answers, candidate_path, home=home, follow_updates=True)
    # Each set of settings keeps its own result, so trying another one never costs the first its pass.
    fingerprint = config.effective_config_sha256(config.load_effective(candidate_path).raw)
    results_path = os.path.join(folder, "canary-results", f"guided-{fingerprint}.json")
    # Everything that could refuse at the end is asked now, before the live check is paid for.
    onboard.check_apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home, earlier=earlier)
    live_check(candidate_path, results_path, already_on, ask, run)
    planned = onboard.settings_bytes(setup_cmd.candidate_overlay(config.load_effective(candidate_path)))
    notes = {"answers": answers, "folder": config.REPO_ROOT, "python": onboard._portable_python()}
    if client_file(home) != client_saved:
        raise Stop(CLIENT_DATA_CHANGED)
    if settings_now() != before:
        raise Stop("The bridge's settings changed while setup was running, so nothing was changed now. "
                   "Ask Claude or Codex to check Agent Bridge.")
    # Written first, with both fingerprints, so a window closed halfway can still be continued.
    unfinished = {"earlier_python": earlier.python, "earlier_folder": earlier.folder}
    save_record(home, {**notes, **{key: value for key, value in unfinished.items() if value}, "settings": [
        sha for sha in (before, hashlib.sha256(planned).hexdigest()) if sha]})
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # its report is for the manual route
            onboard.apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home,
                          accept_short=True, earlier=earlier,
                          operator_settings_before=client_saved)
    except Exception:
        if settings_now() == before:  # Else it could not all be undone, and running this again finishes it.
            save_record(home, record)
        raise
    save_record(home, {**notes, "settings": [settings_now()]})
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
