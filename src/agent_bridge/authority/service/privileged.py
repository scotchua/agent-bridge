"""Root-only supervisor with fresh PAM authentication before dropping identity."""
import ctypes
import getpass
import json
import os
from pathlib import Path
import re
import stat

from ..admin import Authentication, PreparedChanges, change_digest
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


def privileged_apply(digest, request_path):
    import pwd
    if os.geteuid() != 0:
        raise PermissionError("privileged backend requires administrator authentication")
    uid = int(os.environ.get("SUDO_UID", "0"))
    request = _read_request(request_path, uid)
    if change_digest(request) != digest:
        raise ValueError("prepared request digest mismatch")
    target = _release_target(request["payload"]["release_digest"]) if request["kind"] == "release" else None
    print("Authenticate prepared change: " + digest, flush=True)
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

    as_service(lambda: PreparedChanges(SERVICE_ROOT).apply(digest, request, Authentication(digest)))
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
