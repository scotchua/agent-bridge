"""Publish one verified nightly close into the one authorized task record.

Canonical, isolated launch (the gate recognises only this form)::

    /usr/bin/env -i LANG=en_US.UTF-8 <gate python> -I -S -B <this file> publish \
        --tasks-root <TR> --capacity-db <DB> \
        --task gemma-packet-product-baseline-20261016 --revision <N> --date <YYYY-MM-DD>

``inspect`` takes the same flags and runs the identical derivation without
writing. ``grant --tasks-root <TR>`` is the privileged one-time standing
opt-in (root only), bound to this publisher's exact bytes and version, the
sibling ``release_install.py`` bytes, the fixed task root and the one task.
It lives in its own root-owned folder, so a release-install approval is never
read as this grant. See docs/CLOSE-PUBLISH.md.

Secure file, lock, owner, ledger and atomic-write primitives come from
``release_install``. Run as a file under ``-I -S -B``, that sibling is loaded
by its absolute no-follow path, never through ``sys.path``.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path


def _refuse_boot(code: str) -> None:
    print(json.dumps({"status": "refused", "code": code, "detail": ""}))
    raise SystemExit(2)


def _load_release_install():
    """``(module, sha256 of the exact source bytes executed or None)``."""
    if __package__:
        from . import release_install
        return release_install, None
    # Run as a file: isolated interpreter only, never the current folder or user paths.
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        _refuse_boot("interpreter_not_isolated")
    try:
        cwd = os.path.realpath(os.getcwd())
    except OSError:
        cwd = None
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.realpath(os.path.abspath(__file__)) != os.path.abspath(__file__) or any(
            entry in ("", ".") or os.path.realpath(entry) in (cwd, here) for entry in sys.path):
        _refuse_boot("import_path_unsafe")
    path = os.path.join(here, "release_install.py")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        _refuse_boot("import_path_unsafe")
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            _refuse_boot("import_path_unsafe")
        source = handle.read()
    import hashlib
    import types
    module = types.ModuleType("agent_bridge_close_publish_release_install")
    module.__file__ = path
    exec(compile(source, path, "exec", dont_inherit=True), module.__dict__)  # noqa: S102
    return module, hashlib.sha256(source).hexdigest()


ri, _RI_SHA = _load_release_install()
CloseError = ri.InstallError

VERSION = "close-publish.v2"
TASK = "gemma-packet-product-baseline-20261016"
TASK_RECORD = ri.TASK_RECORD
GRANT_ROOT = os.path.realpath("/etc/agent-bridge/close-publish-grants")
GRANT_KIND = "agent-bridge.close-publish.standing-grant"
SUBCOMMANDS = ("publish", "inspect")
FLAGS = ("--tasks-root", "--capacity-db", "--task", "--revision", "--date")
TEMP_SUFFIX = ".close-publish-tmp"
MAX_EVIDENCE_BYTES = 16 << 20
MAX_REF_DEPTH = 8

ASSIGNMENT = "current_stable_nightly_assignment"
NEXT_FIELD = "current_next_preparation_assignment"
BACKUP_FIELD = "current_backup_resume_obligation"
REPORT_FIELD = "current_nightly_report"
FORECAST_FIELD = "current_production_forecast_latest"
PENDING = {"status": "SCHEDULED_AWAITING_NATIVE_ADMISSION", "unstarted": True,
           "approved_command_status": "STAGED_FOR_CURRENT_WINDOW"}
CLOSED = {"status": "CLOSED_AT_ORIGINAL_DEADLINE", "unstarted": False,
          "approved_command_status": "CONSUMED"}
ASSIGNMENT_KEYS = ("current_plan", "snapshot", "model", "transport", "model_digest",
                   "profile_sha256", "zone")
BINDING_KEYS = ("model", "model_digest", "profile_sha256", "transport")
OUTCOME_REFS = ("report", "forecast", "accounting", "reservation", "global_proof",
                "final_frozen_tail")
QUEUE = "nightly/queue.jsonl"
NATIVE_STATE = "nightly/state/state.sqlite3"
STOP_FILES = ("nightly/STOP", "nightly/SAFETY_STOP.json",
              "nightly/state/STOP", "nightly/state/SAFETY_STOP.json")
HANDOFF_OPERATION = "handoff_at_clean_boundary"
ACK_STATUS = "clean_exit_requested"
REQUEST_KINDS = ("started", "completed", "uncertain", "not_dispatched")
PAUSE_KIND = "testing_backup_pause"
RESUME_KIND = "testing_backup_resume"
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_REVISION = re.compile(r"[0-9]{1,12}")
_NAME_DATE = re.compile(r"(?<![0-9])(20[0-9]{2})([01][0-9])([0-3][0-9])(?![0-9])")
_SHIFT_ID = re.compile(r"nightly-([0-9]{4}-[0-9]{2}-[0-9]{2})")
_RESERVED = {p.casefold() for p in (TASK_RECORD, *ri.LOCKS, NATIVE_STATE)}


def _fail(code: str, detail: str = "") -> None:
    raise CloseError(code, detail)


def _canon_eq(a, b) -> bool:
    return ri._canon(a) == ri._canon(b)


def _same_shift(a, b) -> bool:
    """The stored shift and close report can encode the same cutoff as 123.0 or 123."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    a_end, b_end = a.get("wall_end"), b.get("wall_end")
    if not (ri._finite(a_end) and ri._finite(b_end) and a_end == b_end):
        return False
    return _canon_eq({key: value for key, value in a.items() if key != "wall_end"},
                     {key: value for key, value in b.items() if key != "wall_end"})


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_root(tasks_root) -> str:
    if not isinstance(tasks_root, str) or not os.path.isabs(tasks_root) \
            or os.path.realpath(tasks_root) != tasks_root:
        _fail("argument_not_canonical", "--tasks-root")
    return tasks_root


# ------------------------------------------------------------------ naming


def check_date(value) -> datetime.date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        _fail("date_invalid")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise CloseError("date_invalid") from None


def names(date: str) -> dict:
    """Every per-date name, derived from ``date`` only (task-relative)."""
    day = check_date(date)
    mondd = MONTHS[day.month - 1] + f"{day.day:02d}"
    compact = date.replace("-", "")
    return {"mondd": mondd, "shift": "nightly-" + date,
            "outcome": f"nightly/{mondd}-overnight-outcome-{compact}.json",
            "next": f"nightly/coordination/{mondd}-preparation/next-preparation-after-close.json",
            "field": f"current_{mondd}_runtime_outcome",
            "temp": "." + TASK_RECORD + "." + compact + TEMP_SUFFIX}


# ------------------------------------------------------------------ grant


def _file_sha(path: str) -> str:
    return ri._sha(ri._read_regular(os.path.realpath(path), ri.MAX_FILE_BYTES,
                                    "publisher_unreadable"))


def grant_evidence(tasks_root: str) -> tuple:
    _canonical_root(tasks_root)
    evidence = (ri._canon({"version": 1, "kind": GRANT_KIND, "publisher_version": VERSION,
                           "publisher_sha256": _file_sha(__file__),
                           "release_install_sha256": _RI_SHA or _file_sha(ri.__file__),
                           "tasks_root": tasks_root, "task": TASK}) + "\n").encode("utf-8")
    return ri._sha(evidence) + ".json", evidence


def _grant_dir(*, create: bool = False) -> int:
    fd = os.open(os.path.sep, ri._DIRFLAGS)
    current = os.path.sep
    try:
        ri._trusted_authority(current, os.fstat(fd), directory=True)
        for part in Path(GRANT_ROOT).parts[1:]:
            created = False
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=fd)
                    created = True
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, ri._DIRFLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            current = os.path.join(current, part)
            if created:
                os.fchmod(fd, 0o755)
            ri._trusted_authority(current, os.fstat(fd), directory=True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _verify_grant(tasks_root: str) -> None:
    """Root-owned standing opt-in for exactly this publisher, root and task."""
    if not ri._supported():
        _fail("unsupported_platform")
    if os.geteuid() == 0:
        _fail("operator_approval_untrusted", "clients must run without root privileges")
    name, expected = grant_evidence(tasks_root)
    try:
        folder = _grant_dir()
        try:
            fd = os.open(name, ri._READFLAGS, dir_fd=folder)
            try:
                ri._trusted_authority(os.path.join(GRANT_ROOT, name), os.fstat(fd),
                                      directory=False)
            except BaseException:
                os.close(fd)
                raise
            data, _ = ri._read_fd(fd, ri.MAX_MANIFEST_BYTES, name,
                                  "operator_approval_untrusted", "operator_approval_unavailable")
        finally:
            os.close(folder)
    except OSError:
        raise CloseError("operator_approval_unavailable") from None
    if data != expected:
        _fail("operator_approval_untrusted")


def grant(tasks_root: str) -> dict:
    """Privileged one-time opt-in. Run from a trusted root-owned copy."""
    if not ri._supported():
        _fail("unsupported_platform")
    if os.geteuid() != 0:
        _fail("operator_privilege_required")
    name, evidence = grant_evidence(tasks_root)
    try:
        folder = _grant_dir(create=True)
        try:
            ri._write_at(folder, name, "." + name + TEMP_SUFFIX, evidence, 0o644)
        finally:
            os.close(folder)
    except OSError:
        raise CloseError("operator_approval_unavailable") from None
    return {"status": "granted", "task": TASK, "publisher_version": VERSION,
            "grant": os.path.join(GRANT_ROOT, name)}


# ------------------------------------------------------------------ plan and command


def plan(tasks_root: str, task: str, date: str) -> list:
    """The one plan gate and publisher share: grant, then the two destinations."""
    _canonical_root(tasks_root)
    if task != TASK:
        _fail("task_not_authorized")
    temp = names(date)["temp"]
    _verify_grant(tasks_root)
    base = os.path.join(tasks_root, task)
    return [os.path.join(base, temp), os.path.join(base, TASK_RECORD)]


def command_words(python: str, publisher: str, subcommand: str, tasks_root: str,
                  capacity_db: str, task: str, revision: int, date: str) -> list:
    return [*ri.ENV_PREFIX, python, *ri.INTERPRETER_FLAGS, publisher, subcommand,
            "--tasks-root", tasks_root, "--capacity-db", capacity_db, "--task", task,
            "--revision", str(revision), "--date", date]


def parse_args(args: list) -> dict | None:
    if len(args) != 1 + 2 * len(FLAGS) or args[0] not in SUBCOMMANDS:
        return None
    values: dict = {"subcommand": args[0]}
    for index, flag in enumerate(FLAGS):
        value = args[2 + 2 * index]
        if args[1 + 2 * index] != flag or not value or "\x00" in value:
            return None
        values[flag[2:].replace("-", "_")] = value
    if not _REVISION.fullmatch(values["revision"]) or not _DATE.fullmatch(values["date"]):
        return None
    values["revision"] = int(values["revision"])
    return values


def parse_command_words(words: list) -> dict | None:
    if words[:1] == ["exec"]:
        words = words[1:]
    n = len(ri.ENV_PREFIX)
    if tuple(words[:n]) != ri.ENV_PREFIX or len(words) < n + 5 \
            or tuple(words[n + 1:n + 4]) != ri.INTERPRETER_FLAGS:
        return None
    parsed = parse_args(words[n + 5:])
    if parsed is None:
        return None
    return {"python": words[n], "publisher": words[n + 4], **parsed}


# ------------------------------------------------------------------ evidence


def _decode(data: bytes, what: str) -> dict:
    try:
        value = ri._strict_json(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CloseError("evidence_invalid", what) from None
    if not isinstance(value, dict):
        _fail("evidence_invalid", what)
    return value


class _Reader:
    """No-follow, component-wise reads under ``<task>/nightly``; one read per path."""

    def __init__(self, item_fd: int, base: str) -> None:
        self.fd = item_fd
        self.base = base
        self.prefix = base + "/nightly/"
        self.bytes: dict = {}

    def key(self, value, what: str) -> tuple:
        """``(absolute path, sha256)`` of a ref; extra metadata keys are allowed."""
        if not isinstance(value, dict):
            _fail("ref_invalid", what)
        path, digest = value.get("path"), value.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str) \
                or not ri._HEX.fullmatch(digest):
            _fail("ref_invalid", what)
        if not path.startswith(self.prefix) or os.path.normpath(path) != path:
            _fail("ref_outside_task", what)
        rel = path[len(self.base) + 1:]
        parts = rel.split("/")
        if not 2 <= len(parts) <= MAX_REF_DEPTH or rel.casefold() in _RESERVED \
                or not all(ri._SEGMENT.fullmatch(p) for p in parts):
            _fail("ref_invalid", what)
        return path, digest

    def at(self, rel: str):
        if rel not in self.bytes:
            found = ri._current(self.fd, rel.split("/"), MAX_EVIDENCE_BYTES)
            self.bytes[rel] = None if found is None else found[0]
        return self.bytes[rel]

    def raw(self, ref, what: str) -> bytes:
        path, digest = self.key(ref, what)
        data = self.at(path[len(self.base) + 1:])
        if data is None:
            _fail("evidence_missing", what)
        if ri._sha(data) != digest:
            _fail("evidence_hash_mismatch", what)
        return data

    def json(self, ref, what: str) -> dict:
        return _decode(self.raw(ref, what), what)

    def fixed(self, rel: str, what: str) -> tuple:
        data = self.at(rel)
        if data is None:
            _fail("evidence_missing", what)
        return _decode(data, what), {"path": self.base + "/" + rel, "sha256": ri._sha(data)}

    def same(self, a, b, what: str) -> bool:
        return self.key(a, what) == self.key(b, what)


def _absent(item_fd: int, rel: str) -> bool:
    parts = rel.split("/")
    dir_fd = ri._walk(item_fd, parts[:-1])
    if dir_fd is None:
        return True
    try:
        os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
        return False
    except FileNotFoundError:
        return True
    finally:
        os.close(dir_fd)


def _load(value, what: str):
    if isinstance(value, bytes):
        value = value.decode("utf-8", "strict")
    if not isinstance(value, str):
        _fail("native_state_unusable", what)
    try:
        return ri._strict_json(value.encode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CloseError("native_state_unusable", what) from None


def _shift_date(sid, value):
    if isinstance(value, str) and _DATE.fullmatch(value):
        return value
    match = _SHIFT_ID.fullmatch(sid) if isinstance(sid, str) else None
    return match.group(1) if match else None


def _native(item_fd: int, base: str, shift_id: str, date: str) -> dict:
    """Read-only: every shift's date, the target shift, and only its events."""
    parts = NATIVE_STATE.split("/")
    dir_fd = ri._walk(item_fd, parts[:-1])
    if dir_fd is None:
        _fail("native_state_missing")
    try:
        try:
            fd = os.open(parts[-1], ri._READFLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            raise CloseError("native_state_missing") from None
        except OSError as exc:
            raise ri._os_refusal(exc, dir_fd, parts[-1]) from None
        try:
            pinned = os.fstat(fd)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    path = os.path.join(base, *parts)
    if not stat.S_ISREG(pinned.st_mode) or os.path.realpath(path) != path:
        _fail("native_state_unusable")
    try:
        db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=1.0,
                             isolation_level=None)
        try:
            db.execute("BEGIN")
            dated = db.execute("SELECT id, json_extract(data, '$.date') FROM shifts").fetchall()
            stored = db.execute("SELECT data FROM shifts WHERE id = ?", (shift_id,)).fetchall()
            events = db.execute(
                "SELECT seq, key, kind, CASE WHEN kind IN (?, ?) THEN data END FROM events "
                "WHERE shift = ? ORDER BY seq", (PAUSE_KIND, RESUME_KIND, shift_id)).fetchall()
            db.execute("ROLLBACK")
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise CloseError("native_state_unusable", type(exc).__name__) from None
    after = os.stat(path, follow_symlinks=False)
    if (after.st_dev, after.st_ino) != (pinned.st_dev, pinned.st_ino):
        _fail("stale_state", "native state replaced")
    dates = [(sid, _shift_date(sid, value)) for sid, value in dated]
    if len(stored) != 1 or any(d is not None and d > date for _, d in dates) \
            or [sid for sid, d in dates if d == date] != [shift_id]:
        _fail("shift_not_latest")
    last: dict = {}
    pauses, resumes = [], []
    for seq, key, kind, data in events:
        if not _count(seq):
            _fail("native_state_unusable", "seq")
        if kind in REQUEST_KINDS:
            last[key] = kind                 # only request status kinds open or close a key
        elif kind == PAUSE_KIND:
            pauses.append((seq, _load(data, "pause event")))
        elif kind == RESUME_KIND:
            resumes.append((seq, _load(data, "resume event")))
    def text(value):
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else value

    return {"shift": _load(stored[0][0], "shift"),
            "open": sorted(str(k) for k, kind in last.items() if kind == "started"),
            "pauses": pauses, "resumes": resumes,
            "digest": ri._sha(ri._canon([sorted(dates, key=str), text(stored[0][0]),
                                         [[text(v) for v in e] for e in events]])
                              .encode("utf-8"))}


def _observed(value) -> bool:
    """Idle and holder-absence observations; one object, a list, or named objects."""
    if isinstance(value, dict) and "idle" not in value:
        value = list(value.values())
    items = value if isinstance(value, list) else [value]
    if not items:
        return False
    for item in items:
        idle = item.get("idle") if isinstance(item, dict) else None
        holder = item.get("inkling_file_holder_absence") if isinstance(item, dict) else None
        if not isinstance(idle, dict) or not isinstance(holder, dict) \
                or idle.get("api_models") != [] or not isinstance(idle["api_models"], list) \
                or idle.get("no_runners") is not True or idle.get("no_connections") is not True \
                or holder.get("model") is not True or holder.get("server") is not True:
            return False
    return True


def derive(item_fd: int, base: str, record: dict, date: str) -> dict:
    """Verify the whole close for ``date`` and return the values to publish."""
    n = names(date)
    sid = n["shift"]
    r = _Reader(item_fd, base)
    assignment = record.get(ASSIGNMENT)
    if not isinstance(assignment, dict) or assignment.get("local_launch_date") != date \
            or any(k not in assignment for k in ASSIGNMENT_KEYS):
        _fail("assignment_mismatch")
    for rel in STOP_FILES:
        if not _absent(item_fd, rel):
            _fail("stop_present", rel)

    outcome, outcome_ref = r.fixed(n["outcome"], "outcome")
    shift = outcome.get("shift")
    binding = shift.get("model_binding") if isinstance(shift, dict) else None
    if outcome.get("status") != CLOSED["status"] or outcome.get("date") != date \
            or not isinstance(binding, dict) or shift.get("id") != sid \
            or shift.get("date") != date or shift.get("zone") != assignment["zone"] \
            or not _canon_eq(shift.get("snapshot"), assignment["snapshot"]) \
            or any(binding.get(k) != assignment[k] for k in BINDING_KEYS) \
            or not ri._finite(shift.get("wall_end")) or not ri._finite(shift.get("tick_end")):
        _fail("outcome_mismatch")
    for key in OUTCOME_REFS:
        r.raw(outcome.get(key), "outcome." + key)
    last = outcome.get("last_restore")
    count = outcome.get("backup_restorations")
    if not isinstance(last, dict) or not _count(count) or count < 1:
        _fail("outcome_mismatch", "last_restore/backup_restorations")
    r.key(last.get("intent"), "last_restore.intent")
    r.key(last.get("resume"), "last_restore.resume")
    reservation_ref = outcome["reservation"]

    native = _native(item_fd, base, sid, date)
    if not _same_shift(native["shift"], shift):
        _fail("shift_mismatch")
    if native["open"]:
        _fail("open_attempt", ",".join(map(str, native["open"]))[:200])

    reservation = r.json(reservation_ref, "reservation")
    if reservation.get("id") != sid or not _same_shift(reservation.get("original_shift"), shift):
        _fail("reservation_mismatch")

    # Night-final proof.
    proof = r.json(outcome["global_proof"], "global_proof")
    if proof.get("shift") != sid or not _same_shift(proof.get("original_shift"), shift) \
            or not r.same(proof.get("reservation"), reservation_ref, "proof.reservation") \
            or not ri._finite(proof.get("checked_wall")) \
            or not float(proof["checked_wall"]) > float(shift["wall_end"]) \
            or not _count(proof.get("remaining_open_attempts")) \
            or proof["remaining_open_attempts"] != 0 or proof.get("stop_files") != [] \
            or proof.get("shared_lease_idle") is not True \
            or not _observed(proof.get("observations")):
        _fail("proof_invalid")
    plan_ref = assignment["current_plan"]
    r.raw(plan_ref, "current_plan")
    activation = r.json(proof.get("activation"), "activation")
    if not _same_shift(activation.get("shift"), shift) \
            or not r.same(activation.get("reservation"), reservation_ref, "activation") \
            or not r.same(activation.get("plan"), plan_ref, "activation.plan"):
        _fail("activation_mismatch")
    ack = r.json(proof.get("handoff_ack"), "handoff_ack")
    if not r.same(ack.get("activation"), proof["activation"], "handoff_ack.activation") \
            or ack.get("status") != ACK_STATUS:
        _fail("handoff_mismatch")
    request = r.json(ack.get("request"), "handoff_request")
    if request.get("shift") != sid \
            or request.get("reservation_sha256") != r.key(reservation_ref, "reservation")[1] \
            or request.get("plan_sha256") != r.key(plan_ref, "plan")[1] \
            or request.get("operation") != HANDOFF_OPERATION:
        _fail("handoff_mismatch", "request")

    # Restorations: the proven list, each matched to its exact journal records.
    entries = proof.get("restorations")
    if not isinstance(entries, list) or len(entries) != count:
        _fail("restoration_invalid", "count")
    proven: dict = {}
    for entry in entries:
        if not isinstance(entry, dict):
            _fail("restoration_invalid")
        intent_key = r.key(entry.get("intent"), "intent")
        resume_key = r.key(entry.get("resume"), "resume")
        r.raw(entry["intent"], "intent")
        resume = r.json(entry["resume"], "resume")
        intents = resume.get("intents")
        if not isinstance(intents, list) or len(intents) != 1 \
                or r.key(intents[0], "resume.intents") != intent_key \
                or resume.get("verified_resumed") is not True \
                or resume.get("worker_observed") is not True \
                or not _count(resume.get("exit")) or resume["exit"] != 0:
            _fail("restoration_invalid")
        if intent_key in proven or resume_key in proven.values():
            _fail("restoration_invalid", "duplicate")
        proven[intent_key] = resume_key
    paused: dict = {}
    for seq, data in native["pauses"]:
        pause = r.json(data, "journal pause")
        intent_key = r.key(pause.get("intent"), "journal pause.intent")
        if intent_key not in proven:
            _fail("backup_outstanding", "unproven pause")
        paused.setdefault(intent_key, []).append(seq)
    resumed: dict = {}
    for seq, data in native["resumes"]:
        r.raw(data, "journal resume")
        resume_key = r.key(data, "journal resume")
        if resume_key not in proven.values():
            _fail("restoration_invalid", "unproven journal resume")
        if resume_key in resumed:
            _fail("restoration_invalid", "duplicate journal resume")
        resumed[resume_key] = seq
    if len(resumed) != count:
        _fail("restoration_invalid", "journal count")
    order = []
    for intent_key, resume_key in proven.items():
        if resume_key not in resumed or intent_key not in paused:
            _fail("restoration_invalid", "not in journal")
        at = resumed[resume_key]
        if not any(seq < at for seq in paused[intent_key]) \
                or any(seq > at for seq in paused[intent_key]):
            _fail("backup_outstanding")
        order.append((at, intent_key, resume_key))
    _, final_intent, final_resume = max(order)
    if r.key(last["intent"], "last_restore") != final_intent \
            or r.key(last["resume"], "last_restore") != final_resume:
        _fail("restoration_invalid", "last_restore")

    # Final cleanup is outcome.final_frozen_tail; its single batch is the live queue.
    cleanup_ref = outcome["final_frozen_tail"]
    cleanup = r.json(cleanup_ref, "final_frozen_tail")
    batch = cleanup.get("batch")
    if (cleanup.get("shift") != sid and not _same_shift(cleanup.get("shift"), shift)) \
            or cleanup.get("stop_present") is not False \
            or not r.same(cleanup.get("reservation"), reservation_ref, "cleanup.reservation") \
            or not r.same(cleanup.get("backup_resume"), last["resume"], "cleanup.backup_resume") \
            or not isinstance(batch, dict) or batch.get("dispatch") is not True:
        _fail("cleanup_mismatch")
    r.raw(batch, "cleanup.batch")
    queue = r.at(QUEUE)
    if queue is None or queue != (ri._canon(batch) + "\n").encode("utf-8"):
        _fail("cleanup_queue_mismatch")

    # Next instruction for the following preparation.
    instruction, next_ref = r.fixed(n["next"], "next_instruction")
    if not r.same(instruction.get("closed_outcome"), outcome_ref, "closed_outcome") \
            or instruction.get("closed_shift") != sid \
            or not r.same(instruction.get("all_staged_and_frozen_keys_and_dispositions"),
                          outcome["accounting"], "next.accounting") \
            or not r.same(instruction.get("final_frozen_tail"), cleanup_ref, "next.tail"):
        _fail("next_instruction_mismatch")

    return {"date": date, "field": n["field"], "outcome": outcome_ref, "next": next_ref,
            "report": outcome["report"], "forecast": outcome["forecast"],
            "global_proof": outcome["global_proof"], "cleanup": cleanup_ref,
            "intent": last["intent"], "resume": last["resume"], "restorations": count,
            "intents": sorted(proven), "native": native["digest"],
            "digests": {p: (None if b is None else ri._sha(b))
                        for p, b in sorted(r.bytes.items())}}


def _ref_date(value):
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("date"), str) and _DATE.fullmatch(value["date"]):
        return value["date"]
    path = value.get("path")
    found = _NAME_DATE.findall(os.path.basename(path)) if isinstance(path, str) else []
    return "-".join(found[-1]) if found else None


def _monotonic(record: dict, out: dict, field: str, ref, date: str) -> None:
    existing = _ref_date(record.get(field))
    if existing is None or existing <= date:
        out[field] = ref


def transition(record: dict, evidence: dict) -> dict:
    """``task.json`` with only the published fields set; idempotent."""
    out = dict(record)
    assignment = dict(record[ASSIGNMENT])
    assignment.update(CLOSED)
    out[ASSIGNMENT] = assignment
    out[evidence["field"]] = evidence["outcome"]
    out[NEXT_FIELD] = evidence["next"]
    _monotonic(record, out, REPORT_FIELD, evidence["report"], evidence["date"])
    _monotonic(record, out, FORECAST_FIELD, evidence["forecast"], evidence["date"])
    backup = dict(record[BACKUP_FIELD])
    backup.update({"status": "RESUMED", "all_owned_pause_intents_resolved": True,
                   "outstanding_owned_pause": False, "actual_resume": evidence["resume"],
                   "last_owned_intent": evidence["intent"],
                   "night_final_proof": evidence["global_proof"], "cleanup": evidence["cleanup"]})
    out[BACKUP_FIELD] = backup
    return out


def _check_record(record: dict, evidence: dict, base: str) -> str:
    """``pending`` or ``closed``; refuses stale, blank or conflicting state."""
    assignment = record[ASSIGNMENT]
    state = {k: assignment.get(k) for k in PENDING}
    if state == PENDING:
        name = "pending"
    elif state == CLOSED:
        name = "closed"
    else:
        _fail("assignment_state_unsupported")
    nxt = record.get(NEXT_FIELD)
    if not isinstance(nxt, dict) or not isinstance(nxt.get("path"), str) or not nxt["path"]:
        _fail("next_assignment_blank")
    backup = record.get(BACKUP_FIELD)
    if not isinstance(backup, dict) or not backup:
        _fail("backup_obligation_blank")
    if backup.get("outstanding_owned_pause") is True or backup.get("status") != "RESUMED":
        owned = backup.get("last_owned_intent")
        key = _Reader(-1, base).key(owned, "obligation") if isinstance(owned, dict) else None
        if key is None or list(key) not in [list(k) for k in evidence["intents"]]:
            _fail("backup_outstanding", "existing obligation not resolved by this night")
    previous = record.get(evidence["field"])
    if previous is not None and not _canon_eq(previous, evidence["outcome"]):
        _fail("previous_evidence_present", evidence["field"])
    return name


def _encode(record: dict, updated: dict, field: str) -> bytes:
    data = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    allowed = {ASSIGNMENT, NEXT_FIELD, BACKUP_FIELD, REPORT_FIELD, FORECAST_FIELD, field}
    check = ri._strict_json(data)
    changed = set(check) ^ set(record)
    changed |= {k for k in record if k in check and not _canon_eq(record[k], check[k])}
    before, after = record[ASSIGNMENT], check[ASSIGNMENT]
    if not _canon_eq(check, updated) or changed - allowed or set(before) != set(after) \
            or any(not _canon_eq(before[k], after[k]) for k in before if k not in CLOSED):
        _fail("publication_not_narrow")
    return data


# ------------------------------------------------------------------ session


def _owner(item_fd: int, capacity_db: str, task: str, revision: int, now: float) -> tuple:
    found = ri._read_at(item_fd, TASK_RECORD, ri.MAX_RECORD_BYTES)
    if found is None:
        _fail("task_record_missing")
    raw, mode = found
    try:
        record = ri._strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CloseError("task_record_unreadable") from None
    workload = record.get("workload") if isinstance(record, dict) else None
    claim = workload.get("claim") if isinstance(workload, dict) else None
    if not isinstance(claim, dict):
        _fail("claim_not_live")
    if not _count(workload.get("revision")) or workload["revision"] != revision:
        _fail("revision_mismatch")
    owner, stage = claim.get("owner"), claim.get("stage")
    if not all(isinstance(v, str) and ri._TOKEN.fullmatch(v) for v in (owner, stage)):
        _fail("claim_not_live")
    lease = claim.get("lease_expires_at")
    if claim.get("released_at") is not None or not ri._finite(lease) \
            or float(lease) <= now + ri.LEASE_MARGIN_SECONDS:
        _fail("claim_not_live")
    ri._verify_ledger(capacity_db, task, {"owner": owner, "stage": stage}, now)
    return record, raw, mode


def run(subcommand: str, tasks_root: str, capacity_db: str, task: str, revision: int,
        date: str, *, now: float | None = None) -> dict:
    """``inspect`` or ``publish`` under the task's three canonical locks."""
    if not ri._supported():
        _fail("unsupported_platform")
    if subcommand not in SUBCOMMANDS or not _count(revision):
        _fail("usage")
    plan(tasks_root, task, date)
    if not isinstance(capacity_db, str) or not os.path.isabs(capacity_db) \
            or os.path.realpath(capacity_db) != capacity_db:
        _fail("argument_not_canonical", "--capacity-db")
    clock = time.time if now is None else (lambda: now)
    temp = names(date)["temp"]
    base = os.path.join(tasks_root, task)
    held = [ri._open_root(tasks_root)]
    try:
        try:
            item_fd = os.open(task, ri._DIRFLAGS, dir_fd=held[0])
        except FileNotFoundError:
            raise CloseError("task_missing") from None
        except OSError as exc:
            raise ri._os_refusal(exc, held[0], task) from None
        held.append(item_fd)
        ri._no_repo(item_fd)
        for relative in ri.LOCKS:        # owner, queue, claim: release_install's order
            held.append(ri._lock(item_fd, relative))
        record, raw, mode = _owner(item_fd, capacity_db, task, revision, clock())
        evidence = derive(item_fd, base, record, date)
        state = _check_record(record, evidence, base)
        updated = transition(record, evidence)
        result = {"task": task, "date": date, "field": evidence["field"],
                  "outcome": evidence["outcome"], "next": evidence["next"],
                  "backup_restorations": evidence["restorations"]}
        if _canon_eq(updated, record):
            return {"status": "already_published", "written": 0, **result}
        if state == "closed":
            _fail("closed_evidence_differs")
        data = _encode(record, updated, evidence["field"])
        if subcommand == "inspect":
            return {"status": "ready", "written": 0, **result}
        leftover = ri._read_at(item_fd, temp, ri.MAX_RECORD_BYTES)
        if leftover is not None and not any(b.startswith(leftover[0]) for b in (raw, data)):
            _fail("temporary_conflict", temp)
        # Fresh re-read of every input under the same locks; anything moved is stale.
        fresh = derive(item_fd, base, record, date)
        _, raw_again, _ = _owner(item_fd, capacity_db, task, revision, clock())
        if raw_again != raw or fresh != evidence:
            _fail("stale_state")
        ri._write_at(item_fd, TASK_RECORD, temp, data, ri._keep(mode))
        found = ri._read_at(item_fd, TASK_RECORD, ri.MAX_RECORD_BYTES)
        if found is None or found[0] != data:
            _fail("verify_failed", TASK_RECORD)
        return {"status": "published", "written": 1, **result}
    finally:
        for fd in reversed(held):
            os.close(fd)


def main(argv: list | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[:1] == ["grant"]:
            if len(args) != 3 or args[1] != "--tasks-root":
                _fail("usage", "grant --tasks-root <TR>")
            result = grant(args[2])
        else:
            parsed = parse_args(args)
            if parsed is None:
                _fail("usage", "publish|inspect with exactly the five flags in order")
            result = run(parsed.pop("subcommand"), **parsed)
    except CloseError as exc:
        print(json.dumps({"status": "refused", "code": exc.code, "detail": exc.detail}))
        return 2
    except Exception as exc:  # noqa: BLE001 - class name only, never content
        print(json.dumps({"status": "failed", "code": type(exc).__name__}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
