"""Guided setup for someone who has never used a terminal.

It adds no rule of its own. It installs what is missing, opens the sign-ins,
then runs the same stage, live check and apply steps as the manual route, and
every refusal in those steps still stops it. Running it again continues where
it stopped.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from typing import Any, Callable

from . import config, onboard, packaged_setup, setup_cmd, store

NAMES = {"claude": "Claude Code", "codex": "Codex"}
#: With one of these set, a sign-in could use a paid key instead of the plan.
PAID_KEYS = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
             "OPENAI_API_KEY", "CODEX_API_KEY"}


class Stop(Exception):
    """A plain sentence that says what happened and the one next step."""


def yes(question: str, ask: Callable[[str], str]) -> bool:
    for _ in range(3):
        answer = ask(f"{question} [Y/n] ").strip().lower()
        if answer in {"", "y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please type y or n.")
    raise Stop("No answer was given, so nothing more was changed. Run this again when you are ready.")


def installed(peer: str) -> list[str]:
    return [path for path in setup_cmd.find_all(peer) if setup_cmd.is_durable(path)]


def signed_in(peer: str, path: str, codex_home: str) -> bool:
    state = (setup_cmd.claude_signed_in(path) if peer == "claude"
             else setup_cmd.codex_signed_in(path, codex_home))
    return state is True


def refuse_existing_setup(home: str, answers_path: str) -> None:
    """Stop before any cost when another setup already owns this computer."""
    if os.path.isfile(answers_path):
        return
    codex_toml = onboard._paths(home)["codex_toml"]
    by_hand = os.path.isfile(config.local_config_path()) or packaged_setup.find_competing_registration(home)
    if not by_hand and os.path.isfile(codex_toml):
        with open(codex_toml, "rb") as source:
            by_hand = "claude-peer" in tomllib.load(source).get("mcp_servers", {})
    if by_hand:
        raise Stop("The bridge is already set up on this computer, so nothing was changed. "
                   "To check it, run: setup_bridge.py doctor")


def install_missing(ask: Callable[[str], str], run: Callable[..., Any]) -> None:
    missing = [peer for peer in NAMES if not installed(peer)]
    if not missing:
        return
    names = " and ".join(NAMES[peer] for peer in missing)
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


def sign_in(codex_home: str, ask: Callable[[str], str], run: Callable[..., Any]) -> None:
    store.secure_mkdir(codex_home)
    for peer, name in NAMES.items():
        paths = installed(peer)
        if any(signed_in(peer, path, codex_home) for path in paths):
            print(f"{name}: signed in.")
            continue
        extra = (" The bridge keeps its own Codex sign-in, so this is needed even if you already use Codex."
                 if peer == "codex" else "")
        ask(f"\nNext, sign in to {name}. A web page will open.{extra} Press Enter to open it. ")
        env = {key: value for key, value in os.environ.items() if key not in PAID_KEYS}
        words = ["auth", "login"]
        if peer == "codex":
            env["CODEX_HOME"] = codex_home
            words = ["login"]
        run([paths[0], *words], check=False, env=env)
        if not signed_in(peer, paths[0], codex_home):
            raise Stop(f"{name} is not signed in yet. Run this again to retry.")


def choices(home: str, answers_path: str, ask: Callable[[str], str]) -> dict[str, Any]:
    if os.path.isfile(answers_path):
        print("Using the choices you made last time.")
        return onboard.load_answers(answers_path)
    share = yes("\nClaude and Codex belong to two companies, Anthropic and OpenAI. When one asks the other, "
                "both see the question.\nThe bridge can't tell what is private, so never ask about client data or "
                "passwords.\nMay they share your own work this way? If not, only public and made-up "
                "material is allowed.", ask)
    desktop = os.path.isdir(os.path.dirname(onboard._paths(home)["desktop_json"]))
    answers = onboard.validate_answers({
        "version": onboard.ANSWERS_VERSION, "directions": "both",
        "targets": {"codex": True, "claude_code": True, "claude_desktop": desktop},
        "privacy": {"mode": "baseline" if share else "strict", "peers": {}},
        "local_ollama": {"enabled": False}, "automatic_delegation": {"enabled": False},
        "client_derived_routes": []})
    store.atomic_write_json(answers_path, answers)
    return answers


def live_check(candidate_path: str, results_path: str, ask: Callable[[str], str],
               run: Callable[..., Any]) -> None:
    candidate = config.load_effective(candidate_path)

    def passed() -> bool:
        try:
            setup_cmd.validate_promotion(candidate, store.read_json(results_path))
        except (OSError, ValueError):
            return False
        return True

    if passed():
        print("The live check already passed.")
        return
    if not yes("\nLast step: a live check with about 40 short made-up questions. It uses your Claude and "
               "Codex plans and can take a while.\nRun it, then turn the bridge on?", ask):
        raise Stop("The bridge is not on yet. Run this again to finish.")
    run([sys.executable, os.path.join(config.REPO_ROOT, "canaries", "run_canaries.py"),
         "--config", candidate_path, "--direction", "both", "--out", results_path], check=False)
    if not passed():
        raise Stop("The live check did not pass, so the bridge is not on. The lines above say why. "
                   "Run this again to retry.")


def setup(home: str, ask: Callable[[str], str] = input, run: Callable[..., Any] = subprocess.run) -> None:
    folder = os.path.join(home, ".agent-bridge")
    answers_path = onboard.default_answers_path(home)
    candidate_path = os.path.join(folder, "candidates", "effective.json")
    results_path = os.path.join(folder, "canary-results", "latest.json")
    if not setup_cmd.is_durable(config.REPO_ROOT):
        raise Stop("This folder is in a temporary place. Move it to your home folder, then run this again.")
    refuse_existing_setup(home, answers_path)
    install_missing(ask, run)
    codex_home = os.path.expanduser(str(config.load().peer("codex").get("codex_home", "~/.agent-bridge/codex-home")))
    sign_in(codex_home, ask, run)
    answers = choices(home, answers_path, ask)
    onboard.stage(answers, candidate_path, home=home)
    live_check(candidate_path, results_path, ask, run)
    onboard.apply(answers, candidate_path, results_path, config.REPO_ROOT, home=home)
    print("\nDone. Quit and reopen Claude and Codex, then ask one of them:\n"
          '  "Ask Codex what it thinks of this plan."\n'
          f"Keep this folder where it is: {config.REPO_ROOT}")


def main(argv: list[str] | None = None) -> int:
    if argv:
        print("usage: setup_bridge.py start")
        return 0 if argv[0] in {"-h", "--help"} else 2
    print("Agent Bridge setup\n")
    try:
        setup(os.path.expanduser("~"))
    except Stop as stop:
        print(f"\n{stop}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nStopped. Run this again to continue.")
        return 1
    except (OSError, ValueError) as exc:
        print(f"\nSetup stopped: {exc}\nRun this again after fixing that.")
        return 1
    return 0
