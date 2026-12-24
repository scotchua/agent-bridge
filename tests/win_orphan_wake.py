"""Starts a sandboxed program, prints its pid and dies without cleaning up."""
import os
from pathlib import Path
import sys

from agent_bridge.session_messaging import win_sandbox

base = Path(sys.argv[1])
context = win_sandbox.create(base / 'grants')
sandbox = context.__enter__()
sandbox.own(base / 'branch', win_sandbox.READ_TREE)
python = sandbox.allow_python()
nothing = os.open(os.devnull, os.O_RDWR)
pid = win_sandbox.spawn((python, '-I', '-S', '-c', 'import time; time.sleep(60)'),
                        win_sandbox.environment(base, base / 'tmp'), base / 'branch', sandbox=sandbox,
                        stdin=nothing, stdout=nothing, stderr=nothing)
if win_sandbox.reap(pid, block=False) != (0, 0):
    raise SystemExit('the program did not stay running')
print(pid, flush=True)
os._exit(0)
