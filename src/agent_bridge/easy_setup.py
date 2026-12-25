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
from typing import Any, Callable

from . import config, onboard, packaged, packaged_setup, python_runtime, setup_cmd, store
from .backends.gemini_backend import BANNED_GEMINI_ENV_KEYS
from .onboard import together

NAMES = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini"}
#: With one of these set, a sign-in could use a paid key instead of the plan.
PAID_KEYS = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
             "OPENAI_API_KEY", "CODEX_API_KEY", *BANNED_GEMINI_ENV_KEYS}
SETUP_FILE = "Set up Agent Bridge.cmd" if os.name == "nt" else "Set up Agent Bridge.command"
RESTARTED = "AGENT_BRIDGE_SETUP_RESTARTED"


class Stop(Exception):
    """A plain sentence that says what happened and the one next step."""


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
    return os.path.join(home, ".agent-bridge", "onboarding", "guided-setup.json")


def load_record(home: str) -> dict[str, Any]:
    try:
        record = store.read_json(record_path(home))
    except FileNotFoundError:
        return {}
    except ValueError:
        record = None
    if not isinstance(record, dict):
        raise Stop(f"Agent Bridge's notes are damaged, so nothing was changed. Delete this file, "
                   f"then run this again: {record_path(home)}")
    return record


def settings_now() -> str | None:
    """A fingerprint of the bridge's settings, or None when it has none."""
    try:
        with open(config.local_config_path(), "rb") as source:
            return hashlib.sha256(source.read()).hexdigest()
    except FileNotFoundError:
        return None


def refuse_existing_setup(home: str, record: dict[str, Any]) -> None:
    """Stop before any cost when another setup already owns this computer."""
    if record.get("settings"):
        folder = str(record.get("folder"))
        if os.path.realpath(folder) != os.path.realpath(config.REPO_ROOT):
            if os.path.isfile(os.path.join(folder, "setup_bridge.py")):
                raise Stop(f"Agent Bridge is already set up from another folder, so nothing was changed. "
                           f'Open "{SETUP_FILE}" in: {folder}')
            raise Stop("The Agent Bridge folder was moved or deleted, so Claude and Codex can't find it. "
                       f'Nothing was changed. Put it, or a new copy, here, then open "{SETUP_FILE}" in it: {folder}')
        if settings_now() in {None, *record["settings"]}:
            return  # None: a new copy took the folder's place, so its settings must be made again.
        raise Stop("Agent Bridge is already set up, and its settings have changed since. Nothing was "
                   "changed now. If something is wrong, ask Claude or Codex to check Agent Bridge.")
    gemini = {} if sys.platform == "win32" else onboard.gemini_servers(home)
    codex_toml = onboard._read_text(onboard._paths(home)["codex_toml"])
    if (settings_now() or os.path.exists(packaged.config_path(home)) or packaged_setup.find_competing_registration(home)
            or "claude-peer" in tomllib.loads(codex_toml).get("mcp_servers", {})
            or "agent-bridge" in gemini or any(map(onboard._looks_managed_command, gemini.values()))):
        raise Stop("Agent Bridge is already set up another way on this computer, so nothing was changed. "
                   "If something is wrong, ask Claude or Codex to check Agent Bridge.")


def restart_with_its_python(record: dict[str, Any], run: Callable[..., Any]) -> int | None:
    """Keep using the Python that Claude and Codex were told to start."""
    python = record.get("python")
    if not record.get("settings") or python == onboard._portable_python() or RESTARTED in os.environ:
        return None
    if not os.path.isfile(str(python)):
        raise Stop(f"The Python that Agent Bridge uses is gone: {python}\nInstall that version of Python "
                   "again, then run this again. Nothing was changed.")
    done = run([python, "-P", os.path.join(config.REPO_ROOT, "setup_bridge.py"), "start"],
               check=False, env={**os.environ, RESTARTED: "1"})
    return int(done.returncode)


def wants_gemini(record: dict[str, Any], ask: Callable[[str], str]) -> bool | None:
    """The answer about Gemini, or None where it is not offered."""
    if sys.platform == "win32":
        print("Gemini isn't part of the Windows setup yet.")
        return None
    last = (record.get("answers") or {}).get("gemini")
    return yes("Do you also want to use Google's Gemini?", ask,
               last["enabled"] if last else bool(installed("gemini")))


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


def sign_in(peers: tuple[str, ...], codex_home: str, ask: Callable[[str], str],
            run: Callable[..., Any]) -> None:
    store.secure_mkdir(codex_home)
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
            env = {key: value for key, value in os.environ.items() if key not in PAID_KEYS}
            words = ["auth", "login"] if peer == "claude" else ["login"]
            if peer == "codex":
                env["CODEX_HOME"] = codex_home
            run([path or installed(peer)[0], *words], check=False, env=env)
            if not on_a_plan(peer, codex_home)[1]:
                raise Stop(f"{name} is not signed in{plan_words} yet. Run this again to retry.")
        print(f"{name}: signed in.")


def choices(home: str, record: dict[str, Any], gemini: bool | None,
            ask: Callable[[str], str]) -> dict[str, Any]:
    saved = onboard.validate_answers(record["answers"]) if record.get("answers") else None
    third = {} if gemini is None else {"gemini": {"enabled": gemini}}
    names = together([peer.title() for peer in onboard.chosen_peers(third)])
    # Adding Gemini shows work to one more company, so the whole question is asked again.
    if saved and not (gemini and "gemini" not in onboard.chosen_peers(saved)):
        last = (f"{names} may share your own work" if saved["privacy"]["mode"] == "baseline"
                else "the bridge refuses anything marked as your own work")
        if yes(f"\nYour choice last time: {last}. Keep that choice?", ask):
            return {**saved, **third}
    who = ("belong to three companies, Anthropic, OpenAI and Google. They can ask each other, so "
           "count every question as seen by all three" if gemini else
           "belong to two companies, Anthropic and OpenAI. When one asks the other, both see the question")
    share = yes(f"\n{names} {who}, and Codex may be able to read other files on this computer.\n"
                "The bridge can't tell what is private, so never ask about client data or passwords.\n"
                "May they share your own work? If not, the bridge refuses anything marked as your work, "
                "but it goes by that mark, not by what the text says.", ask)
    desktop = (saved["targets"]["claude_desktop"] if saved
               else os.path.isdir(os.path.dirname(onboard._paths(home)["desktop_json"])))
    return onboard.validate_answers({
        "version": onboard.ANSWERS_VERSION, "directions": "both",
        "targets": {"codex": True, "claude_code": True, "claude_desktop": desktop},
        "privacy": {"mode": "baseline" if share else "strict", "peers": {}},
        "local_ollama": {"enabled": False}, "automatic_delegation": {"enabled": False},
        "client_derived_routes": [], **third})


def live_check(candidate_path: str, results_path: str, already_on: bool, peers: tuple[str, ...],
               ask: Callable[[str], str], run: Callable[..., Any]) -> None:
    candidate = config.load_effective(candidate_path)
    state = "Your earlier setup was not changed." if already_on else "Setup is not finished yet."

    def passed() -> bool:
        try:
            setup_cmd.validate_promotion(candidate, store.read_json(results_path), accept_short=True)
        except (OSError, ValueError):
            return False
        return True

    if passed():
        print("The live check already passed.")
        return
    counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, len(peers) * (len(peers) - 1))
    questions = sum(counts[kind] for kind in ("reachability_probes", "one_turn_calls",
                                              "three_turn_calls", "schema_pressure_calls"))
    uses = ("your Claude and Codex plans and your Gemini sign-in, and takes several minutes"
            if "gemini" in peers else "your Claude and Codex plans and takes a few minutes")
    if not yes(f"\nLast step: a live check with {questions} short made-up questions. It uses {uses}.\n"
               "Run it, then turn the bridge on?", ask):
        raise Stop(f"{state} Run this again to finish.")
    run([sys.executable, os.path.join(config.REPO_ROOT, "canaries", "run_canaries.py"),
         "--config", candidate_path, "--direction", "both", "--short", "--out", results_path], check=False)
    if not passed():
        raise Stop(f"The live check did not pass. {state} The lines above say why. Run this again to retry.")


def setup(home: str, ask: Callable[[str], str] = input, run: Callable[..., Any] = subprocess.run) -> int:
    folder = os.path.join(home, ".agent-bridge")
    candidate_path = os.path.join(folder, "candidates", "effective.json")
    results_path = os.path.join(folder, "canary-results", "latest.json")
    if not setup_cmd.is_durable(config.REPO_ROOT):
        raise Stop("This folder is in a temporary place. Move it to your home folder, then run this again.")
    record = load_record(home)
    refuse_existing_setup(home, record)
    restarted = restart_with_its_python(record, run)
    if restarted is not None:
        return restarted
    already_on = bool(record.get("settings")) and settings_now() is not None
    python_runtime.record(home=home)
    gemini = wants_gemini(record, ask)
    peers = onboard.chosen_peers({"gemini": {"enabled": bool(gemini)}})
    install_missing(peers, ask, run)
    codex_home = os.path.expanduser(str(config.load().peer("codex").get("codex_home", "~/.agent-bridge/codex-home")))
    sign_in(peers, codex_home, ask, run)
    answers = choices(home, record, gemini, ask)
    if not already_on:
        record = {**record, "answers": answers}
        store.atomic_write_json(record_path(home), record)
    onboard.stage(answers, candidate_path, home=home)
    # Everything that could refuse at the end is asked now, before the live check is paid for.
    onboard.check_apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home)
    live_check(candidate_path, results_path, already_on, peers, ask, run)
    planned = onboard.settings_bytes(setup_cmd.candidate_overlay(config.load_effective(candidate_path)))
    notes = {"answers": answers, "folder": config.REPO_ROOT, "python": onboard._portable_python()}
    # Written first, with both fingerprints, so a window closed halfway can still be continued.
    store.atomic_write_json(record_path(home), {**notes, "settings": [
        sha for sha in (settings_now(), hashlib.sha256(planned).hexdigest()) if sha]})
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # its report is for the manual route
            onboard.apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home,
                          accept_short=True)
    except Exception:
        store.atomic_write_json(record_path(home), record)
        raise
    store.atomic_write_json(record_path(home), {**notes, "settings": [settings_now()]})
    apps = together([peer.title() for peer in peers])
    also = '  "Ask Gemini what it thinks of this plan."\n' if "gemini" in peers else ""
    print(f"\nDone. Quit and reopen {apps}, then ask Claude:\n"
          f'  "Ask Codex what it thinks of this plan."\n{also}'
          f"Keep this folder where it is: {config.REPO_ROOT}")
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
