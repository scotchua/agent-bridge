"""For test files about building rules, which refuse outright on Windows.

    setUpModule = building_host.available

The refusal itself is tested in test_windows_building_refusals.py.
"""
import unittest
from unittest import mock

import operator_isolation  # noqa: F401
from agent_bridge.orchestration import delegation


def available():
    patcher = mock.patch.object(delegation, "is_windows", return_value=False)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


#: Starts the hook program in its own process, for the same rules.
GATE = (["-c", "import sys; from agent_bridge.orchestration import delegation, gate; "
               "delegation.is_windows = lambda name=None: False; sys.exit(gate.main())"]
        if delegation.is_windows() else ["-m", "agent_bridge.orchestration.gate"])
