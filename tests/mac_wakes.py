"""Lets tests of a Mac wake, which start nothing, run on Linux as well."""
import sys
from types import SimpleNamespace
from unittest.mock import patch

from agent_bridge.session_messaging import claude_config, runner, session_store, wake_hooks


def as_mac(case, *modules):
    """These modules take this computer for a Mac until the test ends."""
    for module in modules or (claude_config, runner, wake_hooks):
        patcher = patch.object(module, 'sys', SimpleNamespace(
            platform='darwin', executable=sys.executable, base_prefix=sys.base_prefix))
        patcher.start()
        case.addCleanup(patcher.stop)


def as_mac_store(case):
    as_mac(case, session_store)
