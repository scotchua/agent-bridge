#!/usr/bin/env python3
"""Offline fixture for the quiet Hermes CLI."""
import json
import os
from pathlib import Path
import sys
import time

home = Path(os.environ.get("HERMES_HOME", "."))
settings = home / "fake-settings.json"
options = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
args = sys.argv[1:]
local = {"provider": "custom:local", "base_url": "http://127.0.0.1:11434/v1"}
saved = {"model": {"default": "fake-model", **local}, "providers": {},
         "auxiliary.title_generation": {"enabled": True, **local},
         "auxiliary.compression": local, **options.get("config", {})}
if args == ["--version"]:
    print(options.get("version", "Hermes Agent v0.21.0"))
elif args[:3] == ["config", "get", "--json"] and len(args) == 4:
    if saved.get(args[3]) is None:
        print("Config key not set:", args[3])
        sys.exit(1)
    print(json.dumps(saved[args[3]]))
elif args[:2] == ["config", "set"] and len(args) == 4:
    task, field = args[2].rsplit(".", 1)
    assert task in ("auxiliary.title_generation", "auxiliary.compression")
    assert field in ("provider", "base_url", "model")
    options.setdefault("config", {})[task] = {**saved[task], field: args[3]}
    settings.write_text(json.dumps(options), encoding="utf-8")
elif args == ["fallback", "list"]:
    print("Fallback chain" if options.get("fallback") else " No fallback providers configured.")
elif args[:12] == ["chat", "--query-file", "-", "-Q", "--source", "tool", "--ignore-rules",
                   "-t", "clarify", "--max-turns", "1", "--run-budget"]:
    assert len(args) >= 13 and args[12].isdigit() and "--format" not in args
    assert os.environ["AGENT_BRIDGE_DEPTH"] == "1"
    assert not list(Path.cwd().iterdir())
    question = sys.stdin.buffer.read().decode("utf-8")
    resumed = "--resume" in args
    if resumed:
        assert args[-3:] == ["--resume", "fake-hermes-session", "--no-restore-cwd"]
    with (home / "calls.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"question": question, "resumed": resumed}) + "\n")
    if options.get("delay"):
        time.sleep(options["delay"])
    if options.get("error"):
        print(options["error"])
        sys.exit(1)
    print(options.get("answer", "Yellow." if "What color is a ripe banana?" in question else "Hermes reply"))
    print("session_id: fake-hermes-session", file=sys.stderr)
else:
    print("unrecognized arguments", file=sys.stderr)
    sys.exit(2)
