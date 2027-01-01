"""The one made-up question used by setup and the nightly check."""
from __future__ import annotations

import os
import tempfile
import time
from contextlib import contextmanager

from . import broker, preflight
from .backends import answer_only, grok_backend, hermes_backend
from .errors import BrokerError, ErrorCategory

QUESTION = "What color is a ripe banana? Reply with one word."
SETTINGS_SECONDS = 45
# A model on this computer can take minutes to load before its first answer.
ANSWER_SECONDS = 300


@contextmanager
def hermes_settings(cfg, executable):
    """Read or change individual settings without showing the CLI's output."""
    deadline = time.monotonic() + SETTINGS_SECONDS
    with tempfile.TemporaryDirectory(prefix="bridge-hermes-") as workspace:
        def command(*args):
            return answer_only.run(cfg, "hermes", [executable, *args], workspace=workspace,
                                   attempt_dir=workspace, deadline=deadline, probe=True)

        yield command


def hermes_route(cfg, executable):
    with hermes_settings(cfg, executable) as command:
        return hermes_backend._route(command)


def ask(peer, cfg, *, expected_service=None, expected_version=None):
    """Use the same preflight, service check and answer backend as a fresh question."""
    deadline = time.monotonic() + ANSWER_SECONDS
    try:
        broker.require_usage_available(cfg, peer)
        info = preflight.check_peer(cfg, peer, deadline=deadline)
        executable, version = info["executable"], info["observed_version"]
        if expected_version is not None and version != expected_version:
            return ErrorCategory.PREFLIGHT_VERSION_MISMATCH, None
        identity = {"version": version}
        with tempfile.TemporaryDirectory(prefix="bridge-answer-check-") as attempt:
            workspace = os.path.join(attempt, "workspace")
            os.mkdir(workspace)
            preflight.assert_workspace_clean(workspace, peer=peer)
            context = dict(executable=executable, session_id=None, workspace=workspace,
                           attempt_dir=attempt, deadline=deadline, client_content=False)
            if peer == "hermes":
                route = hermes_backend.check_service(cfg, **context, previous_service=None)
                if expected_service is not None and route[0] != expected_service:
                    return ErrorCategory.HERMES_SERVICE_CHANGED, None
                identity["service"] = route[0]
                backend = hermes_backend
            else:
                route, backend = None, grok_backend
            outcome = backend.run_consultation(
                cfg, **context, route=route, prompt=answer_only.NO_TOOLS_NOTE + QUESTION)
        if outcome.category is ErrorCategory.OK and "yellow" not in outcome.payload.lower():
            return ErrorCategory.PEER_OUTPUT_MALFORMED, None
        return outcome.category, identity if outcome.category is ErrorCategory.OK else None
    except BrokerError as exc:
        return exc.category, None
    except (OSError, ValueError):
        return ErrorCategory.PEER_SPAWN_FAILURE, None


def problem(peer, category):
    """A short reason and one step, without copying provider diagnostics."""
    if category is ErrorCategory.HERMES_SERVICE_UNKNOWN:
        return "the bridge could not tell which service Hermes uses, so run hermes model"
    if category is ErrorCategory.HERMES_SERVICE_CHANGED:
        return "Hermes changed services during the check, so run setup again"
    if category is ErrorCategory.PEER_AUTH_FAILURE:
        return ("it needs you to sign in, so run grok login" if peer == "grok"
                else "it needs you to sign in to its service in Hermes")
    if category is ErrorCategory.GROK_API_KEY_CONFIGURED:
        return "its settings may use an API key, so check the sign-in settings in Grok"
    if category is ErrorCategory.PEER_PLAN_USED_UP:
        return "its plan is used up, so check your plan"
    if category is ErrorCategory.PEER_USAGE_HELD:
        return "its use was paused in your bridge settings, so check those settings"
    if category in (ErrorCategory.PEER_TEMPORARILY_LIMITED, ErrorCategory.PEER_TIMEOUT):
        return "it could not answer just now, so try again later"
    if category is ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING:
        return "the bridge could not run its program, so check that it is installed"
    if category is ErrorCategory.PEER_MODEL_UNAVAILABLE:
        return "its model is unavailable, so choose a model in the app"
    if category is ErrorCategory.WORKSPACE_CONTAMINATED:
        return "the test folder is picking up other instructions, so ask Claude or Codex to check Agent Bridge"
    return "its test question failed, so check that the app can answer a question"
