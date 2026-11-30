"""Standing-grant schema, receipt associations and pure deny-wins evaluation."""

from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.authority import (  # noqa: E402
    ApprovalBinder, EvaluationRequest, GrantAssociations, Receipt,
    StagedActionStore, evaluate_mode_b, is_reserved, load_reserved, parse_grant)
from agent_bridge.authority.errors import (  # noqa: E402
    GrantAssociationError, GrantRevocationError, GrantSchemaError, ReservedListError)
from test_authority_envelope import envelope  # noqa: E402


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def payload(**changes):
    value = dict(id="release-grant", issuer="owner-label",
                 action="merge_and_release_internal", resource="internal/release",
                 allowed_effects=["publish", "write"], forbidden_effects=[],
                 requires=["checks"], caps={"max_attempts": 2},
                 expires="2999-01-01T00:00:00Z", on_missing_evidence="stage")
    value.update(changes)
    return value


def grant(**changes):
    return parse_grant(json.dumps(payload(**changes)).encode("utf-8"))


def request(**changes):
    values = dict(classified_effects={"write"}, changed_paths=["src/module.py"],
                  dependency_changed=False, evidence={"checks": "2" * 64},
                  attempts_used={})
    values.update(changes)
    return EvaluationRequest(**values)


class Verifier:
    def __init__(self, result=True):
        self.result = result

    def verify_origin(self, receipt):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class GrantSchemaTests(unittest.TestCase):
    def test_a12_formatting_keeps_canonical_digest(self):
        value = payload(issuer="label-é")
        compact = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        formatted = json.dumps(dict(reversed(list(value.items()))), indent=4).encode()
        self.assertEqual(parse_grant(compact).payload_digest(),
                         hashlib.sha256(compact).hexdigest())
        self.assertEqual(parse_grant(compact).payload_digest(),
                         parse_grant(formatted).payload_digest())

    def test_every_field_required_and_closed(self):
        for name in payload():
            value = payload()
            del value[name]
            with self.subTest(missing=name), self.assertRaises(GrantSchemaError):
                parse_grant(json.dumps(value).encode())
        for name in ("receipt_id", "receipt", "other"):
            with self.subTest(extra=name), self.assertRaises(GrantSchemaError):
                parse_grant(json.dumps(payload(**{name: "untrusted"})).encode())

    def test_wrong_types_for_every_field(self):
        cases = dict(id=[None, 1], issuer=[None, True], action=[None, 1, "unknown"],
                     resource=[{}, 1], allowed_effects=[None, {}, "write", [1]],
                     forbidden_effects=[None, False, [None]], requires=["checks", [1]],
                     caps=[None, [], {}, {"max_attempts": True}, {"max_attempts": -1},
                           {"max_attempts": 1.0}, {"max_attempts": "1"},
                           {"max_attempts": 1, "other": 1}],
                     expires=[None, 1, "2026-01-01", "2026-01-01T00:00:00+01:00",
                              "2026-02-30T00:00:00Z"],
                     on_missing_evidence=[None, True, [], "allow"])
        self.assertEqual(set(cases), set(payload()))
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(GrantSchemaError):
                    parse_grant(json.dumps(payload(**{name: value})).encode())

    def test_sorted_string_lists_required(self):
        for name in ("allowed_effects", "forbidden_effects", "requires"):
            with self.subTest(name=name), self.assertRaises(GrantSchemaError):
                grant(**{name: ["z", "a"]})

    def test_invalid_json_encoding_and_duplicate_keys_at_any_depth(self):
        raw = json.dumps(payload())
        cases = [b"\xff", b"{", b"[]", b"null", raw,
                 raw.replace('"id":', '"id":"duplicate","id":').encode(),
                 raw.replace('"max_attempts": 2',
                             '"max_attempts": 1,"max_attempts": 2').encode(),
                 json.dumps(payload(issuer="\ud800")).encode()]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(GrantSchemaError):
                parse_grant(value)

    def test_grant_copies_and_freezes_nested_values(self):
        original = grant()
        with self.assertRaises(FrozenInstanceError):
            original.issuer = "another"
        with self.assertRaises(TypeError):
            original.caps["max_attempts"] = 5
        effects = ["write"]
        caps = {"max_attempts": 1}
        copied = replace(original, allowed_effects=effects, caps=caps)
        digest = copied.payload_digest()
        effects.append("z")
        caps["max_attempts"] = 9
        self.assertEqual(copied.payload_digest(), digest)


class AssociationFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "authority.sqlite3"
        self.associations = GrantAssociations(self.path)

    def receipt(self, item, **changes):
        return replace(Receipt("receipt-1", "yes", "opaque", item.payload_digest(),
                               "2026-01-01T00:00:00Z"), **changes)

    def issue(self, item, receipt_id="receipt-1"):
        self.associations.issue(item, self.receipt(item, receipt_id=receipt_id), Verifier())

    def snapshot(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return {table: connection.execute(f"SELECT * FROM {table}").fetchall()
                    for table in ("grant_associations", "approvals", "approval_batches",
                                  "approval_uses", "staged_actions", "attempts")}

    def refused(self, error, operation, *args):
        before = self.snapshot()
        with self.assertRaises(error) as caught:
            operation(*args)
        self.assertEqual(caught.exception.code, error.code)
        self.assertEqual(self.snapshot(), before)

    def evaluate(self, items, req=None, env=None, patterns=()):
        return evaluate_mode_b(env or envelope(), req or request(),
                               self.associations.snapshot(items), NOW, patterns)


class AssociationTests(AssociationFixture, unittest.TestCase):
    def test_a12_every_changed_value_loses_association(self):
        original = grant()
        self.assertFalse(self.associations.is_live(original, NOW))
        self.issue(original)
        self.assertTrue(GrantAssociations(self.path).is_live(original, NOW))
        changes = dict(id="another", issuer="another-label", action="test_external_write",
                       resource="other/target", allowed_effects=["write"],
                       forbidden_effects=["publish"], requires=[], caps={"max_attempts": 3},
                       expires="2998-01-01T00:00:00Z", on_missing_evidence="refuse")
        self.assertEqual(set(changes), set(payload()))
        for name, value in changes.items():
            with self.subTest(name=name):
                changed = grant(**{name: value})
                self.assertNotEqual(original.payload_digest(), changed.payload_digest())
                self.assertFalse(self.associations.is_live(changed, NOW))
        formatted = json.dumps(dict(reversed(list(payload().items()))), indent=3).encode()
        self.assertTrue(self.associations.is_live(parse_grant(formatted), NOW))

    def test_unverified_raising_and_non_true_verifiers_write_nothing(self):
        item = grant()
        for result in (False, None, 1, "true", RuntimeError("unavailable")):
            with self.subTest(result=result):
                self.refused(GrantAssociationError, self.associations.issue,
                             item, self.receipt(item), Verifier(result))

    def test_ambiguous_mismatched_and_malformed_receipts_write_nothing(self):
        item = grant()
        for changes in ({"typed_text": "yes?"}, {"typed_text": "yes but wait"},
                        {"typed_text": "no"}, {"named_digest": "f" * 64},
                        {"receipt_id": ""}, {"receipt_id": None}):
            with self.subTest(changes=changes):
                self.refused(GrantAssociationError, self.associations.issue,
                             item, self.receipt(item, **changes), Verifier())
        self.refused(GrantAssociationError, self.associations.issue, item, None, Verifier())

    def test_duplicate_digest_or_receipt_cannot_be_reissued(self):
        item = grant()
        self.issue(item)
        self.refused(GrantAssociationError, self.associations.issue, item,
                     self.receipt(item, receipt_id="new-receipt"), Verifier())
        other = grant(id="another")
        self.refused(GrantAssociationError, self.associations.issue, other,
                     self.receipt(other), Verifier())

    def test_approval_receipt_cannot_issue_grant_even_after_consumption(self):
        digest = StagedActionStore(self.path).stage(envelope(), lambda job_id: None)
        binder = ApprovalBinder(self.path)
        item = grant()
        binder.bind(self.receipt(item, named_digest=digest), Verifier())
        for consumed in (False, True):
            if consumed:
                binder.consume("receipt-1", digest, "attempt-1")
            self.refused(GrantAssociationError, self.associations.issue,
                         item, self.receipt(item), Verifier())

    def test_revocation_is_terminal_and_never_authorizes(self):
        item = grant()
        self.issue(item)
        self.associations.revoke(item.payload_digest(), "withdrawn")
        self.assertFalse(self.associations.is_live(item, NOW))
        self.refused(GrantRevocationError, self.associations.revoke,
                     item.payload_digest(), "again")
        self.refused(GrantRevocationError, self.associations.revoke, "f" * 64, "unknown")
        self.refused(GrantAssociationError, self.associations.issue, item,
                     self.receipt(item, receipt_id="new-receipt"), Verifier())
        other = grant(id="another")
        self.refused(GrantAssociationError, self.associations.issue,
                     other, self.receipt(other), Verifier())
        self.assertEqual(self.evaluate([item]).reason, "no_live_grant")

    def test_expiry_is_strict_and_never_authorizes(self):
        item = grant(expires="2026-01-01T00:00:00Z")
        self.issue(item)
        self.assertFalse(self.associations.is_live(item, NOW))
        self.assertTrue(self.associations.is_live(item, NOW.replace(year=2025)))
        self.assertEqual(self.evaluate([item]).reason, "no_live_grant")

class EvaluationTests(AssociationFixture, unittest.TestCase):
    def test_authorize_returns_grant_and_only_required_evidence(self):
        item = grant(requires=["checks", "package"])
        self.issue(item)
        req = request(evidence={"checks": "2" * 64, "package": "3" * 64,
                                "unused": "a" * 64})
        before = self.snapshot()
        decision = self.evaluate([item], req)
        self.assertEqual((decision.outcome, decision.reason), ("AUTHORIZE", "grant_authorized"))
        self.assertEqual(decision.grant_digest, item.payload_digest())
        self.assertEqual(decision.evidence_digests, {"checks": "2" * 64, "package": "3" * 64})
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(TypeError):
            decision.evidence_digests["checks"] = "f" * 64

    def test_a8_reserved_and_dependency_changes_always_stage(self):
        item = grant()
        self.issue(item)
        for req, reason in ((request(changed_paths=["policy/grants.json"]), "reserved_path"),
                            (request(dependency_changed=True), "dependency_change"),
                            (request(changed_paths=["policy/grants.json"],
                                     dependency_changed=True), "reserved_path")):
            decision = self.evaluate([item], req, patterns=["policy/*"])
            self.assertEqual((decision.outcome, decision.reason), ("STAGE", reason))

    def test_a9_deny_wins_across_all_matching_grants(self):
        allow, deny = grant(), grant(id="deny", forbidden_effects=["write"],
                                     allowed_effects=[], caps={"max_attempts": 0})
        self.issue(allow, "allow")
        self.issue(deny, "deny")
        for items in ([allow, deny], [deny, allow]):
            decision = self.evaluate(items)
            self.assertEqual((decision.outcome, decision.reason), ("STAGE", "forbidden_effect"))

    def test_unselected_deny_does_not_override(self):
        allow = grant()
        self.issue(allow, "allow")
        for index, changes in enumerate((dict(resource="other"), dict(action="test_external_write"),
                                         dict(expires="2026-01-01T00:00:00Z"))):
            deny = grant(id=str(index), forbidden_effects=["write"], **changes)
            self.issue(deny, str(index))
            self.assertEqual(self.evaluate([allow, deny]).outcome, "AUTHORIZE")

    def test_grants_never_combine_effects(self):
        first = grant(allowed_effects=["publish"])
        second = grant(id="other", allowed_effects=["write"])
        self.issue(first, "first")
        self.issue(second, "second")
        decision = self.evaluate([first, second], request(classified_effects={"publish", "write"}))
        self.assertEqual(decision.reason, "effect_not_allowed")
        self.assertNotEqual(decision.outcome, "AUTHORIZE")

    def test_all_failures_follow_grant_policy(self):
        for policy in ("stage", "refuse"):
            item = grant(on_missing_evidence=policy)
            self.issue(item, policy)
            cases = [(request(evidence={}), "missing_evidence"),
                     (request(evidence={"checks": "not-hex"}), "invalid_evidence"),
                     (request(evidence={"checks": "f" * 64}), "evidence_not_in_envelope"),
                     (request(evidence={"checks": None}), "missing_evidence"),
                     (request(classified_effects={"delete"}), "effect_not_allowed"),
                     (request(attempts_used={item.payload_digest(): 2}), "attempt_cap_reached"),
                     (request(attempts_used={item.payload_digest(): -1}), "invalid_attempts_used")]
            for req, reason in cases:
                with self.subTest(policy=policy, reason=reason):
                    decision = self.evaluate([item], req)
                    self.assertEqual((decision.outcome, decision.reason), (policy.upper(), reason))
                    self.assertIsNone(decision.grant_digest)
                    self.assertIsNone(decision.evidence_digests)

    def test_action_and_resource_mismatch_or_unissued_stage(self):
        for changes in (dict(resource="other"), dict(action="test_external_write")):
            item = grant(on_missing_evidence="refuse", **changes)
            self.issue(item, item.payload_digest())
            decision = self.evaluate([item])
            self.assertEqual((decision.outcome, decision.reason), ("STAGE", "no_live_grant"))
        self.assertEqual(self.evaluate([grant()]).reason, "no_live_grant")

    def test_digest_order_selects_first_success_or_first_failure(self):
        first, second = sorted([grant(id="one", on_missing_evidence="refuse"),
                                grant(id="two", on_missing_evidence="stage")],
                               key=lambda item: item.payload_digest())
        self.issue(first, "first")
        self.issue(second, "second")
        for items in ([first, second], [second, first]):
            self.assertEqual(self.evaluate(items).grant_digest, first.payload_digest())
            decision = self.evaluate(items, request(evidence={}))
            self.assertEqual(decision.outcome, first.on_missing_evidence.upper())
            self.assertEqual(decision.reason, "missing_evidence")

    def test_later_independent_success_can_authorize(self):
        items = sorted([grant(id="one"), grant(id="two")], key=lambda item: item.payload_digest())
        for index, item in enumerate(items):
            self.issue(item, str(index))
        decision = self.evaluate(items, request(attempts_used={items[0].payload_digest(): 2}))
        self.assertEqual(decision.grant_digest, items[1].payload_digest())

    def test_zero_cap_and_empty_requirements(self):
        item = grant(requires=[], caps={"max_attempts": 0})
        self.issue(item)
        self.assertEqual(self.evaluate([item]).reason, "attempt_cap_reached")

    def test_t10_invalid_path_refused_even_after_reserved_path(self):
        for path in ("../x", "/etc/x", "src/../x"):
            with self.subTest(path=path), self.assertRaises(ReservedListError):
                self.evaluate([], request(changed_paths=["policy/a", path]), patterns=["policy/*"])


class ReservedTests(unittest.TestCase):
    def test_list_comments_and_explicit_self_reservation(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reserved-paths.txt"
            path.write_text("# comment\nreserved-paths.txt\npolicy/* # comment\n", encoding="utf-8")
            patterns = load_reserved(temporary)
            self.assertEqual(patterns, ("reserved-paths.txt", "policy/*"))
            self.assertTrue(is_reserved("reserved-paths.txt", patterns))
            self.assertTrue(is_reserved("policy/grants.json", patterns))
            self.assertFalse(is_reserved("src/ordinary.py", patterns))
            self.assertFalse(is_reserved("Policy/grants.json", patterns))

    def test_t10_missing_self_entry_refused_including_wildcard(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reserved-paths.txt"
            for content in ("policy/*\n", "*\n", "# empty\n"):
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(ReservedListError):
                    load_reserved(temporary)

    def test_missing_or_non_utf8_list_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ReservedListError):
                load_reserved(temporary)
            (Path(temporary) / "reserved-paths.txt").write_bytes(b"\xff")
            with self.assertRaises(ReservedListError):
                load_reserved(temporary)

    def test_invalid_paths_refused_without_patterns(self):
        for path in ("../x", "/etc/x", "a/../x", "x\\y", "", None):
            with self.subTest(path=path), self.assertRaises(ReservedListError):
                is_reserved(path, ())


if __name__ == "__main__":
    unittest.main()
