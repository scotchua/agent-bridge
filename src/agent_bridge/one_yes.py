"""Let the operator say yes, once, to one project or one usage limit.

Each request is described first, with a ``seen`` value. The yes must bring that
value back, so it covers only what was shown. A yes to a project counts only
where the routing policy says nothing. A yes to a usage limit raises that limit
to 100% until the usage window resets. The usage check still stops the service
at 100%, so a yes cannot lead to extra charges.

Like ``review_approval``, this is not a boundary against a program already
running as the same user, which could write these records itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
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


def _approvals_folder(state_root: str) -> None:
    folder = os.path.join(state_root, "approvals")
    if os.path.lexists(folder):
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            raise ApprovalError("The bridge's approvals folder is a link or a file, so nothing was saved there.")
        # Closing it now would bring back whatever someone else may have put in it.
        if not operator_settings.only_owner_can_change(folder):
            raise ApprovalError("Other accounts can change the bridge's approvals folder, so nothing was saved there.")
    store.secure_mkdir(folder)


def record_review(state_root: str, ref: str, *, approval_ref: str, now: float | None = None) -> None:
    """Put a yes to one held review on the same record, by its short reference."""
    try:
        _log(state_root, {"kind": "review", "review": ref, "approval_ref": approval_ref,
                          "at": time.time() if now is None else now})
    except OSError:
        raise ApprovalError("The approval could not be saved.") from None


def _log(state_root: str, entry: dict) -> None:
    """Every yes is on record before it takes effect."""
    path = os.path.join(state_root, LOG_FILE)
    _approvals_folder(state_root)
    if os.path.lexists(path):
        found = os.lstat(path)
        if (not stat.S_ISREG(found.st_mode)
                or not operator_settings.only_owner_can_change(path)):
            raise ApprovalError("The bridge's log of your approvals is a link, or other accounts can change it, "
                                "so nothing was approved.")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "ab+") as handle:
        # A line cut short by a crash must not swallow this one.
        if handle.seek(0, os.SEEK_END):
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        handle.write(json.dumps(entry, sort_keys=True).encode("utf-8") + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
    if os.name != "nt":  # A new file's name is saved with its folder.
        folder = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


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
    try:
        identity = autoroute.project_identity(project)
    except OSError:
        raise ApprovalError("That project's folder could not be checked.") from None
    return {"kind": "project", "project": str(project), "client_work_allowed": "execution" in policy.client_derived_routes,
            "identity": identity, "seen": _seen("project", str(project), identity)}


def _save_projects(state_root: str, change) -> None:
    path = os.path.join(state_root, autoroute.APPROVED_PROJECTS)
    _approvals_folder(state_root)
    with store.file_lock(path + ".lock"):
        projects = autoroute.approved_projects(state_root)
        # Saving over anything that was not understood would drop it without a word.
        if os.path.lexists(path):
            try:
                if (not operator_settings.only_owner_can_change(path)
                        or json.loads(operator_settings._read_trusted(path) or "")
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
    entry = {"classification": PROJECT_ANSWERS[answer], "approval_ref": approval_ref, "approved_at": time.time(),
             "identity": request["identity"]}

    def add(projects: dict) -> None:
        # Two questions can be open at once. The first answer stands.
        if projects.get(request["project"], {}).get("identity") == request["identity"]:
            raise ApprovalError("That project was approved a moment ago. This answer was not used.")
        projects[request["project"]] = entry

    try:
        _log(state_root, {"kind": "project", "project": request["project"], "answer": answer,
                          "approval_ref": approval_ref, "at": entry["approved_at"]})
        _save_projects(state_root, add)
        access = autoroute.load_policy(state_root).for_explicit_repo(request["project"])
    except (OSError, ValueError):
        raise ApprovalError("The approval could not be saved.") from None
    if access.rule != "approved" or access.entry.classification != entry["classification"]:
        # Remove only this yes. Another answer may have replaced it by now.
        _save_projects(state_root, lambda projects: projects.get(request["project"]) == entry
                       and projects.pop(request["project"]))
        raise ApprovalError("The approval could not be used, so it was removed. This project may keep its data "
                            "inside another project. If so, approve it as one that has client files.")
    return request


def forget_project(state_root: str, project: str) -> bool:
    """Take back a yes. Work that has not started yet is stopped too."""
    known = autoroute.approved_projects(state_root)
    choices = [project, autoroute.disk_path(project)]
    try:  # Any of its worktrees names the project too.
        choices.append(autoroute.load_policy(state_root).for_explicit_repo(project).project)
    except (OSError, ValueError):
        pass
    key = next((choice for choice in choices if choice in known), None)
    if key is None:
        return False
    _save_projects(state_root, lambda projects: projects.pop(key, None))
    return True


def _stopped_by_limit(router: StageRouter, service: str, now: float) -> list[dict]:
    """The windows for which the operator's own limit is stopping ``service`` now."""
    row = capacity_feed._fresh_refusal(router.capacity_rows(), service, now)
    if row is None or row["source"] != capacity_feed.FEED_SOURCE:
        return []
    record, causes = capacity_feed._matching_record(router, service, row)
    held = record.get("hold_until") if record is not None else None
    if held is not None and held >= now:
        return []
    return [cause for cause in causes or [] if cause["resets_at"] > now]


def limit_request(capacity_db: str, service: str, *, now: float | None = None) -> dict:
    """The usage limit that is stopping ``service``, and when a yes would end."""
    if service not in SERVICES:
        raise ApprovalError("Choose claude, codex or gemini.")
    name, now = SERVICES[service], time.time() if now is None else now
    try:
        router = StageRouter(capacity_db, existing_only=True, clock=lambda: now)
        if router.ceiling_approved_until(service, now) is not None:
            raise ApprovalError(f"{name} already has your yes. It counts from the next usage check until its usage "
                                "resets, or until nothing is left.")
        causes = _stopped_by_limit(router, service, now)
        # This adds the weekly window, so one yes lasts the week and not five hours.
        windows = causes + capacity_feed.last_windows(router, service, now)
    except (OSError, RoutingError, capacity_router.sqlite3.Error):
        raise ApprovalError("The usage records could not be read.") from None
    if not causes:
        raise ApprovalError(f"{name} is not stopped by your usage limit.")
    # The usage check stops a used-up service whatever was approved. This only
    # saves the operator a yes that would do nothing.
    if any(window["used_percent"] >= 100 for window in windows):
        raise ApprovalError(f"{name} has no usage left. Going on could cost money, "
                            "so a yes cannot allow it. It works again when its usage resets.")
    # Whole minutes, so the end that is shown is the end that is saved.
    until = min(max(window["resets_at"] for window in windows), now + capacity_router.MAX_APPROVAL_SECONDS)
    until = until // 60 * 60
    if until <= now + capacity_feed.OVERRIDE_LEAD_SECONDS:
        raise ApprovalError(f"{name} works again in a few minutes, when its usage resets.")
    return {"kind": "limit", "service": service, "until": until,
            "used_percent": max(cause["used_percent"] for cause in causes), "seen": json.dumps([service, until])}


def approve_limit(state_root: str, capacity_db: str, service: str, *, seen: str, approval_ref: str,
                  now: float | None = None) -> dict:
    """Raise the operator's limit for ``service`` to 100%, no longer than was shown.

    This only saves the yes. The next usage check applies it to what it reads
    then, so nothing here can start a service on old numbers.
    """
    now = time.time() if now is None else now
    request = limit_request(capacity_db, service, now=now)
    try:
        shown_service, shown_until = json.loads(seen)
        # Services move their reset times by a few seconds.
        same = shown_service == service and abs(shown_until - request["until"]) <= RESET_DRIFT_SECONDS
    except (TypeError, ValueError):
        same = False
    if not same:
        raise ApprovalError("The usage changed after it was shown. Nothing was approved.")
    request["until"] = min(request["until"], shown_until)
    try:
        _log(state_root, {"kind": "limit", "service": service, "until": request["until"],
                          "approval_ref": approval_ref, "at": now})
        StageRouter(capacity_db, clock=lambda: now).approve_ceiling(
            service, until=request["until"], approval_ref=approval_ref)
    except (OSError, RoutingError, capacity_router.sqlite3.Error) as exc:
        if str(exc) == "approval_exists":
            raise ApprovalError(f"{SERVICES[service]} got your yes a moment ago. This answer was not used.") from None
        raise ApprovalError("The approval could not be saved.") from None
    return request
