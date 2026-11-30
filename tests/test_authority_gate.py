"""Execution boundary acceptance tests, using temporary state and injected doubles."""

from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.authority import (
    ActionGate, ApprovalBinder, Authorization, BatchEnvelope, GrantAssociation,
    GrantAssociations, Receipt, StagedActionStore, effective_policy_digest,
    git_cas_update_ref)
from agent_bridge.authority.errors import ActionGateError, ApprovalConsumptionError
from test_authority_envelope import envelope
from test_authority_grants import Verifier, grant, request

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
DATA = {"source": b"source", "checks": b"passed", "package": b"package"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Source:
    def __init__(self, values=None):
        self.values = dict(DATA if values is None else values)
        self.reads = []

    def read(self, name):
        self.reads.append(name)
        return self.values[name]


class Execute:
    def __init__(self, raises=False):
        self.calls = 0
        self.raises = raises

    def execute(self, env, key):
        self.calls += 1
        if self.raises:
            raise TimeoutError("synthetic timeout")
        return {"written": True}


class Reconcile:
    def __init__(self, state="UNKNOWN"):
        self.state = state
        self.calls = 0

    def read_back(self, env, key):
        self.calls += 1
        return self.state, {"found": True} if self.state == "CONFIRMED" else None


_RACE_BARRIER = None


def initialize_race(barrier):
    global _RACE_BARRIER
    _RACE_BARRIER = barrier


def race_authorize(args):
    path, policy, digest, mode, key, item = args
    try:
        gate = ActionGate(path, policy)
        _RACE_BARRIER.wait(timeout=30)
        answer = gate.authorize_and_record(
            digest, mode, 7, key, Source(), NOW, receipt_id="approval",
            mode_b_request=request(evidence={"checks": sha(DATA["checks"])}),
            grants=[item] if item else ())
        return ("authorized", answer.cap_count_after) if isinstance(answer, Authorization) else (answer.outcome, None)
    except ActionGateError as exc:
        return exc.code, None


class GateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy = self.root / "policy"
        self.policy.mkdir()
        (self.policy / "rules").write_text("allow", encoding="utf-8")
        self.path = self.root / "state.sqlite3"
        self.gate = ActionGate(self.path, self.policy)
        self.store = StagedActionStore(self.path)
        self.binder = ApprovalBinder(self.path)
        self.associations = GrantAssociations(self.path)
        self.env = envelope(inputs={k: sha(DATA[k]) for k in ("source", "checks")},
                            artifacts={"package": sha(DATA["package"])},
                            effective_policy_digest=effective_policy_digest(self.policy))
        self.digest = self.store.stage(self.env, lambda job: None)
        self.req = request(evidence={"checks": sha(DATA["checks"])})

    def rows(self, table):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM " + table)]

    def sql(self, statement, args=()):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(statement, args)
            connection.commit()

    def approve(self, digest=None, receipt_id="approval"):
        self.binder.bind(Receipt(receipt_id, "yes", "opaque", digest or self.digest,
                                 NOW.isoformat()), Verifier())

    def issue(self, item):
        self.associations.issue(item, Receipt(item.id, "yes", "opaque",
                                item.payload_digest(), NOW.isoformat()), Verifier())

    def authorize(self, mode="A", **changes):
        options = dict(digest=self.digest, mode=mode, current_generation=7,
                       attempt_key="attempt", artifacts=Source(), now=NOW,
                       receipt_id="approval", mode_b_request=self.req, grants=())
        options.update(changes)
        return self.gate.authorize_and_record(**options)

    def assert_no_attempt(self):
        self.assertEqual(self.rows("attempts"), [])
        self.assertEqual(self.rows("attempt_authorizations"), [])

    def test_a11_mode_b_executes_once_and_records_evidence_and_cap(self):
        item = grant()
        self.issue(item)
        source = Source()
        auth = self.authorize("B", grants=[item], artifacts=source)
        self.assertIsInstance(auth, Authorization)
        self.assertCountEqual(source.reads, DATA)
        record = self.rows("attempt_authorizations")[0]
        self.assertEqual(record["grant_digest"], item.payload_digest())
        self.assertEqual(json.loads(record["evidence_json"]), dict(self.req.evidence))
        self.assertEqual(record["cap_count_after"], 1)
        executor, reconciler = Execute(), Reconcile()
        self.assertEqual(self.gate.run(auth, self.env, executor, reconciler).outcome, "CONFIRMED")
        self.assertEqual((executor.calls, reconciler.calls), (1, 0))
        self.assertEqual(self.rows("attempts")[0]["state"], "CONFIRMED")
        self.assertEqual(self.rows("staged_actions")[0]["state"], "CONSUMED")
        with self.assertRaises(ActionGateError):
            self.gate.run(auth, self.env, executor, reconciler)
        self.assertEqual(executor.calls, 1)

    def test_a10_no_live_grant_and_forged_association_never_authorize(self):
        item = grant()
        forged = GrantAssociation(item, NOW.isoformat(), None)
        for items in ([item], [forged], []):
            with self.subTest(items=items):
                outcome = self.authorize("B", grants=items)
                self.assertEqual((outcome.outcome, outcome.reason), ("STAGE", "no_live_grant"))
                self.assert_no_attempt()
        self.assertEqual(self.rows("grant_associations"), [])

    def test_a10_evidence_missing_and_not_in_envelope(self):
        for policy in ("stage", "refuse"):
            item = grant(id=policy, on_missing_evidence=policy)
            self.issue(item)
            for evidence, reason in (({}, "missing_evidence"),
                                     ({"checks": "f" * 64}, "evidence_not_in_envelope")):
                with self.subTest(policy=policy, reason=reason):
                    outcome = self.authorize("B", grants=[item],
                                             mode_b_request=replace(self.req, evidence=evidence))
                    self.assertEqual((outcome.outcome, outcome.reason), (policy.upper(), reason))
                    self.assert_no_attempt()
                    self.assertEqual(self.rows("staged_actions")[0]["state"], "STAGED")

    def test_a10_resource_forbidden_expired_revoked_and_cap(self):
        cases = [(dict(resource="other"), "no_live_grant"),
                 (dict(forbidden_effects=["write"]), "forbidden_effect"),
                 (dict(expires=NOW.isoformat()), "no_live_grant"),
                 (dict(caps={"max_attempts": 0}, on_missing_evidence="refuse"), "attempt_cap_reached"),
                 (dict(id="revoked"), "no_live_grant")]
        for index, (changes, reason) in enumerate(cases):
            with self.subTest(reason=reason, index=index):
                item = grant(**dict({"id": str(index)}, **changes))
                self.issue(item)
                if item.id == "revoked":
                    self.associations.revoke(item.payload_digest(), "withdrawn")
                outcome = self.authorize("B", grants=[item])
                self.assertEqual(outcome.reason, reason)
                self.assertIn(outcome.outcome, ("STAGE", "REFUSE"))
                self.assert_no_attempt()

    def test_caller_attempt_counts_are_replaced(self):
        item = grant()
        self.issue(item)
        auth = self.authorize("B", grants=[item], mode_b_request=replace(
            self.req, attempts_used={item.payload_digest(): 999}))
        self.assertEqual(auth.cap_count_after, 1)

    def test_reserved_and_dependency_stage(self):
        item = grant()
        self.issue(item)
        self.gate.reserved_patterns = ("policy/*",)
        for req in (replace(self.req, dependency_changed=True),
                    replace(self.req, changed_paths=("policy/rules",))):
            self.assertEqual(self.authorize("B", grants=[item], mode_b_request=req).outcome, "STAGE")
            self.assert_no_attempt()

    def test_a4_inputs_artifacts_policy_and_missing_content_restage(self):
        self.approve()
        original = (self.policy / "rules").read_bytes()
        for field in ("inputs", "artifacts", "effective_policy_digest", "missing"):
            with self.subTest(field=field):
                env = replace(self.env, job_id=field)
                digest = self.store.stage(env, lambda job: None)
                self.approve(digest, field)
                source = Source()
                if field == "inputs":
                    source.values["source"] = b"changed"
                elif field == "artifacts":
                    source.values["package"] = b"changed"
                elif field == "missing":
                    del source.values["checks"]
                else:
                    (self.policy / "rules").write_bytes(b"changed")
                outcome = self.authorize(digest=digest, receipt_id=field, artifacts=source)
                self.assertEqual(outcome.outcome, "RESTAGE")
                row = next(row for row in self.rows("staged_actions") if row["envelope_digest"] == digest)
                self.assertEqual(row["state"], "VOID")
                self.assertEqual(row["note"], "inputs" if field == "missing" else field)
                with self.assertRaises(ApprovalConsumptionError):
                    self.binder.consume(field, digest, "later")
                (self.policy / "rules").write_bytes(original)
                self.assert_no_attempt()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.policy), *args], stderr=subprocess.PIPE).decode().strip()

    def init_git(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
                 "commit", "-qm", "initial")

    def test_a4_tracked_and_untracked_policy_changes_in_both_modes(self):
        self.init_git()
        for mode in ("A", "B"):
            for tracked in (True, False):
                with self.subTest(mode=mode, tracked=tracked):
                    env = replace(self.env, job_id=f"{mode}-{tracked}",
                                  effective_policy_digest=effective_policy_digest(self.policy))
                    digest = self.store.stage(env, lambda job: None)
                    self.approve(digest, env.job_id)
                    changed = self.policy / ("rules" if tracked else "new")
                    changed.write_text("changed")
                    outcome = self.authorize(mode, digest=digest, receipt_id=env.job_id)
                    self.assertEqual(outcome.outcome, "RESTAGE")
                    if mode == "A":
                        with self.assertRaises(ApprovalConsumptionError):
                            self.binder.consume(env.job_id, digest, "later")
                    if tracked:
                        self.git("checkout", "--", "rules")
                    else:
                        changed.unlink()
                    self.assert_no_attempt()

    def test_batch_restage_burns_only_changed_member(self):
        sibling = replace(self.env, job_id="sibling")
        sibling_digest = self.store.stage(sibling, lambda job: None)
        batch = self.binder.record_batch(BatchEnvelope((self.digest, sibling_digest)))
        self.approve(batch)
        source = Source({**DATA, "source": b"changed"})
        self.assertEqual(self.authorize(artifacts=source).outcome, "RESTAGE")
        with self.assertRaises(ApprovalConsumptionError):
            self.binder.consume("approval", self.digest, "later")
        self.assertIsInstance(self.authorize(digest=sibling_digest), Authorization)

    def test_stale_expired_frozen_void_and_tampered_refuse_without_writes(self):
        self.approve()
        cases = [(dict(current_generation=8), "stale_generation"),
                 (dict(now=datetime(3000, 1, 1, tzinfo=timezone.utc)), "expired_envelope")]
        for changes, code in cases:
            with self.subTest(code=code), self.assertRaises(ActionGateError) as caught:
                self.authorize(**changes)
            self.assertEqual(caught.exception.code, code)
            self.assert_no_attempt()
        self.sql("INSERT INTO frozen_targets VALUES (?, 'other', 'now', 'unknown')", (self.env.target,))
        with self.assertRaises(ActionGateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "target_frozen")
        self.sql("DELETE FROM frozen_targets")
        self.sql("UPDATE staged_actions SET envelope_json=?", (self.env.canonical_json().replace('job-1', 'job-2'),))
        with self.assertRaises(ActionGateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "envelope_digest_mismatch")
        self.sql("UPDATE staged_actions SET envelope_json=?, state='VOID'", (self.env.canonical_json(),))
        with self.assertRaises(ActionGateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "invalid_state")
        self.assert_no_attempt()
        self.assertIsNone(self.rows("approvals")[0]["consumed_attempt_id"])

    def test_approval_and_attempt_roll_back_together_on_insert_failure(self):
        self.approve()
        self.sql("CREATE TRIGGER fail_insert BEFORE INSERT ON attempts BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        with self.assertRaises(ActionGateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "storage_error")
        self.assertIsNone(self.rows("approvals")[0]["consumed_attempt_id"])
        self.assert_no_attempt()

    def test_t6_unknown_freezes_and_resume_confirms_original_only(self):
        self.approve()
        auth = self.authorize()
        executor, reconciler = Execute(raises=True), Reconcile()
        self.assertEqual(self.gate.run(auth, self.env, executor, reconciler).outcome, "UNKNOWN")
        self.assertEqual(executor.calls, 1)
        self.assertEqual(self.rows("attempts")[0]["state"], "UNKNOWN")
        self.assertEqual(len(self.rows("incidents")), 1)
        self.assertEqual(self.rows("frozen_targets")[0]["target"], self.env.target)
        later = replace(self.env, job_id="later")
        digest = self.store.stage(later, lambda job: None)
        self.approve(digest, "later")
        with self.assertRaises(ActionGateError) as caught:
            self.authorize(digest=digest, receipt_id="later", attempt_key="later")
        self.assertEqual(caught.exception.code, "target_frozen")
        self.sql("INSERT INTO frozen_targets VALUES ('unrelated', 'other', 'now', 'unknown')")
        reconciler.state = "CONFIRMED"
        self.assertEqual(self.gate.resume(auth.attempt_key, self.env, reconciler).outcome, "CONFIRMED")
        self.assertEqual(executor.calls, 1)
        self.assertEqual(self.rows("attempts")[0]["state"], "CONFIRMED")
        self.assertEqual(self.rows("frozen_targets")[0]["target"], "unrelated")
        self.assertEqual(len(self.rows("incidents")), 1)

    def test_exception_with_confirmed_readback_consumes(self):
        self.approve()
        auth = self.authorize()
        executor = Execute(raises=True)
        self.assertEqual(self.gate.run(auth, self.env, executor, Reconcile("CONFIRMED")).outcome, "CONFIRMED")
        self.assertEqual(executor.calls, 1)
        self.assertEqual(self.rows("staged_actions")[0]["state"], "CONSUMED")
        self.assertEqual(self.rows("incidents"), [])

    def test_resume_intent_never_executes_and_duplicate_attempts_refused(self):
        self.approve()
        auth = self.authorize()
        for changes in ({}, {"attempt_key": "other"}):
            with self.assertRaises(ActionGateError) as caught:
                self.authorize(**changes)
            self.assertEqual(caught.exception.code, "attempt_exists")
        other = replace(self.env, job_id="other")
        digest = self.store.stage(other, lambda job: None)
        self.approve(digest, "other")
        with self.assertRaises(ActionGateError):
            self.authorize(digest=digest, receipt_id="other")
        self.assertIsNone(next(row for row in self.rows("approvals") if row["receipt_id"] == "other")["consumed_attempt_id"])
        self.gate.resume(auth.attempt_key, self.env, Reconcile())
        executor = Execute()
        with self.assertRaises(ActionGateError):
            self.gate.run(auth, self.env, executor, Reconcile())
        self.assertEqual(executor.calls, 0)

    def test_interrupted_execution_requires_reconciliation_after_reopen(self):
        class Interrupted(BaseException):
            pass

        class InterruptingExecutor:
            def execute(self, env, key):
                raise Interrupted()

        self.approve()
        auth = self.authorize()
        with self.assertRaises(Interrupted):
            self.gate.run(auth, self.env, InterruptingExecutor(), Reconcile())
        self.assertEqual(self.rows("attempts")[0]["state"], "INTENT")
        reopened = ActionGate(self.path, self.policy)
        executor = Execute()
        with self.assertRaises(ActionGateError) as caught:
            reopened.run(auth, self.env, executor, Reconcile())
        self.assertEqual(caught.exception.code, "execution_already_started")
        self.assertEqual(executor.calls, 0)
        self.assertEqual(reopened.resume(auth.attempt_key, self.env,
                                        Reconcile("CONFIRMED")).outcome, "CONFIRMED")

    def test_run_validates_durable_authorization_and_envelope(self):
        self.approve()
        auth = self.authorize()
        executor = Execute()
        for forged, env in ((replace(auth, attempt_id="forged"), self.env),
                            (auth, replace(self.env, target="other"))):
            with self.assertRaises(ActionGateError):
                self.gate.run(forged, env, executor, Reconcile())
        self.assertEqual(executor.calls, 0)

    def test_git_cas_update_ref(self):
        self.init_git()
        first = self.git("rev-parse", "HEAD")
        self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
                 "commit", "--allow-empty", "-qm", "second")
        second = self.git("rev-parse", "HEAD")
        ref = "refs/heads/cas"
        self.git("update-ref", ref, first)
        git_cas_update_ref(self.policy, ref, first, second)
        self.assertEqual(self.git("rev-parse", ref), second)
        with self.assertRaises(ActionGateError) as caught:
            git_cas_update_ref(self.policy, ref, first, first)
        self.assertEqual(caught.exception.code, "git_cas_refused")
        self.assertEqual(self.git("rev-parse", ref), second)

    def test_a5_repeated_process_race_single_approval_winner(self):
        context = multiprocessing.get_context("spawn")
        for repeat in range(3):
            env = replace(self.env, job_id=f"race-{repeat}")
            digest = self.store.stage(env, lambda job: None)
            receipt = f"receipt-{repeat}"
            self.approve(digest, receipt)
            # Each worker uses the same receipt ID in its independent database.
            # Move this iteration's binding to the fixed worker receipt name.
            self.sql("UPDATE approvals SET receipt_id='approval' WHERE receipt_id=?", (receipt,))
            args = [(str(self.path), str(self.policy), digest, "A", f"{repeat}-{i}", None) for i in range(5)]
            with ProcessPoolExecutor(max_workers=5, mp_context=context,
                                     initializer=initialize_race,
                                     initargs=(context.Barrier(5),)) as pool:
                results = list(pool.map(race_authorize, args))
            self.assertEqual(sum(status == "authorized" for status, _ in results), 1, results)
            self.sql("UPDATE approvals SET receipt_id=? WHERE receipt_id='approval'", (receipt,))
        self.assertEqual(len(self.rows("attempts")), 3)

    def test_repeated_process_race_cap_two_five_envelopes(self):
        context = multiprocessing.get_context("spawn")
        for repeat in range(3):
            item = grant(id=f"cap-{repeat}", on_missing_evidence="refuse")
            self.issue(item)
            args = []
            for index in range(5):
                env = replace(self.env, job_id=f"cap-{repeat}-{index}")
                digest = self.store.stage(env, lambda job: None)
                args.append((str(self.path), str(self.policy), digest, "B", env.job_id, item))
            # Grants contain immutable mapping proxies: pass canonical bytes across spawn.
            wire = [(a[:-1], item.canonical_json()) for a in args]
            with ProcessPoolExecutor(max_workers=5, mp_context=context,
                                     initializer=initialize_race,
                                     initargs=(context.Barrier(5),)) as pool:
                results = list(pool.map(race_grant_bytes, wire))
            counts = sorted(count for status, count in results if status == "authorized")
            self.assertEqual(counts, [1, 2], results)
            self.assertEqual(sum(status == "REFUSE" for status, _ in results), 3)


def race_grant_bytes(wire):
    from agent_bridge.authority import parse_grant
    args, raw = wire
    return race_authorize((*args, parse_grant(raw.encode())))


if __name__ == "__main__":
    unittest.main()
