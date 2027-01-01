#!/usr/bin/env python3
"""Offline fixture for Grok Build's headless JSON reply."""
import json
import os
from pathlib import Path
import sys
import time

assert not any(key.endswith(("_API_KEY", "_API_TOKEN")) for key in os.environ)
assert os.environ["AGENT_BRIDGE_DEPTH"] == "1"
assert os.environ["GROK_DISABLE_AUTOUPDATER"] == "1"
assert not list(Path.cwd().iterdir())
args = sys.argv[1:]
home = Path(os.environ.get("GROK_HOME", "."))
settings = home / "fake-settings.json"
options = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
if args == ["--version"]:
    print(options.get("version", "grok 1.0.0"))
    sys.exit(0)
assert "-p" not in args
for flag, value in {"--output-format": "json", "--max-turns": "1", "--deny": "MCPTool"}.items():
    assert args[args.index(flag) + 1] == value
allowed = set(args[args.index("--tools") + 1].split(","))
denied = set(args[args.index("--disallowed-tools") + 1].split(","))
assert "search_tool" in denied and "use_tool" in denied and allowed <= denied
assert {"--no-subagents", "--no-plan", "--disable-web-search", "--no-auto-update"} <= set(args)
if os.name != "nt":
    assert args[args.index("--sandbox") + 1] == "read-only"
question = Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
resumed = "--resume" in args
if resumed:
    assert args[args.index("--resume") + 1] == "fake-grok-session"
with (home / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps({"question": question, "resumed": resumed}) + "\n")
if options.get("delay"):
    time.sleep(options["delay"])
if options.get("error"):
    print(json.dumps({"type": "error", "message": options["error"]}))
    sys.exit(1)
if options.get("warning"):
    print(options["warning"], file=sys.stderr)
print(json.dumps(options.get("reply", {"text": "Yellow" if "What color is a ripe banana?" in question else "Grok reply",
                                       "stopReason": "end_turn",
                                       "sessionId": "fake-grok-session"})))
