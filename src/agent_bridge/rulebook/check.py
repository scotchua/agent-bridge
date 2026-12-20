#!/usr/bin/env python3
"""Read-only rulebook consistency and optional startup evidence checks.

Evidence files are JSON Lines. A session row names provider, runtime,
session_id and started_at. A receipt repeats those fields and includes
recorded_at, source ("script" or "hook"), and an ordered loaded list of
records with path, version and sha256. Timestamps require a timezone.
Supply receipt logs from the approved host or wrapper.
"""

import argparse
from collections import defaultdict
import csv
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata


VERSION = re.compile(r"^Version:[ \t]+(\S+)[ \t]*$")
SHA256 = re.compile(r"[0-9a-f]{64}")
RULE = re.compile(r"<!--\s*Rule ID:\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*-->")
MARKER = re.compile(r"<!--\s*Rule ID:", re.IGNORECASE)
POINTER = re.compile(r"^@?(?:/|~/|\.\.?/)[^\s`<>]+$")
IMPORT = re.compile(r"(?<![\w@])@((?:/|~/|\.\.?/)[^\s`<>()]+)")
LINK = re.compile(r"\]\(((?:/|~/|\.\.?/)[^\s<>()]+)\)")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
LIST_ITEM = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")
FEEDBACK = re.compile(r"""^\s*type:\s*(?:feedback|"feedback"|'feedback')\s*(?:#.*)?$""")
CSV_FIELDS = ["memory", "class", "destination", "rule_id", "note"]
CLASSES = {"SHARED-RULE", "SCOPED-FACT", "CLAUDE-TOOL-FACT", "SUPERSEDED/DUPLICATE"}


class Report:
    def __init__(self):
        self.failed = False

    def add(self, status, check, location, expected, observed):
        self.failed |= status == "FAIL"
        print(f"{status} {check} [{location}] expected {expected}, observed {observed}")


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_json(raw):
    value = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def parse_time(raw):
    if not isinstance(raw, str):
        raise ValueError("invalid time")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.utcoffset() is None:
        raise ValueError("missing timezone")
    return parsed


def relative(raw):
    if not isinstance(raw, str) or not raw or not raw.isprintable() or "\\" in raw:
        return False
    path = PurePosixPath(raw)
    return not path.is_absolute() and ".." not in path.parts and str(path) == raw and raw != "."


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def file_record(record):
    return (
        isinstance(record, dict)
        and VERSION.fullmatch(f"Version: {record.get('version', '')}") is not None
        and isinstance(record.get("version"), str)
        and matches(SHA256, record.get("sha256"))
    )


def read_bytes(path):
    if not path.is_file():
        raise OSError("not a readable regular file")
    return path.read_bytes()


def read_manifest(path, label, report):
    try:
        data = parse_json(read_bytes(path))
        files = data["files"]
        if not (isinstance(data["Version"], str) and data["Version"]
                and data["policy_root"] == ".." and isinstance(files, dict)
                and all(relative(n) and file_record(r) for n, r in files.items())
                and isinstance(data["always_load"], list)
                and len(data["always_load"]) == 3
                and len(set(data["always_load"])) == 3
                and all(n in files for n in data["always_load"])):
            raise ValueError("invalid schema")
        data.setdefault("providers", ["CLAUDE", "CODEX", "GEMINI"])
        if not (isinstance(data["providers"], list) and data["providers"]
                and all(matches(NAME, name) for name in data["providers"])
                and len(set(data["providers"])) == len(data["providers"])):
            raise ValueError("invalid providers")
        data.setdefault("memory_migration", "reference/memory-migration.csv")
        data.setdefault("memory_status", {})
        if not (relative(data["memory_migration"]) and isinstance(data["memory_status"], dict)
                and all(value in ("verified", "proposed") for value in data["memory_status"].values())):
            raise ValueError("invalid migration configuration")
        effective = data.get("effective_at")
        if effective is not None:
            parse_time(effective)
        runtimes = data.get("runtimes", {})
        if not isinstance(runtimes, dict) or any(
            provider not in data["providers"] or not isinstance(names, list)
            or not all(matches(NAME, name) for name in names)
            for provider, names in runtimes.items()
        ):
            raise ValueError("invalid runtimes")
    except (OSError, UnicodeError, KeyError, TypeError, ValueError):
        report.add("FAIL", "manifest", label, "valid manifest", "missing or invalid data")
        return None
    report.add("PASS", "manifest", label, "valid fields", "valid fields")
    return data


def inside_policy(root, name):
    path = root / name
    try:
        path.resolve().relative_to(root)
    except (ValueError, RuntimeError) as error:
        raise OSError("file escapes policy directory") from error
    return path


def check_pointers(pointers, manifest, report):
    names = manifest["always_load"]
    expected = [f"{manifest['policy_root']}/{name}" for name in names]
    if set(pointers) - set(manifest["providers"]):
        report.add("FAIL", "pointer", "pointer arguments", "registered providers", "an extra provider argument")
    for provider in manifest["providers"]:
        try:
            document = read_bytes(pointers[provider]).decode("utf-8-sig")
        except (OSError, UnicodeError, KeyError):
            report.add("FAIL", "pointer", provider, "one readable startup pointer", "missing or unreadable pointer")
            continue
        actual = []
        for number, line, _ in markdown_lines(document):
            candidate = LIST_ITEM.sub("", line).strip().strip("`").strip()
            if POINTER.fullmatch(candidate):
                actual.append((number, candidate.removeprefix("@")))
            else:
                actual.extend((number, path) for path in IMPORT.findall(line))
                actual.extend((number, path) for path in LINK.findall(line))
        if [path for _, path in actual] == expected:
            report.add("PASS", "pointer", provider, "the ordered startup file list", f"{len(actual)} matching paths")
            continue
        for index, (line, path) in enumerate(actual):
            if index < len(expected) and path == expected[index]:
                continue
            wanted = names[index] if index < len(expected) else "no extra path"
            seen = names[expected.index(path)] if path in expected else "an unregistered path"
            report.add("FAIL", "pointer", f"{provider}:{line}", wanted, seen)
        if len(actual) < len(expected):
            report.add("FAIL", "pointer", provider, f"{len(expected)} ordered paths", f"{len(actual)} paths")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def check_files(root, manifest, report):
    files, contents = manifest["files"], {}
    binding_path = None
    try:
        unknown = sum(
            path.relative_to(root).as_posix() not in files and path.resolve() != binding_path
            for path in root.rglob("*.md")
        )
        if unknown:
            report.add("FAIL", "file inventory", "policy directory", "all Markdown files registered", f"{unknown} unregistered files")
    except (OSError, RuntimeError):
        report.add("FAIL", "file inventory", "policy directory", "a readable Markdown inventory", "unreadable inventory")

    for name, record in sorted(files.items()):
        try:
            raw = read_bytes(inside_policy(root, name))
            document = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            report.add("FAIL", "file integrity", name, "readable UTF-8 content", "missing or unreadable file")
            continue
        contents[name] = document
        versions = [
            (number, VERSION.fullmatch(line))
            for number, line in enumerate(document.splitlines(), 1)
            if line.startswith("Version:")
        ]
        same_version = len(versions) == 1 and versions[0][1] and versions[0][1][1] == record["version"]
        if not same_version:
            location = f"{name}:{versions[0][0]}" if versions else name
            report.add("FAIL", "file version", location, record["version"], versions[0][1][1] if len(versions) == 1 and versions[0][1] else "missing or invalid Version line")
        if digest(raw) != record["sha256"]:
            seen = "different content with the same version" if same_version else "different content"
            report.add("FAIL", "file hash", name, record["sha256"], f"{digest(raw)} ({seen})")
        elif same_version:
            report.add("PASS", "file integrity", name, "registered version and SHA-256", "both match")
    return contents


def markdown_lines(document):
    """Ignore code fences and comments when measuring prose and assigning IDs."""
    fence = ""
    in_comment = False
    for number, line in enumerate(document.splitlines(), 1):
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = ""
            yield number, "", ()
            continue
        if marker and not in_comment:
            fence = marker[1]
            yield number, "", ()
            continue
        if in_comment:
            _, closed, line = line.partition("-->")
            if not closed:
                yield number, "", ()
                continue
        source = re.sub(r"(`+).*?\1", "", line)
        ids = RULE.findall(source)
        ids.extend([None] * (len(MARKER.findall(source)) - len(ids)))
        plain = re.sub(r"<!--.*?-->", "", line)
        plain, opened, _ = plain.partition("<!--")
        in_comment = bool(opened)
        yield number, plain.strip(), ids


def normalize(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def paragraphs(lines):
    block = []
    for number, line, _ in lines:
        prose = line and not line.startswith(("#", "|", "Version:", "---", "***", "___"))
        if block and (not prose or LIST_ITEM.match(line)):
            yield block[0][0], " ".join(piece for _, piece in block)
            block = []
        if prose:
            block.append((number, LIST_ITEM.sub("", line)))
    if block:
        yield block[0][0], " ".join(piece for _, piece in block)


def check_rules(contents, report):
    owners = defaultdict(list)
    paragraphs_seen = {}
    pairs_seen = {}
    defects = False
    for name, document in sorted(contents.items()):
        if not name.endswith(".md"):
            continue
        lines = list(markdown_lines(document))
        for number, _, ids in lines:
            for rule_id in ids:
                location = f"{name}:{number}"
                if rule_id is None:
                    report.add("FAIL", "rule ID", location, "a valid Rule ID marker", "a malformed marker")
                    defects = True
                    continue
                if owners[rule_id]:
                    report.add("FAIL", "rule ID", location, "one owner", f"another marker at {owners[rule_id][0][1]}")
                    defects = True
                owners[rule_id].append((name, location))
        if name.startswith("reference/"):
            continue
        for line, paragraph in paragraphs(lines):
            if POINTER.fullmatch(paragraph.strip()):
                continue
            wording = normalize(paragraph)
            if not wording:
                continue
            location = f"{name}:{line}"
            if wording in paragraphs_seen:
                report.add("FAIL", "duplicate paragraph", location, "one copy of the paragraph", f"a match at {paragraphs_seen[wording]}")
                defects = True
                continue
            paragraphs_seen[wording] = location
            sentences = [normalize(part) for part in re.split(r"(?<=[.!?])\s+", paragraph)]
            for pair in zip(sentences, sentences[1:]):
                if any(len(sentence.split()) < 3 for sentence in pair):
                    continue
                first = pairs_seen.setdefault(pair, location)
                if first != location:
                    report.add("FAIL", "duplicate sentence sequence", location, "one copy of adjacent sentences", f"a match at {first}")
                    defects = True
                    break
    if not defects:
        report.add("PASS", "shared rules", "governed Markdown", "unique IDs and wording", f"{len(owners)} unique IDs and no repeated wording detected")
    return owners


def is_feedback(path):
    if path.is_symlink() or not path.is_file():
        raise OSError("not a regular memory file")
    with path.open("rb") as handle:
        if handle.readline().strip() != b"---":
            return False
        feedback = False
        for raw in handle:
            if raw.strip() == b"---":
                return feedback
            feedback |= bool(FEEDBACK.fullmatch(raw.decode("utf-8").rstrip()))
    raise ValueError("unclosed frontmatter")


def migration_rows(document):
    stream = io.StringIO(document, newline="")
    preamble = stream.readline().startswith("Version:")
    if not preamble:
        stream.seek(0)
    reader = csv.DictReader(stream, strict=True)
    if reader.fieldnames != CSV_FIELDS:
        raise ValueError("invalid CSV columns")
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("invalid CSV fields")
        yield reader.line_num + preamble, row


def check_memory(memory_dir, manifest, contents, owners, proposed, report):
    try:
        if not memory_dir.is_dir():
            raise OSError("missing memory directory")
        memory_paths = sorted(memory_dir.glob("*.md"))
    except OSError:
        report.add("FAIL", "memory inventory", "memory directory", "readable feedback frontmatter", "missing or unreadable directory")
        return
    feedback = set()
    for ordinal, path in enumerate(memory_paths, 1):
        try:
            if is_feedback(path):
                feedback.add(path.stem)
        except (OSError, UnicodeError, ValueError):
            report.add("FAIL", "memory frontmatter", f"memory inventory item {ordinal}", "readable frontmatter", "unreadable or incomplete frontmatter")

    migration = manifest["memory_migration"]
    rows = {}
    try:
        for number, row in migration_rows(contents[migration]):
            location = f"{migration}:{number}"
            if not row["memory"] or row["memory"] in rows or row["class"] not in CLASSES:
                report.add("FAIL", "memory classification", location, "one supported class per memory", "invalid or duplicate row")
                continue
            rows[row["memory"]] = row
            destination, rule_id = row["destination"], row["rule_id"]
            markers = owners.get(rule_id, [])
            if rule_id and (len(markers) != 1 or markers[0][0] != destination):
                report.add("FAIL", "memory destination", location, "a unique Rule ID in the destination", "missing or different destination owner")
                continue
            if row["class"] == "SCOPED-FACT" and not (
                relative(destination)
                and destination.startswith("reference/")
                and destination.endswith(".md")
                and destination in contents
            ):
                report.add("FAIL", "memory destination", location, "a registered reference outside startup loads", "missing or ineligible destination")
            if row["class"] != "SHARED-RULE":
                continue
            if not rule_id or not destination or destination.startswith("reference/"):
                report.add("FAIL", "memory destination", location, "an owned shared rule outside references", "missing Rule ID or ineligible destination")
                continue
            state = manifest["memory_status"].get(row["memory"], "missing")
            if state == "verified":
                report.add("PASS", "shared rule migration", location, "verified migration", "verified destination")
            else:
                status = "WARN" if proposed and state == "proposed" else "FAIL"
                report.add(status, "shared rule migration", location, "verified migration", state)
    except (KeyError, ValueError, csv.Error):
        report.add("FAIL", "memory map", migration, "a readable CSV with the required columns", "missing or invalid map")
        return

    unmapped = feedback - rows.keys()
    absent = rows.keys() - feedback
    if unmapped:
        report.add("FAIL", "memory inventory", migration, "every feedback memory mapped", f"{len(unmapped)} unclassified feedback files")
    if absent:
        report.add("FAIL", "memory inventory", migration, "each map row to match a feedback memory", f"{len(absent)} unmatched rows")
    status_without_rule = manifest["memory_status"].keys() - {name for name, row in rows.items() if row["class"] == "SHARED-RULE"}
    if status_without_rule:
        report.add("FAIL", "memory status", "manifest", "statuses for shared rules only", f"{len(status_without_rule)} unmatched statuses")
    if not (unmapped or absent or status_without_rule):
        report.add("PASS", "memory inventory", migration, "one mapping per feedback memory", f"{len(feedback)} matched names")


def check_timeline(manifests, report):
    timeline = sorted(
        ({**item, "effective_at": parse_time(item["effective_at"])}
         for item in manifests if item.get("effective_at") is not None),
        key=lambda item: item["effective_at"],
    )
    dates = [item["effective_at"] for item in timeline]
    if len(set(dates)) != len(dates):
        report.add("FAIL", "manifest history", "manifest snapshots", "one manifest per effective time", "overlapping effective times")
        return []
    by_version = {}
    for manifest in manifests:
        for name, record in sorted(manifest["files"].items()):
            key = (name, record["version"])
            if by_version.setdefault(key, record["sha256"]) != record["sha256"]:
                report.add("FAIL", "manifest history", name, "one SHA-256 per file version", "different content with the same version")
    return timeline


def evidence_rows(paths, label, providers, report):
    for ordinal, argument in enumerate(paths, 1):
        # Optional caller labels help invocation readability. They can contain
        # local context, so never echo them or actual filesystem paths.
        _, separator, named = argument.partition("=")
        path = Path(named if separator else argument)
        file_label = f"{label} {ordinal}"
        try:
            if not path.is_file():
                raise OSError("not a regular file")
            with path.open("rb") as handle:
                for number, raw in enumerate(handle, 1):
                    if not raw.strip():
                        continue
                    location = f"{file_label}:{number}"
                    try:
                        row = parse_json(raw)
                        provider = row["provider"]
                        runtime = row["runtime"]
                        session = row["session_id"]
                        if provider not in providers or not matches(NAME, runtime) or not isinstance(session, str) or not session:
                            raise ValueError("invalid session identity")
                        started = parse_time(row["started_at"])
                        yield (provider, runtime, session), started, location, row
                    except (UnicodeError, KeyError, TypeError, ValueError):
                        report.add("FAIL", "startup evidence", location, "a valid JSONL session identity and start time", "invalid record")
        except OSError:
            report.add("NO EVIDENCE", "startup evidence", file_label, "a readable JSONL file", "missing or unreadable file")


def check_startup(log_paths, receipt_paths, manifest, timeline, report):
    providers = manifest["providers"]
    sessions = defaultdict(dict)
    receipts = defaultdict(list)
    for (provider, runtime, session), started, location, _ in evidence_rows(log_paths, "session log", providers, report):
        known = sessions[(provider, runtime)].setdefault(session, (started, location))
        if known[0] != started:
            report.add("FAIL", "startup evidence", location, "one start time per session", "conflicting start times")
    for key, started, location, row in evidence_rows(receipt_paths, "receipt file", providers, report):
        try:
            recorded_at = parse_time(row["recorded_at"])
            if recorded_at < started:
                raise ValueError("recorded before start")
        except (KeyError, ValueError):
            report.add("FAIL", "startup receipt", location, "a recording time at or after session start", "missing or invalid time")
            continue
        receipts[key].append((recorded_at, started, location, row))

    configured = manifest.get("runtimes", {})
    for provider in providers:
        runtimes = set(configured.get(provider, []))
        runtimes.update(runtime for owner, runtime in sessions if owner == provider)
        runtimes.update(runtime for owner, runtime, _ in receipts if owner == provider)
        if not runtimes:
            report.add("NO EVIDENCE", "startup evidence", provider, "a session log and startup receipt", "no runtime evidence")
        for runtime in sorted(runtimes):
            label = f"{provider}/{runtime}"
            runtime_sessions = sessions.get((provider, runtime), {})
            if not runtime_sessions:
                report.add("NO EVIDENCE", "startup evidence", label, "a logged session start", "no session log record")
                continue
            started = max(item[0] for item in runtime_sessions.values())
            latest = [(session, item[1]) for session, item in runtime_sessions.items() if item[0] == started]
            if len(latest) != 1:
                report.add("NO EVIDENCE", "startup evidence", label, "one identifiable latest session", "multiple sessions with the same latest start time")
                continue
            session, location = latest[0]
            snapshot = next((item for item in reversed(timeline) if item["effective_at"] <= started), None)
            if snapshot is None:
                report.add("NO EVIDENCE", "startup evidence", f"{label} {location}", "the manifest effective at start", "no applicable manifest")
                continue
            matching = [item for item in receipts.get((provider, runtime, session), []) if item[1] == started]
            if not matching:
                report.add("NO EVIDENCE", "startup evidence", f"{label} {location}", "a matching startup receipt", "no matching receipt")
                continue
            _, _, location, receipt = min(matching, key=lambda item: (item[0], item[2]))
            check_receipt(receipt, snapshot, f"{label} {location}", report)


def check_receipt(receipt, manifest, location, report):
    if receipt.get("source") not in ("script", "hook"):
        report.add("WARN", "startup receipt", location, "script or hook delivery evidence", "an unverified receipt source")
        return
    loaded = receipt.get("loaded")
    expected = [
        {"path": name, **manifest["files"][name]}
        for name in manifest["always_load"]
    ]
    if not isinstance(loaded, list) or len(loaded) != len(expected):
        seen = f"{len(loaded)} reported loads" if isinstance(loaded, list) else "no load list"
        report.add("FAIL", "startup receipt", location, f"{len(expected)} ordered loads", seen)
        return
    differences = [
        wanted["path"] for actual, wanted in zip(loaded, expected)
        if not isinstance(actual, dict) or any(actual.get(key) != wanted[key] for key in ("path", "version", "sha256"))
    ]
    if differences:
        report.add("FAIL", "stale startup receipt", location, "ordered paths, versions and SHA-256 values in the manifest", f"mismatch at {', '.join(differences)}")
    else:
        report.add("PASS", "startup receipt", location, "ordered paths, versions and SHA-256 values in the manifest", "all recorded loads match")


def pointer_argument(value):
    name, separator, path = value.partition("=")
    if not separator or not NAME.fullmatch(name) or not path:
        raise argparse.ArgumentTypeError("use PROVIDER=PATH")
    return name, Path(path)


def check(root, memory_dir=None, receipt_dir=None, pointers=None, proposed=False,
          prior_manifests=(), session_logs=(), receipts=()):
    root = Path(root).resolve()
    report = Report()
    manifest = read_manifest(root / "reference/manifest.json", "reference/manifest.json", report)
    if manifest is None:
        return 1
    manifests = [manifest]
    for ordinal, path in enumerate(prior_manifests, 1):
        prior = read_manifest(path, f"prior manifest {ordinal}", report)
        if prior is not None:
            manifests.append(prior)
    timeline = check_timeline(manifests, report)
    check_startup(session_logs, receipts, manifest, timeline, report)
    if pointers is None:
        pointers = {provider: root / "adapters" / (provider + ".md") for provider in manifest["providers"]}
    check_pointers(pointers, manifest, report)
    contents = check_files(root, manifest, report)
    owners = check_rules(contents, report)
    if memory_dir is None or not Path(memory_dir).is_dir():
        report.add("NO EVIDENCE", "memory migration", "memory directory", "migration evidence", "missing or not supplied")
    else:
        check_memory(Path(memory_dir), manifest, contents, owners, proposed, report)
    paths = sorted(Path(receipt_dir).glob("*.json")) if receipt_dir and Path(receipt_dir).is_dir() else []
    if not paths:
        report.add("NO EVIDENCE", "startup receipts", "receipts", "startup evidence", "none found")
    seen_providers = set()
    for path in paths:
        try:
            row = parse_json(read_bytes(path))
            parse_time(row["time"])
            if row.get("provider") not in manifest["providers"] or not matches(NAME, row.get("runtime")):
                raise ValueError("missing identity")
            if row["manifest_version"] != manifest["Version"]:
                raise ValueError("manifest version differs")
            seen_providers.add(row["provider"])
            row["source"] = "script"
            check_receipt(row, manifest, path.name, report)
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            report.add("FAIL", "startup receipt", path.name, "valid matching receipt", "invalid or stale receipt")
    if paths:
        for provider in manifest["providers"]:
            if provider not in seen_providers:
                report.add("NO EVIDENCE", "startup receipts", provider, "startup evidence", "none found")
    return int(report.failed)
