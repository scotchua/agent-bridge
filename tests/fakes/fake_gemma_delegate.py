#!/usr/bin/env python3
"""Offline stand-in for the installed local-delegate CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_MODEL_DIGEST = "ab" * 32


def _read(here: Path, name: str, default: str = "") -> str:
    path = here / name
    return path.read_text(encoding="utf-8").strip() if path.is_file() else default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True)
    parser.add_argument("--invocation-id", required=True)
    parser.add_argument("--parent-task-id", required=True)
    parser.add_argument("--job-timeout", required=True, type=float)
    parser.add_argument("--think-level", choices=("low", "medium", "high"))
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    (here / "observed-argv.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
    mode = _read(here, "mode.txt", "complete")
    calls = here / "calls.txt"
    calls.write_text(str(int(_read(here, "calls.txt", "0")) + 1), encoding="utf-8")
    input_bytes = sys.stdin.buffer.read()
    (here / "observed-stdin.bin").write_bytes(input_bytes)

    if mode == "slow":
        time.sleep(float(_read(here, "sleep_seconds.txt", "5")))
    if mode == "unavailable":
        return 3
    validation_failures = {
        "summary-budget": ("invalid_result", "delegate: no selected summary sentence fits its summary character budget\n"),
        "summary-budget-legacy": ("invalid_result", "delegate: no selected summary sentence fits its ten-percent character budget\n"),
        "summary-budget-wording": ("invalid_result", "delegate: no selected sentence fits the summary character budget\n"),
        "invalid-result": ("invalid_result", "delegate: summary returned an unknown or duplicate sentence ID\n"),
        "internal-error": ("internal_error", "delegate: delegation failed (RuntimeError)\n"),
        "invalid-result-quiet": ("invalid_result", ""),
        "internal-error-quiet": ("internal_error", ""),
        "invalid-result-conflict": ("invalid_result", "delegate: config not found: /synthetic/private/config.json\n"),
        "internal-error-conflict": ("internal_error", "delegate: no selected summary sentence fits its summary character budget\n"),
        "invalid-result-zero": ("invalid_result", ""),
    }
    if mode.startswith("stderr-") and mode[7:] in validation_failures:
        sys.stderr.write(validation_failures[mode[7:]][1])
        return 1
    failures = {
        "config-missing": "delegate: config not found: /synthetic/private/config.json\n",
        "config-json": "delegate: config is not valid JSON (/synthetic/config.json): bad data\n",
        "prompt-missing": "delegate: no prompt for task 'summarize': expected /synthetic/prompt.md\n",
        "usage-error": "usage: /synthetic/delegate.py [-h]\n/synthetic/delegate.py: error: unrecognized arguments: --old-version\n",
        "usage-die": "delegate: --task is required (or pass --show-routing)\n",
        "import-error": "ModuleNotFoundError: No module named 'synthetic_private_module'\n",
        "import-error-plain": "ImportError: cannot import name 'synthetic_private_name'\n",
        "traceback": "Traceback (most recent call last):\n  File \"/synthetic/private/delegate.py\", line 1\nRuntimeError: synthetic setup failure\n",
        "model-mismatch": "delegate: model digest does not match config.json\n",
        "model-missing": "delegate: model is missing or has no unique digest\n",
        "endpoint-unreachable": "delegate: could not reach the configured Ollama endpoint\n",
        "input-invalid": "delegate: input must be valid UTF-8\n",
        "level-missing": "delegate: this model has no thinking level 'low'\n",
        "level-ignored": "delegate: the model answered without thinking\n",
    }
    if mode in failures:
        sys.stderr.write(failures[mode])
        return 1
    if mode in {"failure-unmatched", "failure-config-with-input"}:
        prefix = (b"delegate: config not found: " if mode == "failure-config-with-input"
                  else b"unrecognized failure: ")
        sys.stderr.buffer.write(prefix + input_bytes + b"\n")
        return 1
    if mode == "cert-refused":
        sys.stderr.write("delegate: task=extract source line Alpha invoice\n"
                         "delegate: route certification refused: matching_certificate_missing\n")
        return 1
    if mode == "cert-refused-noisy":
        sys.stderr.buffer.write(b"source noise Alpha\n" * 300_000)
        sys.stderr.write("delegate: route certification refused: matching_certificate_missing\n")
        return 1
    if mode == "cert-refused-early":
        sys.stderr.write("delegate: route certification refused: matching_certificate_missing\n")
        sys.stderr.buffer.write(b"x" * 8192 + b"\n")
        return 1
    if mode == "cert-refused-trailing-prose":
        sys.stderr.write("delegate: route certification refused: matching_certificate_missing extra words\n")
        return 1
    if mode == "cert-refused-twice":
        sys.stderr.write("delegate: route certification refused: first_code\n"
                         "delegate: route certification refused: second_code\n")
        return 1
    if mode == "cert-refused-prose":
        sys.stderr.write("delegate: route certification refused: invalid certification configuration\n")
        return 1

    if mode == "chatty":
        sys.stdout.buffer.write(b"x" * 8192)
        sys.stdout.buffer.flush()
        return 0
    if mode == "stderr-chatty":
        sys.stderr.buffer.write(b"x" * (5 * 1024 * 1024))
        sys.stderr.buffer.flush()

    if args.task == "extract":
        fields = {name: None for name in ("party", "date", "doc_type", "reference",
                                          "description", "amount", "terms", "due_date", "account")}
        # Synthetic test convention: a JSON fixture next to the delegate can
        # provide exactly the candidate records this call returns.
        records = _read(here, "extract_records.json", "")
        output = records.encode("utf-8") if records else json.dumps([fields]).encode("utf-8")
    elif args.task == "classify":
        output = b"\n".join(b"UNSURE | " + line[:60] for line in input_bytes.splitlines())
    elif args.task == "triage":
        candidate = here / "triage_output.txt"
        if candidate.is_file():
            output = candidate.read_bytes()
        else:
            # Mirror _format_triage, assigning every synthetic record to NOISE.
            rows = [f"- [{match[1]}] {match[2]}"
                    for line in input_bytes.decode("utf-8").splitlines()
                    if (match := re.fullmatch(r"\s*\[([A-Za-z]{1,6}\d{1,4})\] ?(.*)", line))]
            output = ("ACT\n- none\n\nWATCH\n- none\n\nNOISE\n"
                      + "\n".join(rows or ["- none"]) + "\n").encode("utf-8")
    else:
        output = b"SUMMARY: " + input_bytes[:80]
    sequence = here / "output_sequence.json"
    if sequence.is_file():
        outputs = json.loads(sequence.read_text(encoding="utf-8"))
        output = outputs[min(int(calls.read_text()) - 1, len(outputs) - 1)].encode("utf-8")
    if mode in validation_failures:
        output = b""
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    if mode == "missing-receipt":
        return 0

    receipt_root = Path(os.environ["CODEX_BRIDGE_RECEIPTS_DIR"])
    receipt = {
        "contract": "local-delegate/v2",
        "invocation_id": args.invocation_id,
        "task": args.task,
        "result_status": "success",
        "model_digest": _read(here, "model_digest.txt", DEFAULT_MODEL_DIGEST),
        "input_sha256": hashlib.sha256(input_bytes).hexdigest(),
        "canonical_input_sha256": hashlib.sha256(input_bytes).hexdigest(),
        "effective_options": {
            "chunk_chars": 24000, "job_timeout": float(args.job_timeout),
            # Mirror the installed delegate's derivation (delegate.py).
            "think": args.think_level or False, "schema": args.task == "extract", "second_pass": False,
            "repair_retries": 2 if args.task == "triage" else 0, "map_scope": "run", "roster_sha256": None,
        },
        # Mirror the installed delegate's documented CLI contract: callers
        # pass a raw identity and the delegate stores only its SHA-256 binding.
        "request_options": [{"num_ctx": 32768, "think": args.think_level or False,
                             "schema": args.task == "extract", "prompt_version": "0" * 64}],
        "parent_task_id": hashlib.sha256(args.parent_task_id.encode("utf-8")).hexdigest(),
        "attempt_id": None,
        "output_sha256": hashlib.sha256(output).hexdigest(),
        "output_hash_kind": "stdout",
    }
    if mode in validation_failures:
        receipt["result_status"] = validation_failures[mode][0]
    override_path = here / "receipt_override.json"
    if override_path.is_file():
        receipt.update(json.loads(override_path.read_text(encoding="utf-8")))
    text = json.dumps(receipt)
    if mode == "duplicate-key":
        text = '{"contract":"local-delegate/v2","contract":"bad"}'
    elif mode == "malformed":
        text = "{not-json"
    target = receipt_root / f"local-delegate-{args.invocation_id}.json"
    target.write_text(text, encoding="utf-8")
    if mode in validation_failures:
        sys.stderr.write(validation_failures[mode][1])
        return 0 if mode == "invalid-result-zero" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
