#!/usr/bin/env python3
"""Portable entry point used by generated MCP registrations."""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if sys.version_info < (3, 11):
        print("agent-bridge requires Python 3.11 or newer.", file=sys.stderr)
        return 2
    if not raw or raw[0] in {"-h", "--help"}:
        print("usage: setup_bridge.py {start,connections,setup,onboard,upgrade,windows-setup,serve-peer,serve-local,serve-orchestration,doctor,local-status,local-quality,restart-worker,rulebook} ...")
        return 0
    command, rest = raw[0], raw[1:]
    # These commands are the durable setup and maintenance paths.  Preserve
    # their working interpreter for desktop-launched hooks and MCP servers,
    # whose PATH is often much smaller than an interactive shell's.
    if command in {"onboard", "upgrade"}:
        from agent_bridge import python_runtime
        home = os.path.abspath(os.path.expanduser(os.environ.get("HOME", "~")))
        if python_runtime.record(home=home) is None:
            print("launcher_python_record_failed", file=sys.stderr)
    if command == "rulebook":
        from agent_bridge.rulebook import cli
        return cli.main(rest)
    if command == "start":
        from agent_bridge import easy_setup
        return easy_setup.main(rest)
    if command == "connections":
        sys.dont_write_bytecode = True  # It only looks, so it leaves nothing behind here either.
        from agent_bridge import connections
        return connections.main(rest)
    if command == "setup":
        from agent_bridge import packaged_setup
        return packaged_setup.main(rest)
    if command == "onboard":
        from agent_bridge import onboard
        return onboard.main(rest)
    if command == "upgrade":
        from agent_bridge import upgrade
        return upgrade.main(rest)
    if command == "windows-setup":
        # The stock-Windows provisioning command. Routed through this script
        # rather than "-m" so the resume logon task can name an absolute
        # script path and need no PYTHONPATH at sign-in.
        from agent_bridge import windows_setup
        return windows_setup.main(rest)
    if command == "serve-peer":
        import argparse
        from agent_bridge import broker, mcp_server
        parser = argparse.ArgumentParser(prog="setup_bridge.py serve-peer")
        parser.add_argument("--caller", choices=broker.CALLERS, required=True)
        parser.add_argument("--config")
        args = parser.parse_args(rest)
        forwarded = ["--caller", args.caller]
        if args.config:
            forwarded.extend(("--config", args.config))
        return mcp_server.main(forwarded)
    if command == "serve-local":
        from agent_bridge import local_worker
        return local_worker.main(rest)
    if command == "serve-orchestration":
        # Caller-bound, additive orchestration/execution-queue MCP server. Does
        # not replace or widen serve-peer's consultation-only tool set.
        from agent_bridge.orchestration import server as orchestration_server
        return orchestration_server.main(rest)
    if command == "doctor":
        from agent_bridge import drift
        return drift.main(rest)
    if command == "local-quality":
        from agent_bridge import local_quality
        return local_quality.main(rest)
    if command == "local-status":
        from agent_bridge import local_status
        return local_status.main(rest)
    if command == "restart-worker":
        from agent_bridge import restart_worker
        return restart_worker.main(rest)
    print(f"unknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
