"""Let the operator say yes, once, to one project or one usage limit.

Each request is described first, with a ``seen`` value. The yes must bring that
value back, so it covers only what was shown. A yes to a project counts only
where the routing policy says nothing. A yes to a usage limit ends when the
usage window resets, and never applies once a window is completely used, so it
cannot lead to extra charges.

Like ``review_approval``, this is not a boundary against a program already
running as the same user, which could write these records itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import capacity_router, operator_settings, store
from .capacity_router import RoutingError, StageRouter
from .orchestration import autoroute, capacity_feed

LOG_FILE = os.path.join("approvals", "log.jsonl")
RESET_DRIFT_SECONDS = 600
SERVICES = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini"}
#: What the operator can answer for a project, and the label it becomes.
PROJECT_ANSWERS = {"own": "internal_nonclient", "client": "client_derived"}


class ApprovalError(Exception):
    """A fixed message for the operator."""


def _seen(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


def _log(state_root: str, entry: dict) -> None:
    """Every yes is on record before it takes effect."""
    path = os.path.join(state_root, LOG_FILE)
    store.secure_mkdir(os.path.dirname(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def project_request(state_root: str, folder: str) -> dict:
    """The project ``folder`` belongs to, if a yes is all it lacks."""
    if not isinstance(folder, str) or not os.path.isabs(folder):
        raise ApprovalError("Give the project's full folder path.")
    try:
        policy = autoroute.load_policy(state_root)
        access = policy.for_explicit_repo(folder)
    except (OSError, ValueError):
        raise ApprovalError("The list of allowed projects could not be read.") from None
    if access.project is None:
        raise ApprovalError("That folder is not a Git project, or its Git files could not be checked.")
    if access.rule != "none":
        raise ApprovalError("That project already has a rule, so there is nothing to approve.")
    project = Path(access.project)
    if project == project.parent or os.path.realpath(project) == os.path.realpath(os.path.expanduser("~")):
        raise ApprovalError("A whole disk or home folder cannot be approved.")
    found = os.stat(project)
    return {"kind": "project", "project": str(project), "client_work_allowed": "execution" in policy.client_derived_routes,
            "seen": _seen("project", str(project), found.st_dev, found.st_ino)}


def _save_projects(state_root: str, change) -> None:
    path = os.path.join(state_root, autoroute.APPROVED_PROJECTS)
    store.secure_mkdir(os.path.dirname(path))
    with store.file_lock(path + ".lock"):
        projects = autoroute.approved_projects(state_root)
        # Saving over anything that was not understood would drop it without a word.
        if os.path.lexists(path):
            try:
                if (json.loads(operator_settings._read_trusted(path) or "")
                        != {"version": 1, "projects": projects}):
                    raise ValueError
            except (operator_settings._Refused, ValueError, RecursionError):
                raise ApprovalError("The saved project approvals could not be read, so nothing was changed.") from None
        change(projects)
        store.atomic_write_json(path, {"version": 1, "projects": projects})


def approve_project(state_root: str, folder: str, answer: str, *, seen: str, approval_ref: str) -> dict:
    """Save the operator's yes and confirm the project check accepts it."""
    if answer not in PROJECT_ANSWERS:
        raise ApprovalError("Say whether the project is your own work or has client files.")
    request = project_request(state_root, folder)
    if request["seen"] != seen:
        raise ApprovalError("The project changed after it was shown. Nothing was approved.")
    if answer == "client" and not request["client_work_allowed"]:
        raise ApprovalError("This computer is set to keep client files away from the other assistants. "
                            "Run setup again to change that first.")
    entry = {"classification": PROJECT_ANSWERS[answer], "approval_ref": approval_ref, "approved_at": time.time()}
    try:
        _log(state_root, {"kind": "project", "project": request["project"], "answer": answer,
                          "approval_ref": approval_ref, "at": entry["approved_at"]})
        _save_projects(state_root, lambda projects: projects.update({request["project"]: entry}))
        access = autoroute.load_policy(state_root).for_explicit_repo(request["project"])
    except (OSError, ValueError):
        raise ApprovalError("The approval could not be saved.") from None
    if access.rule != "approved" or access.entry.classification != entry["classification"]:
        _save_projects(state_root, lambda projects: projects.pop(request["project"], None))
        raise ApprovalError("The approval could not be used, so it was removed. This project may keep its data "
                            "inside another project. If so, approve it as one that has client files.")
    return request


def forget_project(state_root: str, project: str) -> bool:
    """Take back a yes. Work that has not started yet is stopped too."""
    known = autoroute.approved_projects(state_root)
    key = project if project in known else autoroute.disk_path(project)
    if key not in known:
        return False
    _save_projects(state_root, lambda projects: projects.pop(key, None))
    return True


def _stopped_by_limit(router: StageRouter, service: str, now: float) -> tuple[list[dict], dict | None]:
    """The windows over the operator's limit, and the live refusal if there is one."""
    row = capacity_feed._fresh_refusal(router.capacity_rows(), service, now)
    if row is not None and row["source"] == capacity_feed.FEED_SOURCE:
        record, causes = capacity_feed._matching_record(router, service, row)
        held = record.get("hold_until") if record is not None else None
        if causes and not (held is not None and held >= now):
            return causes, row
    elif row is None:
        paused = router.ceiling_suspension(service)
        if paused is not None and paused["until"] > now:
            return capacity_feed._causes(paused["causes"]) or [], None
    return [], None


def limit_request(capacity_db: str, service: str, *, snapshot_dir: str | None = None,
                  now: float | None = None) -> dict:
    """The usage limit that is stopping ``service``, and when a yes would end."""
    if service not in SERVICES:
        raise ApprovalError("Choose claude, codex or gemini.")
    now = time.time() if now is None else now
    try:
        router = StageRouter(capacity_db, existing_only=True, clock=lambda: now)
        if router.ceiling_approved_until(service, now) is not None:
            raise ApprovalError(f"{SERVICES[service]} already has your yes until its usage resets.")
        causes, _row = _stopped_by_limit(router, service, now)
    except (OSError, RoutingError, capacity_router.sqlite3.Error):
        raise ApprovalError("The usage records could not be read.") from None
    causes = [cause for cause in causes if cause["resets_at"] > now]
    if not causes:
        raise ApprovalError(f"{SERVICES[service]} is not stopped by your usage limit.")
    if capacity_router.windows_used_up(causes, now):
        raise ApprovalError(f"{SERVICES[service]} has no usage left. Going on could cost money, "
                            "so a yes cannot allow it. It works again when its usage resets.")
    resets = [cause["resets_at"] for cause in causes]
    if snapshot_dir:
        # The weekly window, so one yes lasts the week and not five hours.
        source = next(name for name, route in capacity_feed.SOURCES.items() if route == service)
        _reason, windows = capacity_feed.usable_buckets(
            capacity_feed.load_snapshot(Path(snapshot_dir), source), source, now,
            max_age_seconds=capacity_feed.MAX_AGE_SECONDS_BY_ROUTE.get(service, capacity_feed.MAX_AGE_SECONDS))
        resets += [window["resets_at"] for window in windows]
    until = min(max(resets), now + capacity_router.MAX_APPROVAL_SECONDS)
    return {"kind": "limit", "service": service, "until": until,
            "used_percent": max(cause["used_percent"] for cause in causes),
            "seen": _seen("limit", service, sorted(cause["key"] for cause in causes))}


def approve_limit(state_root: str, capacity_db: str, service: str, *, seen: str, until: float, approval_ref: str,
                  snapshot_dir: str | None = None, now: float | None = None) -> dict:
    """Let ``service`` go past the operator's usage limit until ``until``, the end that was shown."""
    now = time.time() if now is None else now
    request = limit_request(capacity_db, service, snapshot_dir=snapshot_dir, now=now)
    # Services move their reset times by a few seconds. A different window is a different question.
    if request["seen"] != seen or not abs(request["until"] - until) <= RESET_DRIFT_SECONDS:
        raise ApprovalError("The usage changed after it was shown. Nothing was approved.")
    request["until"] = min(request["until"], until)
    try:
        _log(state_root, {"kind": "limit", "service": service, "until": request["until"],
                          "approval_ref": approval_ref, "at": now})
        router = StageRouter(capacity_db, clock=lambda: now)
        router.approve_ceiling(service, until=request["until"], approval_ref=approval_ref)
        causes, row = _stopped_by_limit(router, service, now)
        if row is not None:
            # What the usage check does on its next pass, done now.
            router.suspend_ceiling(service, until=max(cause["resets_at"] for cause in causes),
                                   causes=capacity_feed._merge_causes(causes))
            router.end_refusal(service, source=capacity_feed.FEED_SOURCE, observed_at=row["observed_at"], now=now)
    except (OSError, RoutingError, capacity_router.sqlite3.Error):
        raise ApprovalError("The approval could not be saved.") from None
    return request
