"""Where a job's CLI finds its sign-in.

Every job of a provider uses the one sign-in under the account home. Earlier
versions gave each extra Gemini lane a home of its own, and a conversation
started there lives only there. Slots 2 and 3 remain for following up on those.

The worker sends a slot number, never an arbitrary credential path. Only
the child CLI environment changes. The harness still resolves policy and
the Codex promotion lock under the original account home.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

SLOT_ENV = "AGENT_BRIDGE_EXECUTION_SLOT"


def provider_home(provider: str, slot: int) -> Path:
    if (provider not in {"codex", "claude", "gemini"} or type(slot) is not int
            or not 1 <= slot <= (3 if provider == "gemini" else 1)):
        raise ValueError("execution_slot_invalid")
    home = Path.home()
    if slot == 1:
        return home
    return home / ".agent-bridge" / "execution-slots" / provider / str(slot)


def prepare(provider: str, slot: int) -> Path:
    """Check that an earlier Gemini lane's home is still there and private."""
    home = provider_home(provider, slot)
    if slot == 1:
        return home
    current = Path.home()
    for part in home.relative_to(current).parts:
        current /= part
        info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (0o022 if current == Path.home() / ".agent-bridge" else 0o077)):
            raise ValueError("execution_slot_home_unavailable")
    return home


def child_home(provider: str) -> Path:
    return provider_home(provider, int(os.environ.get(SLOT_ENV, "1")))


def child_env(provider: str) -> dict[str, str]:
    """Rebuild only the worker-selected home and temporary directory."""
    if SLOT_ENV not in os.environ:
        return {}
    home = child_home(provider)
    scratch = os.environ["TMPDIR"]
    env = {"HOME": str(home), "TMP": scratch, "TEMP": scratch, "TMPDIR": scratch}
    if provider == "codex":
        env["CODEX_HOME"] = str(home / ".agent-bridge" / "codex-home")
    return env
