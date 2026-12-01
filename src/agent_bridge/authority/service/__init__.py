"""Closed action-only API. Administrative application is a separate executable."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import base64
try:
    import fcntl
except ImportError:  # Installed service is macOS-only.
    fcntl = None
import json
from pathlib import Path
from types import MappingProxyType

from ..action_gate import ActionGate, Authorization, Outcome
from ..approvals import ApprovalBinder
from ..ceilings import Ceilings, SpendLedger
from ..envelope import ActionEnvelope
from ..evaluator import EvaluationRequest
from ..grants import parse_grant
from ..receipts import Receipt
from ..reserved import load_reserved
from ..store import StagedActionStore


@contextmanager
def service_lock(root):
    # Also taken by the independent admin executable; serialize policy swaps.
    if fcntl is None:
        raise PermissionError("service requires POSIX file locking")
    with (Path(root) / "change.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class StoredReceiptVerifier:
    """Exact trusted-origin records populated by an owner-controlled receipt source.

    Empty or absent records refuse all receipts. A claimed stamp is never trust.
    """
    def __init__(self, root, *, owner_attestation=None):
        self.path = Path(root) / "credentials" / "receipts.json"
        # Only the privileged supervisor supplies this exact receipt, after
        # terminal review and fresh PAM. Socket callers never supply attestations.
        self.owner_attestation = owner_attestation

    def verify_origin(self, receipt):
        try:
            if self.owner_attestation is not None:
                return asdict(receipt) == asdict(self.owner_attestation)
            records = json.loads(self.path.read_text())
            return records.get(receipt.receipt_id) == asdict(receipt)
        except (OSError, ValueError, TypeError):
            return False


class Snapshot:
    def __init__(self, contents):
        self.contents = MappingProxyType({key: base64.b64decode(value, validate=True)
                                          for key, value in contents.items()})

    def read(self, name):
        return self.contents[name]


class AuthorityService:
    # Names map only to local, narrowly scoped handlers. No getattr dispatch.
    DISPATCH = MappingProxyType({
        "submit_proposal": "submit_proposal", "status": "status",
        "envelope": "envelope", "staged_list": "staged_list",
        "submit_approval_receipt": "submit_approval_receipt",
        "gate_authorize": "gate_authorize", "gate_run": "gate_run",
        "gate_resume": "gate_resume",
    })

    def __init__(self, root, verifier=None, executor=None, reconciler=None):
        self.root = Path(root)
        self.path = self.root / "authority.sqlite3"
        self.policy = self.root / "policy"
        self.store = StagedActionStore(self.path)
        self.binder = ApprovalBinder(self.path)
        self.ledger = SpendLedger(self.path)
        self.gate = ActionGate(self.path, self.policy, load_reserved(self.policy))
        self.verifier = verifier or StoredReceiptVerifier(root)
        self.executor, self.reconciler = executor, reconciler
        with self.store._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS request_audit (id INTEGER PRIMARY KEY, uid INTEGER, gid INTEGER, operation TEXT, at TEXT)")

    def dispatch(self, request, peer):
        with service_lock(self.root):
            operation = request.get("operation")
            with self.store._write() as db:
                db.execute("INSERT INTO request_audit(uid,gid,operation,at) VALUES (?,?,?,?)",
                           (*peer, str(operation)[:100], datetime.now(timezone.utc).isoformat()))
            handler = self.DISPATCH.get(operation)
            if handler is None or set(request) != {"operation", "arguments"}:
                raise ValueError("unknown operation or invalid request")
            # Bound methods come only from the immutable allowlist.
            return getattr(self, handler)(**request["arguments"])

    def submit_proposal(self, envelope):
        value = ActionEnvelope(**envelope)
        return {"digest": self.store.stage(value, lambda job: None)}

    def _row(self, digest):
        db = self.store._connect()
        try:
            return dict(self.store._action(db, digest))
        finally:
            db.close()

    def status(self, digest):
        row = self._row(digest)
        db = self.store._connect()
        try:
            waiting = db.execute("SELECT reason FROM waiting_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            attempt = db.execute("SELECT attempt_key,state,mode FROM attempts WHERE envelope_digest=?", (digest,)).fetchone()
            return {"state": "WAITING" if waiting else row["state"],
                    "reason": waiting[0] if waiting else row["note"],
                    "attempt": dict(attempt) if attempt else None}
        finally:
            db.close()

    def envelope(self, digest):
        return json.loads(self._row(digest)["envelope_json"])

    def staged_list(self):
        db = self.store._connect()
        try:
            return [row[0] for row in db.execute("SELECT envelope_digest FROM staged_actions WHERE state='STAGED' ORDER BY envelope_digest")]
        finally:
            db.close()

    def submit_approval_receipt(self, receipt):
        db = self.store._connect()
        try:
            if db.execute("SELECT 1 FROM grant_associations WHERE receipt_id=?",
                          (receipt.get("receipt_id"),)).fetchone():
                raise ValueError("receipt already associated")
        finally:
            db.close()
        self.binder.bind(Receipt(**receipt), self.verifier)
        return {"linked": True}

    def gate_authorize(self, digest, mode, current_generation, attempt_key,
                       contents, reservation_microusd, wall_seconds,
                       receipt_id=None, evaluation=None):
        req = None
        if evaluation is not None:
            # A client cannot inject scan results or attempt counts.
            if set(evaluation) != {"classified_effects", "changed_paths", "dependency_changed", "evidence"}:
                raise ValueError("invalid evaluation fields")
            req = EvaluationRequest(**evaluation, attempts_used={})
        grants = [parse_grant(path.read_bytes()) for path in sorted((self.policy / "grants").glob("*.json"))]
        self.gate.reserved_patterns = load_reserved(self.policy)
        outcome = self.gate.authorize_and_record(
            digest, mode, current_generation, attempt_key, Snapshot(contents),
            datetime.now(timezone.utc), receipt_id, req, grants,
            spend_reservation=(self.ledger, reservation_microusd, wall_seconds, Ceilings.load(self.policy)))
        return asdict(outcome)

    def _authorization(self, key):
        db = self.store._connect()
        try:
            row = db.execute("SELECT a.*,t.attempt_key,t.envelope_digest FROM attempt_authorizations a JOIN attempts t USING(attempt_id) WHERE t.attempt_key=?", (key,)).fetchone()
            if row is None:
                raise ValueError("unknown attempt")
            auth = Authorization(*(row[name] for name in Authorization.__dataclass_fields__))
            return auth, ActionEnvelope(**self.envelope(row["envelope_digest"]))
        finally:
            db.close()

    def gate_run(self, attempt_key):
        # Workers and production adapters are step 5. No client-supplied executor.
        if self.executor is None or self.reconciler is None:
            raise ValueError("execution adapter unavailable")
        auth, env = self._authorization(attempt_key)
        db = self.store._connect()
        try:
            budget = db.execute("SELECT reserved,seconds FROM spend WHERE attempt_key=?", (attempt_key,)).fetchone()
        finally:
            db.close()
        if budget is None:
            raise ValueError("missing spend reservation")
        class BudgetedExecutor:
            def execute(inner, envelope, key):
                return self.executor.execute_with_limits(envelope, key, budget[0], budget[1])
        outcome = self.gate.run(auth, env, BudgetedExecutor(), self.reconciler)
        self._usage(auth.attempt_key, outcome)
        return asdict(outcome)

    def gate_resume(self, attempt_key):
        if self.reconciler is None:
            raise ValueError("reconciliation adapter unavailable")
        auth, env = self._authorization(attempt_key)
        db = self.store._connect()
        try:
            state = db.execute("SELECT state FROM attempts WHERE attempt_key=?", (attempt_key,)).fetchone()[0]
        finally:
            db.close()
        # A transient provider-usage read failure may follow confirmed execution.
        # Retry usage read-back on that same attempt, without executing again.
        outcome = (Outcome("CONFIRMED", "execution_confirmed") if state == "CONFIRMED"
                   else self.gate.resume(attempt_key, env, self.reconciler))
        self._usage(attempt_key, outcome)
        return asdict(outcome)

    def _usage(self, key, outcome):
        if outcome.outcome == "CONFIRMED":
            # Provider adapter owns usage read-back. Unknown usage retains the reservation.
            usage, elapsed = self.reconciler.provider_usage(key)
            self.ledger.reconcile(key, usage, elapsed)
