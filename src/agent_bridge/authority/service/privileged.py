"""Root-only supervisor with fresh PAM authentication before dropping identity."""
import ctypes
import base64
import hashlib
import getpass
import json
import os
from pathlib import Path
import re
import stat

from ..admin import Authentication, PreparedChanges, change_digest, validate_request
from .security import validate_tree

SERVICE_ROOT = Path("/Library/Application Support/agent-bridge-authority")
RELEASE_ROOT = Path("/usr/local/libexec/agent-bridge-authority")


def authenticate_admin(uid):
    """Call PAM for this operation; neither sudo timestamps nor euid are evidence.

    Use the macOS sudo PAM policy (including its configured local authenticators),
    but invoke pam_authenticate directly, outside sudo's credential cache.
    """
    import grp
    import pwd
    if os.geteuid() != 0 or uid <= 0:
        raise PermissionError("administrator identity required")
    account = pwd.getpwuid(uid)
    if account.pw_name not in grp.getgrnam("admin").gr_mem and account.pw_gid != grp.getgrnam("admin").gr_gid:
        raise PermissionError("local administrator required")
    pam = ctypes.CDLL("/usr/lib/libpam.dylib")
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")

    class Message(ctypes.Structure):
        _fields_ = [("style", ctypes.c_int), ("text", ctypes.c_char_p)]

    class Response(ctypes.Structure):
        _fields_ = [("response", ctypes.c_void_p), ("code", ctypes.c_int)]

    callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int,
                                     ctypes.POINTER(ctypes.POINTER(Message)),
                                     ctypes.POINTER(ctypes.POINTER(Response)), ctypes.c_void_p)
    libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
    libc.calloc.restype = ctypes.c_void_p
    libc.strdup.argtypes = [ctypes.c_char_p]
    libc.strdup.restype = ctypes.c_void_p

    # Opening a controlling terminal is mandatory; no stdin or askpass fallback.
    challenged = []
    with open("/dev/tty", "r+") as terminal:
        if not os.isatty(terminal.fileno()):
            raise PermissionError("interactive administrator authentication required")

        @callback_type
        def converse(count, messages, responses, context):
            try:
                if count < 1 or count > 16:
                    return 19
                result = ctypes.cast(libc.calloc(count, ctypes.sizeof(Response)), ctypes.POINTER(Response))
                if not result:
                    return 19
                responses[0] = result
                for index in range(count):
                    message = messages[index].contents
                    if message.style == 1:
                        challenged.append(True)
                        answer = getpass.getpass("Administrator authentication: ", stream=terminal)
                        if not answer:
                            return 19
                        result[index].response = libc.strdup(answer.encode())
                        del answer
                        if not result[index].response:
                            return 19
                    elif message.style == 2:
                        result[index].response = libc.strdup(account.pw_name.encode())
                    elif message.style not in (3, 4):
                        return 19
                return 0
            except BaseException:
                return 19

        class Conversation(ctypes.Structure):
            _fields_ = [("callback", callback_type), ("context", ctypes.c_void_p)]

        handle = ctypes.c_void_p()
        pam.pam_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                  ctypes.POINTER(Conversation), ctypes.POINTER(ctypes.c_void_p)]
        pam.pam_authenticate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        pam.pam_acct_mgmt.argtypes = [ctypes.c_void_p, ctypes.c_int]
        pam.pam_end.argtypes = [ctypes.c_void_p, ctypes.c_int]
        status = pam.pam_start(b"sudo", account.pw_name.encode(),
                               ctypes.byref(Conversation(converse, None)), ctypes.byref(handle))
        if status:
            raise PermissionError("administrator authentication refused")
        try:
            status = pam.pam_authenticate(handle, 0)
            if status or not challenged or pam.pam_acct_mgmt(handle, 0):
                raise PermissionError("administrator authentication refused")
        finally:
            pam.pam_end(handle, status)


def _release_target(digest):
    if re.fullmatch("[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid release digest")
    target = RELEASE_ROOT / digest
    for parent in RELEASE_ROOT.resolve().parents:
        info = parent.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unsafe release ancestor")
    # A release must have been installed separately by the root installer.
    from .release import release_digest
    for path in (RELEASE_ROOT, target, *target.rglob("*")):
        info = path.lstat()
        if info.st_uid != 0 or info.st_mode & 0o222 or not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise PermissionError("unsafe installed release")
    if release_digest(target) != digest:
        raise PermissionError("installed release digest mismatch")
    return target


def _read_request(request_path, uid):
    descriptor = os.open(request_path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_size > 8_000_000:
            raise ValueError("unsafe prepared request file")
        content = handle.read(8_000_001)
        if len(content) > 8_000_000:
            raise ValueError("prepared request exceeds size limit")
        return json.loads(content)


def change_summary(request, storage_root=None):
    """Render only verified snapshot content (and protected revocation records)."""
    kind, payload = request["kind"], request["payload"]
    lines = ["Change kind: " + kind]

    def show(label, value):
        # Escape terminal controls in caller-provided strings.
        lines.append(label + ": " + json.dumps(value, sort_keys=True, ensure_ascii=True))

    if kind in ("grant_issue", "grant_revoke"):
        show("Grant digest", payload["grant_digest"])
        if kind == "grant_issue":
            grant = payload["grant"]
            receipt_id = payload["receipt"]["receipt_id"]
        elif storage_root is not None:
            from ..grants import parse_grant
            from contextlib import closing
            import sqlite3
            digest = payload["grant_digest"]
            if re.fullmatch("[0-9a-f]{64}", digest) is None:
                raise ValueError("invalid grant digest")
            grant_value = parse_grant((Path(storage_root) / "policy" / "grants" / (digest + ".json")).read_bytes())
            if grant_value.payload_digest() != digest:
                raise ValueError("stored grant digest mismatch")
            grant = json.loads(grant_value.canonical_json())
            with closing(sqlite3.connect((Path(storage_root) / "authority.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT receipt_id FROM grant_associations WHERE grant_digest=?", (digest,)).fetchone()
            if row is None:
                raise ValueError("unknown grant association")
            receipt_id = row[0]
        else:
            lines.append("Grant details will be read from protected storage before administrator authentication.")
            return "\n".join(lines)
        for label, key in (("Grant id", "id"), ("Allowed effects", "allowed_effects"),
                           ("Forbidden effects", "forbidden_effects"), ("Caps", "caps"),
                           ("Action", "action"), ("Resource", "resource"),
                           ("Requires", "requires"), ("Expires", "expires")):
            show(label, grant[key])
        show("Receipt id", receipt_id)
    elif kind in ("ceilings", "exceptions"):
        content = base64.b64decode(payload["content"], validate=True)
        if hashlib.sha256(content).hexdigest() != payload["digest"]:
            raise ValueError("policy digest mismatch")
        show("Ceiling values" if kind == "ceilings" else "Exceptions", json.loads(content))
    elif kind == "policy":
        show("Policy files", sorted(payload["files"]))
        show("Policy digest", payload["directory_digest"])
    elif kind == "release":
        show("Release digest", payload["release_digest"])
    elif kind == "receipt_record":
        show("Owner attests receipt origin and approval", payload["receipt"])
    return "\n".join(lines)


def confirm_change(digest, request, storage_root=None):
    # A controlling terminal prevents piped or agent-written stdin confirmation.
    with open("/dev/tty", "r+") as terminal:
        if not os.isatty(terminal.fileno()):
            raise PermissionError("interactive owner confirmation required")
        terminal.write(change_summary(request, storage_root) + "\nChange digest: " + digest + "\n")
        terminal.write("Type " + digest[:8] + " to confirm this change: ")
        terminal.flush()
        if terminal.readline().rstrip("\r\n") != digest[:8]:
            raise PermissionError("owner confirmation refused")


def review_request(digest, request_path, uid, storage_root=None):
    request = _read_request(request_path, uid)
    validate_request(request)
    if change_digest(request) != digest:
        raise ValueError("prepared request digest mismatch")
    confirm_change(digest, request, storage_root)
    return request


def privileged_apply(digest, request_path):
    import pwd
    if os.geteuid() != 0:
        raise PermissionError("privileged backend requires administrator authentication")
    uid = int(os.environ.get("SUDO_UID", "0"))
    request = review_request(digest, request_path, uid, SERVICE_ROOT)
    target = _release_target(request["payload"]["release_digest"]) if request["kind"] == "release" else None
    authenticate_admin(uid)
    reread = _read_request(request_path, uid)
    if reread != request or change_digest(reread) != digest:
        raise ValueError("prepared request changed during authentication")
    service = pwd.getpwnam("agentauthority")
    validate_tree(SERVICE_ROOT, service.pw_uid)
    def as_service(operation):
        pid = os.fork()
        if pid == 0:
            try:
                os.initgroups(service.pw_name, service.pw_gid)
                os.setgid(service.pw_gid)
                os.setuid(service.pw_uid)
                os.umask(0o077)
                operation()
            except BaseException:
                os._exit(1)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        if status != 0:
            raise ValueError("administrative change refused; inspect service audit")

    # The receipt verifier attests only the snapshot reviewed above, after PAM.
    from . import StoredReceiptVerifier
    from ..receipts import Receipt
    attestation = Receipt(**request["payload"]["receipt"]) if request["kind"] == "receipt_record" else None
    receipt_verifier = StoredReceiptVerifier(SERVICE_ROOT, owner_attestation=attestation)
    as_service(lambda: PreparedChanges(SERVICE_ROOT, receipt_verifier=receipt_verifier).apply(
        digest, request, Authentication(digest)))
    if target is not None:
        from . import service_lock
        try:
            with service_lock(SERVICE_ROOT):
                _release_target(request["payload"]["release_digest"])
                pointer = RELEASE_ROOT / "next"
                pointer.symlink_to(target.name)
                os.replace(pointer, RELEASE_ROOT / "current")
                PreparedChanges._sync_directory(RELEASE_ROOT)
        except BaseException:
            as_service(lambda: PreparedChanges(SERVICE_ROOT)._log(digest, "FAILED"))
            raise
        as_service(lambda: PreparedChanges(SERVICE_ROOT)._log(digest, "APPLIED"))
