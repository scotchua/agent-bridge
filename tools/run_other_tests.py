#!/usr/bin/env python3
"""Run every test file that tests.yml does not name, so none is ever forgotten.

A new test file is picked up here by itself. Naming it in tests.yml moves it
there. Usage: run_other_tests.py [--part 1/3] [--jobs 4] [--list]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE_SECONDS = 900


def other_files(root: Path = ROOT) -> list[str]:
    """The test files under ``root`` that no command in tests.yml runs."""
    workflow = (root / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    commands = "\n".join(line for line in workflow.splitlines() if not line.lstrip().startswith("#"))
    named = re.findall(r'discover (?:-v )?-s tests -p "([^"]+)"', commands)
    named += re.findall(r"python3? tests/(test_\w+\.py)", commands)
    return [path.name for path in sorted((root / "tests").glob("test_*.py"))
            if not any(fnmatch.fnmatch(path.name, pattern) for pattern in named)]


def part_of(names: list[str], part: str) -> list[str]:
    number, total = (int(value) for value in part.split("/"))
    if not 1 <= number <= total:
        raise ValueError("part must be like 1/3")
    return names[number - 1::total]


def run_file(name: str) -> tuple[str, int, int, str]:
    """(name, exit code, tests run, output) for one file, in a home of its own."""
    with tempfile.TemporaryDirectory(prefix="abt-") as home:
        env = {**os.environ, "HOME": home, "USERPROFILE": home,
               "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])}
        Path(home, ".gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                                            "[init]\n\tdefaultBranch = main\n", encoding="utf-8")
        try:
            done = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", name],
                                  cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=FILE_SECONDS, check=False)
            code, output = done.returncode, done.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired as exc:
            code, output = 1, (exc.stdout or b"").decode("utf-8", "replace") + f"\nstopped after {FILE_SECONDS} seconds"
    counted = re.findall(r"(?m)^Ran (\d+) tests?", output)
    tests = int(counted[-1]) if counted else 0
    # A file whose tests were not found must not look like one that passed.
    return name, code if tests else code or 1, tests, output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the test files tests.yml does not name.")
    parser.add_argument("--part", default="1/1", help="one share of the files, like 1/3")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    parser.add_argument("--list", action="store_true", help="print the files and stop")
    args = parser.parse_args(argv)
    names = part_of(other_files(), args.part)
    if args.list:
        print("\n".join(names))
        return 0
    started, failed, total = time.monotonic(), [], 0
    with concurrent.futures.ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for name, code, tests, output in pool.map(run_file, names):
            total += tests
            print(f"{'FAIL' if code else 'ok  '} {name} ({tests} tests)", flush=True)
            if code:
                failed.append(name)
                print(output, flush=True)
    print(f"{len(names)} files, {total} tests, {len(failed)} failed, {time.monotonic() - started:.0f} seconds")
    if failed:
        print("Failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
