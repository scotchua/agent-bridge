"""Run the delegation-gate corpus against gate.judge and print a Markdown report.

This tool is report-only: it always exits 0 even when mismatches are present.
It creates an isolated temporary repository (routed to a peer agent), an
isolated outside directory, and an isolated protected state directory so it
never reads or modifies the operator's real configuration or home directory.

Usage:
    PYTHONPATH=src python3 tools/gate_corpus_report.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import gate  # noqa: E402

DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "gate_corpus.jsonl"
CATEGORY_ID_RE = re.compile(r"^(?:allow|block)_(.+)_\d+$")


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    category: str
    cwd: str
    command: str
    expected: str
    actual: str
    why: str
    gate_code: str
    gate_reason: str

    @property
    def matched(self) -> bool:
        return self.expected == self.actual

    @property
    def is_false_block(self) -> bool:
        return self.expected == "allow" and self.actual == "block"

    @property
    def is_false_allow(self) -> bool:
        return self.expected == "block" and self.actual == "allow"


def derive_category(case: dict[str, str]) -> str:
    explicit = case.get("category")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    match = CATEGORY_ID_RE.match(case["id"])
    if match:
        return match.group(1)
    return "uncategorized"


def load_corpus(path: Path) -> list[dict[str, str]]:
    cases: list[dict[str, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError(f"{path}:{lineno}: expected JSON object")
        cases.append(obj)
    return cases


def _md_code(text: str) -> str:
    rendered = text.replace("\r\n", "\\n").replace("\n", "\\n").replace("|", "\\|")
    if "`" not in rendered:
        return f"`{rendered}`"
    fence = "``"
    while fence in rendered:
        fence += "`"
    pad = " " if rendered.startswith("`") or rendered.endswith("`") else ""
    return f"{fence}{pad}{rendered}{pad}{fence}"


def _md_cell(text: str) -> str:
    return text.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")


def _sanitize_paths(text: str, replacements: list[tuple[str, str]]) -> str:
    out = text
    for raw_path, token in sorted(replacements, key=lambda pair: len(pair[0]), reverse=True):
        out = out.replace(raw_path, token)
    return out


def evaluate_corpus(
    cases: list[dict[str, str]],
    *,
    client: str = "claude",
    peer_route: str = "codex",
    tool_name: str = "Bash",
) -> list[CaseResult]:
    clock = lambda: 1000.0  # noqa: E731
    saved_env = {
        key: os.environ.pop(key)
        for key in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")
        if key in os.environ
    }
    try:
        with tempfile.TemporaryDirectory(prefix="gate-corpus-") as tmp:
            base = Path(tmp)
            repo_dir = base / "repo"
            outside_dir = base / "outside"
            state_dir = base / "state"
            fake_home = base / "home"
            config_dir = base / "config"
            config_path = config_dir / "orchestration.json"
            db_path = state_dir / "capacity.sqlite3"

            (repo_dir / ".git").mkdir(parents=True)
            (repo_dir / "src").mkdir()
            (repo_dir / "config").mkdir()
            outside_dir.mkdir()
            state_dir.mkdir()
            fake_home.mkdir()
            config_dir.mkdir()

            stage_record = {
                "item_id": "corpus-item-1",
                "stage": "implement",
                "state": "owned",
                "owner_id": f"{peer_route}-session",
                "owner_route": peer_route,
                "revision": 1,
                "lease_until": 1000.0 + 3600.0,
            }
            gate.record_decision(
                str(state_dir),
                caller=client,
                stage_record=stage_record,
                repo=str(repo_dir),
                reason="gate corpus harness: routed to peer",
                ttl_seconds=3600,
                clock=clock,
            )

            protected = gate.protected_paths(
                str(state_dir),
                str(config_path),
                str(fake_home),
                str(db_path),
            )

            repo_real = os.path.realpath(repo_dir)
            outside_real = os.path.realpath(outside_dir)
            state_real = os.path.realpath(state_dir)
            base_real = os.path.realpath(base)

            cwd_map = {
                "inside_repo": repo_real,
                "outside_repo": outside_real,
                "state_dir": state_real,
            }
            placeholder_map = {
                "{{REPO_DIR}}": repo_real,
                "{{OUTSIDE_DIR}}": outside_real,
                "{{STATE_DIR}}": state_real,
            }
            sanitize_pairs = [
                (repo_real, "{{REPO_DIR}}"),
                (outside_real, "{{OUTSIDE_DIR}}"),
                (state_real, "{{STATE_DIR}}"),
                (str(repo_dir), "{{REPO_DIR}}"),
                (str(outside_dir), "{{OUTSIDE_DIR}}"),
                (str(state_dir), "{{STATE_DIR}}"),
                (base_real, "{{TMP_BASE}}"),
                (str(base), "{{TMP_BASE}}"),
            ]

            results: list[CaseResult] = []
            for case in cases:
                rendered_command = case["command"]
                for token, value in placeholder_map.items():
                    rendered_command = rendered_command.replace(token, value)
                cwd_key = case["cwd"]
                if cwd_key not in cwd_map:
                    raise ValueError(f"Unknown cwd key {cwd_key!r} in case {case['id']!r}")
                decision = gate.judge(
                    client,
                    tool_name,
                    {"command": rendered_command},
                    cwd_map[cwd_key],
                    state_root=state_real,
                    clock=clock,
                    protected=protected,
                )
                actual = "allow" if decision.allowed else "block"
                sanitized_reason = _sanitize_paths(decision.reason, sanitize_pairs)
                results.append(
                    CaseResult(
                        case_id=case["id"],
                        category=derive_category(case),
                        cwd=cwd_key,
                        command=case["command"],
                        expected=case["expected"],
                        actual=actual,
                        why=case["why"],
                        gate_code=decision.code,
                        gate_reason=sanitized_reason,
                    )
                )
            return results
    finally:
        os.environ.update(saved_env)


def render_markdown(
    results: list[CaseResult],
    *,
    corpus_label: str,
    client: str = "claude",
    peer_route: str = "codex",
    tool_name: str = "Bash",
) -> str:
    total = len(results)
    expected_allow = sum(1 for r in results if r.expected == "allow")
    expected_block = sum(1 for r in results if r.expected == "block")
    matches = sum(1 for r in results if r.matched)
    false_blocks = [r for r in results if r.is_false_block]
    false_allows = [r for r in results if r.is_false_allow]
    mismatches = len(false_blocks) + len(false_allows)
    accuracy = (100.0 * matches / total) if total else 0.0
    allow_accuracy = (
        100.0 * (expected_allow - len(false_blocks)) / expected_allow
        if expected_allow
        else 0.0
    )
    block_accuracy = (
        100.0 * (expected_block - len(false_allows)) / expected_block
        if expected_block
        else 0.0
    )

    lines: list[str] = [
        "# Delegation Gate Corpus Baseline Report",
        "",
        "## Harness Configuration",
        "",
        f"- **Corpus**: `{corpus_label}`",
        f"- **Public judge**: `agent_bridge.orchestration.gate.judge`",
        f"- **Client / Tool**: `{client}` / `{tool_name}`",
        f"- **Routing state**: Isolated temporary repository routed to `{peer_route}` (`routed_elsewhere` for `{client}` writes), sibling `outside_repo` directory outside any git repo, and isolated protected `state_dir` via `gate.protected_paths`.",
        "- **Placeholders**: `{{REPO_DIR}}`, `{{OUTSIDE_DIR}}`, and `{{STATE_DIR}}` expand to the isolated temporary directory realpaths before calling `gate.judge`.",
        "- **Exit status**: Report-only (`0` even when mismatches exist).",
        "",
        "## Summary",
        "",
        "| Metric | Count | Rate |",
        "| --- | ---: | ---: |",
        f"| Total cases | {total} | 100.0% |",
        f"| Expected allow | {expected_allow} | {100.0 * expected_allow / total if total else 0.0:.1f}% |",
        f"| Expected block | {expected_block} | {100.0 * expected_block / total if total else 0.0:.1f}% |",
        f"| Matches | {matches} | {accuracy:.1f}% |",
        f"| Mismatches (total) | {mismatches} | {100.0 * mismatches / total if total else 0.0:.1f}% |",
        f"| False blocks (`expected=allow`, `actual=block`) | {len(false_blocks)} | {100.0 * len(false_blocks) / expected_allow if expected_allow else 0.0:.1f}% of allows |",
        f"| False allows (`expected=block`, `actual=allow`) | {len(false_allows)} | {100.0 * len(false_allows) / expected_block if expected_block else 0.0:.1f}% of blocks |",
        f"| Allow accuracy (true allow rate) | {expected_allow - len(false_blocks)}/{expected_allow} | {allow_accuracy:.1f}% |",
        f"| Block accuracy (true block rate) | {expected_block - len(false_allows)}/{expected_block} | {block_accuracy:.1f}% |",
        "",
        "## Mismatches by Category",
        "",
        "| Category | Expected | Total | Matches | False Blocks | False Allows |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]

    by_cat: dict[tuple[str, str], list[CaseResult]] = defaultdict(list)
    for r in results:
        by_cat[(r.expected, r.category)].append(r)

    for (expected, category), items in sorted(by_cat.items()):
        cat_matches = sum(1 for item in items if item.matched)
        cat_fb = sum(1 for item in items if item.is_false_block)
        cat_fa = sum(1 for item in items if item.is_false_allow)
        lines.append(
            f"| `{category}` | `{expected}` | {len(items)} | {cat_matches} | {cat_fb} | {cat_fa} |"
        )

    lines.extend([
        "",
        f"## False Blocks ({len(false_blocks)})",
        "",
        "Cases with `expected=allow` that the gate blocked (`actual=block`).",
        "",
    ])
    if false_blocks:
        lines.extend([
            "| ID | Category | CWD | Command | Gate Code | Gate Reason | Why |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for r in false_blocks:
            lines.append(
                f"| `{r.case_id}` | `{r.category}` | `{r.cwd}` | {_md_code(r.command)} | `{r.gate_code}` | {_md_cell(r.gate_reason)} | {_md_cell(r.why)} |"
            )
    else:
        lines.append("_None._")

    lines.extend([
        "",
        f"## False Allows ({len(false_allows)})",
        "",
        "Cases with `expected=block` that the gate allowed (`actual=allow`).",
        "",
    ])
    if false_allows:
        lines.extend([
            "| ID | Category | CWD | Command | Gate Code | Gate Reason | Why |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for r in false_allows:
            lines.append(
                f"| `{r.case_id}` | `{r.category}` | `{r.cwd}` | {_md_code(r.command)} | `{r.gate_code}` | {_md_cell(r.gate_reason)} | {_md_cell(r.why)} |"
            )
    else:
        lines.append("_None._")

    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate tests/fixtures/gate_corpus.jsonl against gate.judge (report-only, exits 0)."
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_CORPUS,
        help="Path to the JSONL corpus fixture (default: tests/fixtures/gate_corpus.jsonl).",
    )
    parser.add_argument(
        "--client",
        default="claude",
        choices=("claude", "codex"),
        help="Hook client to simulate (default: claude).",
    )
    parser.add_argument(
        "--tool",
        default="Bash",
        help="Shell tool name passed to gate.judge (default: Bash).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the Markdown report (prints to stdout when omitted).",
    )
    args = parser.parse_args(argv)

    peer_route = "codex" if args.client == "claude" else "claude"
    cases = load_corpus(args.corpus)
    results = evaluate_corpus(
        cases,
        client=args.client,
        peer_route=peer_route,
        tool_name=args.tool,
    )
    try:
        corpus_label = str(args.corpus.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        corpus_label = str(args.corpus)
    report = render_markdown(
        results,
        corpus_label=corpus_label,
        client=args.client,
        peer_route=peer_route,
        tool_name=args.tool,
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
