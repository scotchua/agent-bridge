"""Windows entry point: what a sign-in task or Claude's hook starts directly,
with no shell and no environment settings of ours."""
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))

from agent_bridge.session_messaging.launcher import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())
