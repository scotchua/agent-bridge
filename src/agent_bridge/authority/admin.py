"""Prepared, digest-bound changes; deliberately absent from the action API."""
import base64
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import tempfile

from .envelope import _canonical
from .grant_store import GrantAssociations
from .grants import parse_grant
from .policy_digest import effective_policy_digest
from .receipts import Receipt
from .service import StoredReceiptVerifier, service_lock
from .store import StagedActionStore, _now


KINDS = {"release", "policy", "grant_issue", "grant_revoke", "exceptions", "ceilings", "receipt_record"}


def change_digest(request):
    return hashlib.sha256(_canonical(request).encode()).hexdigest()


def validate_request(request):
    if (set(request) != {"nonce", "kind", "payload"}
            or request["kind"] not in KINDS
            or not isinstance(request["nonce"], str)
            or re.fullmatch("[0-9a-f]{64}", request["nonce"]) is None
            or not isinstance(request["payload"], dict)):
        raise ValueError("invalid prepared request")
    # Complete content (not mutable source paths) is bound by the digest.
    _canonical(request)


class PreparedChanges:
    def __init__(self, root, receipt_verifier=None):
        self.receipt_verifier = receipt_verifier or StoredReceiptVerifier(root)
        self.root = Path(root)
        self.store = StagedActionStore(self.root / "authority.sqlite3")
        with self.store._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS admin_nonces (nonce TEXT PRIMARY KEY, digest TEXT UNIQUE, request_json TEXT, state TEXT, uid INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS admin_audit (digest TEXT PRIMARY KEY, kind TEXT, state TEXT, at TEXT)")

    def register(self, request, peer):
        """The separate prepare endpoint can record a nonce, never apply a change."""
        validate_request(request)
        digest = change_digest(request)
        with service_lock(self.root), self.store._write() as db:
            db.execute("INSERT INTO admin_nonces VALUES (?,?,?,'PREPARED',?)",
                       (request["nonce"], digest, _canonical(request), peer[0]))
        return {"digest": digest}

    def apply(self, digest, request, authentication):
        validate_request(request)
        if change_digest(request) != digest:
            raise ValueError("prepared request digest mismatch")
        # An authentication capability is per digest and single-use, even in-process.
        authentication.consume(digest)
        with service_lock(self.root):
            with self.store._write() as db:
                row = db.execute("SELECT * FROM admin_nonces WHERE nonce=?", (request["nonce"],)).fetchone()
                if (row is None or row["digest"] != digest or row["state"] != "PREPARED"
                        or row["request_json"] != _canonical(request)):
                    raise ValueError("unknown, changed or consumed nonce")
                # Burn before any filesystem side effect. Crashes cannot replay a change.
                db.execute("UPDATE admin_nonces SET state='CONSUMED' WHERE nonce=?", (request["nonce"],))
                db.execute("INSERT INTO admin_audit VALUES (?,?,'STARTED',?)", (digest, request["kind"], _now()))
            try:
                self._apply_payload(request["kind"], request["payload"])
            except BaseException:
                self._log(digest, "FAILED")
                raise
            self._log(digest, "AWAITING_ACTIVATION" if request["kind"] == "release" else "APPLIED")

    def _log(self, digest, state):
        with self.store._write() as db:
            db.execute("UPDATE admin_audit SET state=?,at=? WHERE digest=?", (state, _now(), digest))

    def _apply_payload(self, kind, payload):
        if kind == "receipt_record":
            if set(payload) != {"receipt"}:
                raise ValueError("invalid receipt record")
            receipt = Receipt(**payload["receipt"])
            try:
                verified = self.receipt_verifier.verify_origin(receipt) is True
            except Exception as exc:
                raise ValueError("receipt origin verification failed") from exc
            if not verified:
                raise ValueError("receipt origin is unverified")
            from .receipts import is_unambiguous_yes
            if (not all(isinstance(value, str) and value for value in asdict(receipt).values())
                    or not is_unambiguous_yes(receipt.typed_text)
                    or re.fullmatch("[0-9a-f]{64}", receipt.named_digest) is None):
                raise ValueError("invalid approval receipt")
            path = self.root / "credentials" / "receipts.json"
            records = json.loads(path.read_text()) if path.exists() else {}
            if receipt.receipt_id in records:
                raise ValueError("receipt already recorded")
            records[receipt.receipt_id] = asdict(receipt)
            self._replace(path, _canonical(records).encode())
        elif kind == "grant_issue":
            if set(payload) != {"grant", "grant_digest", "receipt"}:
                raise ValueError("invalid grant change")
            grant = parse_grant(_canonical(payload["grant"]).encode())
            receipt = Receipt(**payload["receipt"])
            if grant.payload_digest() != payload["grant_digest"]:
                raise ValueError("grant digest mismatch")
            # Persist the payload before association. No association means no authority.
            path = self.root / "policy" / "grants" / (grant.payload_digest() + ".json")
            path.parent.mkdir(mode=0o700, exist_ok=True)
            if path.exists() and path.read_text() != grant.canonical_json():
                raise ValueError("grant payload collision")
            self._replace(path, grant.canonical_json().encode())
            GrantAssociations(self.store.path).issue(grant, receipt, StoredReceiptVerifier(self.root))
        elif kind == "grant_revoke":
            if set(payload) != {"grant_digest"}:
                raise ValueError("invalid revocation")
            GrantAssociations(self.store.path).revoke(payload["grant_digest"], "owner change")
        elif kind in ("ceilings", "exceptions"):
            if set(payload) != {"content", "digest"}:
                raise ValueError("invalid policy change")
            content = base64.b64decode(payload["content"], validate=True)
            if hashlib.sha256(content).hexdigest() != payload["digest"]:
                raise ValueError("policy digest mismatch")
            value = json.loads(content)
            if kind == "ceilings":
                from .ceilings import Ceilings
                Ceilings(**value)
            elif not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError("invalid exception set")
            self._replace(self.root / "policy" / (kind + ".json"), content)
        elif kind == "policy":
            if set(payload) != {"files", "directory_digest"}:
                raise ValueError("invalid policy snapshot")
            temporary = Path(tempfile.mkdtemp(prefix="policy-", dir=self.root))
            try:
                for name, encoded in payload["files"].items():
                    path = PurePosixPath(name)
                    if (not name or path.is_absolute() or ".." in path.parts
                            or "\\" in name or str(path) != name):
                        raise ValueError("invalid policy path")
                    destination = temporary / name
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    self._replace(destination, base64.b64decode(encoded, validate=True))
                if effective_policy_digest(temporary) != payload["directory_digest"]:
                    raise ValueError("policy directory digest mismatch")
                from .ceilings import Ceilings
                from .reserved import load_reserved
                Ceilings.load(temporary)
                load_reserved(temporary)
                # Fail-closed crash gap: startup refuses an absent policy directory.
                backup = self.root / ("old-policy-" + secrets.token_hex(8))
                (self.root / "policy").rename(backup)
                self._sync_directory(self.root)
                temporary.rename(self.root / "policy")
                self._sync_directory(self.root)
                shutil.rmtree(backup)
                self._sync_directory(self.root)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        elif kind == "release":
            # The root supervisor switches the protected pointer after service-user audit.
            if set(payload) != {"release_digest"} or re.fullmatch("[0-9a-f]{64}", payload["release_digest"]) is None:
                raise ValueError("invalid release digest")
        else:
            raise ValueError("unknown administrative change")

    @staticmethod
    def _sync_directory(path):
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _replace(path, content):
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            PreparedChanges._sync_directory(path.parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class Authentication:
    def __init__(self, digest):
        self.digest = digest
        self.used = False

    def consume(self, digest):
        if self.used or self.digest != digest:
            raise ValueError("authentication is for one specific change")
        self.used = True


def prepare(kind, payload, path, register):
    request = {"nonce": secrets.token_hex(32), "kind": kind, "payload": payload}
    validate_request(request)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(_canonical(request))
    result = register(request)
    digest = change_digest(request)
    if result != {"digest": digest}:
        raise ValueError("nonce registration failed")
    return digest


INTERPRETER_RECORD = Path("/usr/local/libexec/agent-bridge-authority/interpreter")


def privileged_command(digest, request_path):
    from .service.security import validate_root_path
    record = validate_root_path(INTERPRETER_RECORD)
    interpreter = validate_root_path(Path(record.read_text().strip()), executable=True)
    return ["/usr/bin/sudo", "-k", "--", str(interpreter), "-I", "-S", "-B",
            "/usr/local/libexec/agent-bridge-authority/current/admin-entry.py",
            "_privileged_apply", digest, "--request", str(Path(request_path).absolute())]


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "apply", "_privileged_apply"))
    parser.add_argument("value", help="change kind for prepare; request digest for apply")
    parser.add_argument("--request", required=True)
    parser.add_argument("--payload", help="JSON payload file (prepare only)")
    args = parser.parse_args()
    if args.command == "prepare":
        from .service.__main__ import call
        payload = json.loads(Path(args.payload).read_text())
        print(prepare(args.value, payload, args.request,
                      lambda req: call("/var/run/agent-bridge-authority/prepare.sock", req)))
    elif args.command == "apply":
        if os.geteuid() == 0:
            raise ValueError("invoke apply from the administrator account")
        # -k ON the command forces fresh authentication even if another timestamp exists.
        # Backend independently authenticates, so calling it via cached sudo cannot bypass.
        from .service.privileged import review_request
        review_request(args.value, args.request, os.getuid())
        command = privileged_command(args.value, args.request)
        subprocess.run(["/usr/bin/sudo", "-k"], check=True, shell=False)
        try:
            result = subprocess.run(command, check=False, shell=False)
        finally:
            subprocess.run(["/usr/bin/sudo", "-k"], check=False, shell=False)
        raise SystemExit(result.returncode)
    else:
        from .service.privileged import privileged_apply
        privileged_apply(args.value, args.request)


if __name__ == "__main__":
    main()
