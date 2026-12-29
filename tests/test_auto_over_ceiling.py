"""Automatic routing when the requesting client's capacity is refused."""
import json
import os
import subprocess
from datetime import datetime, timezone
from unittest import mock

from test_automatic_gate import AutoCase
from agent_bridge.capacity_router import RoutingError, StageRouter
from agent_bridge.orchestration import autodecide, delegation, gate, mcp
from agent_bridge.orchestration.capacity_feed import FEED_SOURCE
from agent_bridge.orchestration.execution_queue import ExecutionQueue, reserve_nothing
import building_host  # noqa: E402

setUpModule = building_host.available


class OverCeiling(AutoCase):
    def policy(self, client="claude"):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient",
                          "allowed_routes": ["claude", "codex"]}}, prefer=[client])

    def refuse(self, client="claude"):
        self.observe(client, False, source=FEED_SOURCE)
        return next(r for r in StageRouter(str(self.db)).capacity_rows() if r["route"] == client)

    def events(self):
        return [json.loads(line) for line in (self.state / "routing" / gate.EVENT_LEDGER).read_text().splitlines()]

    def assert_refusal_event(self, event):
        self.assertEqual(set(event), {"at", "client", "tool", "permission", "code", "repos",
                                      "failure_code", "refusal_source", "fresh_until", "lift_known",
                                      "peer_state", "refused_route", "attempts", "elapsed_ms", "repo_count"})
        self.assertEqual(event["failure_code"], "own_route_refused")
        self.assertIn(event["refusal_source"], ("quota_over_ceiling", "other"))
        self.assertIn(event["peer_state"], ("not_allowed", "not_fresh", "other"))
        self.assertIn(event["lift_known"], (0, 1))
        for key in ("attempts", "elapsed_ms", "repo_count"):
            self.assertIsInstance(event[key], int)
        self.assertTrue(event["fresh_until"] is None or isinstance(event["fresh_until"], (int, float)))

    def no_stages(self):
        states = StageRouter(str(self.db)).report()["states"]
        self.assertEqual(sum(states.values()), 0)

    def test_claude_refused_routes_to_codex(self):
        self.policy()
        self.refuse()
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["owner_route"], "codex")
        self.assertEqual(receipt["code"], "routed_peer_client_over_ceiling")
        self.assertEqual(StageRouter(str(self.db)).report()["states"].get("blocked", 0), 0)

    def test_on_windows_a_handoff_an_earlier_version_made_is_not_renewed(self):
        """Building is refused there, so the earlier handoff has nobody to do it."""
        self.policy()
        self.refuse()
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["code"], "routed_peer_client_over_ceiling")

        def decide():
            return autodecide.ensure_decision(client="claude", repo=str(self.repo), state_root=str(self.state),
                                              capacity_db=str(self.db))

        def edit():
            # The hook itself runs in another process, which would not see the patched platform.
            return gate.judge("claude", "Edit", {"file_path": str(self.repo / "a")}, str(self.repo),
                              state_root=str(self.state), capacity_db=str(self.db),
                              decide=lambda repo, task_type, **options: decide())

        self.assertEqual(decide().receipt["owner_route"], "codex")
        self.assertEqual(edit().code, "routed_elsewhere")
        with mock.patch.object(delegation, "is_windows", return_value=True):
            # Claude's own limit is what stops it now, as it would without the bridge's handoff.
            self.assertEqual(edit().code, "gate_own_route_refused")
            with self.assertRaises(autodecide.OwnRouteRefused):
                decide()
            self.observe("claude")
            self.assertEqual(edit().permission, "allow")
            self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")

    def test_codex_refused_routes_to_claude(self):
        self.policy("codex")
        self.refuse("codex")
        self.observe("claude")
        self.assertDenied(self.hook("codex", self.repo), "routed_elsewhere")
        self.assertEqual(self.receipt_for(self.repo)["code"], "routed_peer_client_over_ceiling")
        self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")

    def test_no_peer_refuses_repeatedly_without_stages(self):
        self.policy()
        row = self.refuse()
        for _ in range(3):
            reason = self.assertDenied(self.hook("claude", self.repo), "gate_own_route_refused")
            self.assertIn(datetime.fromtimestamp(row["fresh_until"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"), reason)
            self.no_stages()
        self.assertEqual(len(self.events()), 3)
        allowed = {"at", "client", "tool", "permission", "code", "repos", "failure_code",
                   "refusal_source", "fresh_until", "lift_known", "peer_state", "refused_route", "attempts", "elapsed_ms", "repo_count"}
        for event in self.events():
            self.assert_refusal_event(event)
            self.assertEqual(set(event), allowed)
            self.assertIn(event["lift_known"], (0, 1))
            self.assertIn(event["peer_state"], ("not_allowed", "not_fresh", "other"))
            self.assertEqual(event["attempts"], 1)
            self.assertEqual(event["refusal_source"], "quota_over_ceiling")
            self.assertEqual(event["failure_code"], "own_route_refused")
            self.assertEqual(event["fresh_until"], int(row["fresh_until"]))

    def test_unclassified_refuses_even_with_peer(self):
        self.write_policy({})
        self.refuse()
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "gate_own_route_refused")
        self.no_stages()
        self.assertEqual(len(self.events()), 1)
        self.assert_refusal_event(self.events()[0])
        self.assertEqual(self.events()[-1]["peer_state"], "not_allowed")
        self.assertEqual(self.events()[-1]["refusal_source"], "quota_over_ceiling")

    def test_client_derived_opt_in_does_not_use_new_override(self):
        self.write_policy({str(self.repo): {"classification": "client_derived",
                          "allowed_routes": ["claude", "codex"]}},
                          prefer=["claude"], client_derived_routes=["execution"])
        self.refuse()
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "gate_own_route_refused")
        self.no_stages()

    def test_held_stage_continues(self):
        self.policy()
        self.assertAllowed(self.hook("claude", self.repo))
        self.refuse()
        self.assertAllowed(self.hook("claude", self.repo))
        self.assertEqual(StageRouter(str(self.db)).report()["states"].get("owned"), 1)

    def test_held_stage_continues_when_peer_is_fresh(self):
        self.policy()
        self.assertAllowed(self.hook("claude", self.repo))
        self.refuse()
        self.observe("codex")
        self.assertAllowed(self.hook("claude", self.repo))
        self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")
        self.assertEqual(StageRouter(str(self.db)).report()["states"].get("owned"), 1)

    def test_fresh_client_allows(self):
        self.policy()
        self.assertAllowed(self.hook("claude", self.repo))

    def test_peer_authored_review_refuses(self):
        self.policy()
        self.refuse()
        self.observe("codex")
        def decide(repo, task_type):
            return autodecide.ensure_decision(client="claude", repo=repo, state_root=str(self.state),
                    capacity_db=str(self.db), task_type=task_type, is_review=True, author_route="codex")
        decision = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                              str(self.repo), state_root=str(self.state), capacity_db=str(self.db), decide=decide)
        self.assertEqual(decision.code, "gate_own_route_refused")
        gate.record_event(str(self.state), "claude", "Edit", decision)
        self.assertEqual(len(self.events()), 1)
        self.assert_refusal_event(self.events()[0])
        self.assertEqual(self.events()[-1]["peer_state"], "not_allowed")
        self.assertEqual(self.events()[-1]["refusal_source"], "quota_over_ceiling")
        self.no_stages()

    def test_claim_failure_detail_is_sanitized_and_not_retried(self):
        record = {"state": "blocked", "blocked_reason": "no_fresh_eligible_route"}
        with mock.patch.object(autodecide, "_own_stage", return_value=record) as claim:
            decision = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        self.assertEqual(decision.extra["attempts"], 1)
        self.assertIn(decision.extra["failure_detail"], autodecide.AUTO_FAILURE_DETAILS)
        claim.assert_called_once()
        gate.record_event(str(self.state), "claude", "Edit", decision)
        self.assertEqual(len(self.events()), 1)
        event = self.events()[0]
        self.assertEqual(set(event), {"at", "client", "tool", "permission", "code", "repos",
                                      "failure_code", "failure_detail", "attempts", "elapsed_ms", "repo_count"})
        self.assertEqual(event["failure_code"], "stage_not_owned_after_claim")
        self.assertEqual(event["failure_detail"], "blocked:no_fresh_eligible_route")

    def test_renew_conflict_never_returns_completed_stage(self):
        router = StageRouter(str(self.db))
        self.observe("claude")
        registered = router.register("item", "implementation", allowed_routes=("claude",), preferred_routes=("claude",))
        owned = router.assign("item", "implementation", owner_id="owner", lease_seconds=100, expected_revision=registered["revision"])
        def race(*args, **kwargs):
            router.complete("item", "implementation", owner_id="owner", expected_revision=owned["revision"])
            raise RoutingError("revision_conflict")
        with mock.patch.object(router, "renew", side_effect=race):
            with self.assertRaisesRegex(autodecide.AutoDecisionError, "stage_renew_conflict:complete"):
                autodecide._own_stage(router, item_id="item", stage="implementation", route="claude", owner_id="owner", lease_seconds=100)
        self.assertEqual(autodecide.stage_name(router, "item", "implementation", route="claude", owner_id="owner"), "implementation#2")

    def test_lapsed_stale_marker_does_not_complete_reassignment(self):
        router = StageRouter(str(self.db))
        self.observe("claude")
        row = router.register("item", "implementation", allowed_routes=("claude",))
        row = router.assign("item", "implementation", owner_id="gate-auto:claude",
                            lease_seconds=30, expected_revision=row["revision"])
        with router._db() as db:
            db.execute("UPDATE stages SET handoff_owner=?, handoff_assignment=?, lease_until=? WHERE item_id=?",
                       ("gate-auto:claude", row["assignment"] - 1, 1, "item"))
        stage = autodecide.stage_name(router, "item", "implementation", route="claude",
                                      owner_id="gate-auto:claude")
        self.assertEqual(stage, "implementation")
        renewed = autodecide._own_stage(router, item_id="item", stage=stage, route="claude",
                                       owner_id="gate-auto:claude", lease_seconds=60)
        self.assertEqual(renewed["state"], "owned")
        self.assertGreater(renewed["lease_until"], 1)

    def test_expired_handoff_launched_during_the_scan_is_kept(self):
        router = StageRouter(str(self.db))
        self.observe("codex")
        row = router.register("item", "implementation", allowed_routes=("codex",))
        row = router.assign("item", "implementation", owner_id="gate-auto:claude",
                            lease_seconds=30, expected_revision=row["revision"])
        with router._db() as db:
            db.execute("UPDATE stages SET handoff_owner=?, handoff_assignment=?, lease_until=1 WHERE item_id=?",
                       ("gate-auto:claude", row["assignment"], "item"))
        stale = router.get("item", "implementation")
        router.require_live_execution_binding(
            "item", "implementation", owner_id="gate-auto:claude", route="codex",
            revision=stale["revision"], assignment=stale["assignment"], launch=(router.clock(), 500))
        stage = autodecide.stage_name(router, "item", "implementation", route="codex",
                                      owner_id="gate-auto:claude",
                                      generations=iter([("implementation", stale)]))
        self.assertEqual(stage, "implementation")
        self.assertEqual(router.get("item", "implementation")["state"], "owned")

    def test_peer_stage_survives_client_capacity_recovery(self):
        self.policy()
        self.refuse()
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        router = StageRouter(str(self.db))
        before = router.get(receipt["item_id"], receipt["stage"])
        self.observe("claude", source="recovered")
        self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        after = router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["state"], "owned")
        router.require_live_execution_binding(receipt["item_id"], receipt["stage"],
            owner_id=before["owner_id"], route="codex", revision=before["revision"])
        router.complete(receipt["item_id"], receipt["stage"], owner_id=before["owner_id"],
                        expected_revision=before["revision"])
        self.assertAllowed(self.hook("claude", self.repo))
        self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")

    def test_refusal_lift_and_peer_facts(self):
        from agent_bridge.capacity_router import MAX_FRESHNESS_SECONDS
        now = 100000.0
        capped = {"source": FEED_SOURCE, "observed_at": now, "fresh_until": now + MAX_FRESHNESS_SECONDS}
        for row, known, capped_flag in ((capped, False, True),
                                        ({**capped, "fresh_until": now + 100}, True, False),
                                        ({**capped, "fresh_until": now}, False, False)):
            exc = autodecide.OwnRouteRefused("claude", row, now=now, peer_state="not_fresh")
            self.assertEqual(exc.lift_known, known)
            self.assertEqual(exc.capped, capped_flag)
        self.policy()
        self.refuse()
        reason = self.assertDenied(self.hook("claude", self.repo), "gate_own_route_refused")
        self.assertIn("peer has no fresh capacity", reason)
        self.assertEqual(self.events()[-1]["peer_state"], "not_fresh")

    def test_capacity_lost_before_registration(self):
        self.policy()
        original = autodecide.autoroute.decide
        def lose_capacity(*args, **kwargs):
            result = original(*args, **kwargs)
            StageRouter(str(self.db)).retract_capacity("claude", source=autodecide.CLIENT_PRESENCE_SOURCE)
            return result
        with mock.patch.object(autodecide.autoroute, "decide", side_effect=lose_capacity):
            result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
            self.assertEqual(result.code, "gate_own_route_refused")
        self.no_stages()

    def test_pending_failure_detail(self):
        self.policy()
        with mock.patch.object(autodecide, "_own_stage", return_value={"state": "pending"}):
            decision = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        gate.record_event(str(self.state), "claude", "Edit", decision)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]["failure_detail"], "pending")

    def test_message_times_sources_and_peer_states(self):
        from agent_bridge.capacity_router import MAX_FRESHNESS_SECONDS
        now = 100000.0
        base = {"source": FEED_SOURCE, "observed_at": now, "fresh_until": now + MAX_FRESHNESS_SECONDS}
        cases = [
            (base, "not_allowed", False, "at least", "not allowed", 0),
            ({**base, "fresh_until": now + 100}, "not_fresh", False, "until 1970-", "no fresh capacity", 1),
            ({**base, "fresh_until": now}, "not_fresh", True, "for now", "when either has capacity", 0),
            ({**base, "source": "other", "fresh_until": now + 100}, "other", False, "has no fresh capacity", "peer has fresh capacity", 1),
        ]
        for row, peer, both, first, second, known in cases:
            with self.subTest(peer=peer, first=first):
                exc = autodecide.OwnRouteRefused("claude", row, now=now, peer_state=peer, both_refused=both)
                def refuse(*args):
                    raise exc
                result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                    str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                    clock=lambda: now, decide=refuse)
                self.assertIn(first, result.reason)
                self.assertIn(second, result.reason)
                self.assertEqual(result.extra["lift_known"], known)
                self.assertEqual(result.extra["peer_state"], peer)
                if row["source"] == "other":
                    self.assertNotIn("usage ceiling", result.reason)

    def test_fresh_routes_matches_assignment_capacity_rules(self):
        import sqlite3
        import time
        router = StageRouter(str(self.db))
        self.observe("claude")
        self.assertIn("claude", autodecide.fresh_routes(router))
        with sqlite3.connect(str(self.db)) as db:
            db.execute("UPDATE capacity SET available=2 WHERE route='claude'")
        self.assertEqual(router.report()["capacity"]["claude"]["status"], "available")
        self.assertNotIn("claude", autodecide.fresh_routes(router))
        with sqlite3.connect(str(self.db)) as db:
            db.execute("UPDATE capacity SET available=1, observed_at=? WHERE route='claude'", (time.time() + 60,))
        self.assertNotIn("claude", autodecide.fresh_routes(router))

class DurableHandoff(AutoCase):
    policy = OverCeiling.policy
    def setUp(self):
        super().setUp()
        self.now = 1900000000.0
        self.policy()

    def clock(self):
        return self.now

    def observe_at(self, route, available=True, seconds=3600, source="test"):
        from agent_bridge.capacity_router import CapacityObservation
        StageRouter(str(self.db), clock=self.clock).observe_capacity(CapacityObservation(
            route=route, observed_at=self.now, fresh_until=self.now + seconds,
            available=available, source=source), trusted=True)

    def judge_at(self, client, ttl=14400):
        def decide(repo, task_type, **kwargs):
            return autodecide.ensure_decision(client=client, repo=repo, state_root=str(self.state),
                capacity_db=str(self.db), clock=self.clock, task_type=task_type,
                ttl_seconds=ttl, load=autodecide.autoroute.Load(ratio=0, known=True), **kwargs)
        tool = self.EDIT_TOOL[client]
        payload = ({"file_path": str(self.repo / "app.py")} if client == "claude" else
                   {"input": "*** Begin Patch\n*** Update File: app.py\n@@\n-x = 1\n+x = 2\n*** End Patch\n"})
        return gate.judge(client, tool, payload, str(self.repo), state_root=str(self.state),
                          capacity_db=str(self.db), clock=self.clock, decide=decide)

    def start_handoff(self, ttl=14400):
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.observe_at("codex", True, seconds=14000)
        self.assertEqual(self.judge_at("claude", ttl).code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        router = StageRouter(str(self.db), clock=self.clock)
        return receipt, router, router.get(receipt["item_id"], receipt["stage"])

    def check_binding(self, receipt, router, before):
        after = router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual((after["state"], after["revision"], after["assignment"]),
                         ("owned", before["revision"], before["assignment"]))
        router.require_live_execution_binding(receipt["item_id"], receipt["stage"],
            owner_id=before["owner_id"], route="codex", revision=before["revision"],
            assignment=before["assignment"])
        with self.assertRaisesRegex(RoutingError, "stage_not_found"):
            router.get(receipt["item_id"], "implementation#2")

    def test_unrelated_policy_and_peer_first_keep_binding_and_intent(self):
        for ttl in (600, 14400):
            with self.subTest(ttl=ttl):
                if ttl != 600:
                    self.tearDown(); self.setUp()
                receipt, router, before = self.start_handoff(ttl)
                intent = autodecide.read_intent(str(self.state), str(self.repo))
                self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]},
                                   str(self.base / "unrelated"): {"classification": "internal_nonclient", "allowed_routes": ["claude"]}}, prefer=["claude"])
                if ttl == 600:
                    self.now += 601
                self.assertEqual(self.judge_at("codex", ttl).code, "routing_receipt_valid")
                self.now += 3601
                self.assertEqual(self.judge_at("claude", ttl).code, "routed_elsewhere")
                self.check_binding(receipt, router, before)
                self.assertEqual(autodecide.read_intent(str(self.state), str(self.repo)), intent)

    def test_unrelated_policy_change_alone_keeps_handoff(self):
        receipt, router, before = self.start_handoff()
        self.now += 3601
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]},
                           str(self.base / "other"): {"classification": "internal_nonclient", "allowed_routes": ["claude"]}}, prefer=["claude"])
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.check_binding(receipt, router, before)

    def test_disallow_peer_supersedes(self):
        for policy in ({"classification": "client_derived", "allowed_routes": ["claude", "codex"]},
                       {"classification": "internal_nonclient", "allowed_routes": ["claude"]}):
            with self.subTest(policy=policy):
                if self.db.exists():
                    self.tearDown(); self.setUp()
                receipt, router, before = self.start_handoff()
                self.write_policy({str(self.repo): policy}, prefer=["claude"])
                self.now += 3601
                self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
                self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")

    def test_mcp_forgery_cannot_lock_out_or_protect_peer_stage(self):
        from agent_bridge.localq.intake import AutomaticIntake
        from agent_bridge.localq.spool import FakeBackend, LocalQueue
        from agent_bridge.orchestration import mcp
        from test_mcp_mutation import Sampler
        router = StageRouter(str(self.db), clock=self.clock)
        queue = LocalQueue(self.base / "queue", sampler=Sampler(), backend=FakeBackend(), clock=self.clock)
        tools = mcp.build_tools("codex", router, queue, AutomaticIntake(queue))
        item = autodecide.item_id_for(str(self.repo))
        forged = {"item_id": item, "stage": "implementation", "allowed_routes": ["codex"],
                  "handoff_owner": "gate-auto:claude"}
        self.assertEqual(tools["stage_register"]["handler"](forged)["error"], "unknown_argument")
        self.observe_at("codex")
        self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
        self.tearDown(); self.setUp()
        router = StageRouter(str(self.db), clock=self.clock)
        queue = LocalQueue(self.base / "queue", sampler=Sampler(), backend=FakeBackend(), clock=self.clock)
        tools = mcp.build_tools("codex", router, queue, AutomaticIntake(queue))
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        self.observe_at("codex")
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        forged["item_id"] = receipt["item_id"]
        self.assertEqual(tools["stage_register"]["handler"](forged)["error"], "unknown_argument")
        self.observe_at("codex", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
        reused = router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual(reused["owner_route"], "claude")
        self.assertEqual(reused["state"], "owned")
        self.assertEqual(self.receipt_for(self.repo)["stage"], receipt["stage"])
        self.assertGreater(reused["revision"], receipt["stage_revision"])

    def test_stale_assignment_marker_does_not_keep_stage(self):
        receipt, router, before = self.start_handoff()
        with router._db() as db:
            db.execute("UPDATE stages SET handoff_assignment=assignment+1 WHERE item_id=? AND stage=?",
                       (receipt["item_id"], receipt["stage"]))
        self.now += 3601
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]},
                           str(self.base / "other"): {"classification": "synthetic", "allowed_routes": ["claude"]}}, prefer=["claude"])
        self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
        reused = router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual(reused["owner_route"], "claude")
        self.assertEqual(reused["state"], "owned")
        self.assertEqual(self.receipt_for(self.repo)["stage"], receipt["stage"])
        self.assertGreater(reused["revision"], receipt["stage_revision"])

    def test_pending_stage_gets_actual_handoff_assignment(self):
        router = StageRouter(str(self.db), clock=self.clock)
        item = autodecide.item_id_for(str(self.repo))
        router.register(item, "implementation", allowed_routes=["codex"])
        with router._db() as db:
            db.execute("UPDATE stages SET assignment=4, handoff_owner='gate-auto:claude', handoff_assignment=1 WHERE item_id=?", (item,))
        receipt, router, held = self.start_handoff()
        self.assertEqual(held["assignment"], 5)
        self.assertEqual(held["handoff_assignment"], 5)
        self.now += 3601
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]},
                           str(self.base / "other"): {"classification": "synthetic", "allowed_routes": ["claude"]}}, prefer=["claude"])
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.check_binding(receipt, router, held)

    def test_disallow_while_refused_completes_without_burning(self):
        for policy in ({"classification": "client_derived", "allowed_routes": ["claude", "codex"]},
                       {"classification": "internal_nonclient", "allowed_routes": ["claude"]}):
            with self.subTest(policy=policy):
                self.tearDown(); self.setUp()
                receipt, router, before = self.start_handoff()
                self.write_policy({str(self.repo): policy}, prefer=["claude"])
                self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
                after = router.get(receipt["item_id"], receipt["stage"])
                self.assertEqual(after["state"], "complete")
                with self.assertRaises(RoutingError):
                    router.require_live_execution_binding(receipt["item_id"], receipt["stage"],
                        owner_id=before["owner_id"], route="codex", revision=before["revision"],
                        assignment=before["assignment"])
                with self.assertRaisesRegex(RoutingError, "stage_not_found"):
                    router.get(receipt["item_id"], "implementation#2")
                before_receipt = gate.read_receipt(str(self.state), str(self.repo), grace=False)
                before_intent = autodecide.read_intent(str(self.state), str(self.repo))
                with router._db() as db:
                    before_events = [tuple(row) for row in db.execute("SELECT * FROM events ORDER BY rowid")]
                self.now += 7200
                self.observe_at("claude", False, source=FEED_SOURCE)
                self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
                self.assertEqual(router.get(receipt["item_id"], receipt["stage"]), after)
                with self.assertRaisesRegex(RoutingError, "stage_not_found"):
                    router.get(receipt["item_id"], "implementation#2")
                self.assertEqual(gate.read_receipt(str(self.state), str(self.repo), grace=False), before_receipt)
                self.assertEqual(autodecide.read_intent(str(self.state), str(self.repo)), before_intent)
                with router._db() as db:
                    self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM events ORDER BY rowid")], before_events)

    def test_over_ceiling_reuses_and_marks_own_peer_stage(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        self.observe_at("codex")
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["code"], "routed_peer_implementation")
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}}, prefer=["claude"])
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        after = self.receipt_for(self.repo)
        self.assertEqual(after["stage"], receipt["stage"])
        self.assertEqual(after["code"], "routed_peer_client_over_ceiling")
        held = StageRouter(str(self.db), clock=self.clock).get(after["item_id"], after["stage"])
        self.assertEqual(held["handoff_owner"], "gate-auto:claude")
        self.assertEqual(held["handoff_assignment"], held["assignment"])

    def test_ordinary_peer_superseded_when_client_unfresh(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        self.observe_at("codex")
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["code"], "routed_peer_implementation")
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.observe_at("codex", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
        router = StageRouter(str(self.db), clock=self.clock)
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")
        with self.assertRaisesRegex(RoutingError, "stage_not_found"):
            router.get(receipt["item_id"], "implementation#2")

    def test_refusal_completion_respects_owner_archive_and_lease(self):
        for change in ("owner", "archive", "lease"):
            with self.subTest(change=change):
                self.tearDown(); self.setUp()
                receipt, router, before = self.start_handoff()
                with router._db() as db:
                    if change == "owner":
                        db.execute("UPDATE stages SET owner_id=? WHERE item_id=?", ("other", receipt["item_id"]))
                    elif change == "archive":
                        db.execute("UPDATE stages SET archived_at=? WHERE item_id=?", (self.now, receipt["item_id"]))
                    else:
                        db.execute("UPDATE stages SET lease_until=? WHERE item_id=?", (self.now - 1, receipt["item_id"]))
                prior = router.get(receipt["item_id"], receipt["stage"])
                self.write_policy({str(self.repo): {"classification": "client_derived", "allowed_routes": ["claude", "codex"]}})
                self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
                self.assertEqual(router.get(receipt["item_id"], receipt["stage"]), prior)
                with self.assertRaisesRegex(RoutingError, "stage_not_found"):
                    router.get(receipt["item_id"], "implementation#2")

    def test_ovr_d3_returned_worktree_completes_disallowed_live_handoff(self):
        receipt, router, _ = self.start_handoff()
        self.write_policy({str(self.repo): {"classification": "client_derived",
                          "allowed_routes": ["claude", "codex"]}})
        with mock.patch.object(gate, "_returned_job_worktree", return_value=True), \
             mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": "1"}):
            self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")

    def test_refusal_completion_retries_revision_conflict(self):
        receipt, router, before = self.start_handoff()
        self.write_policy({str(self.repo): {"classification": "client_derived", "allowed_routes": ["claude", "codex"]}})
        original = StageRouter.complete
        calls = []
        def racing(instance, item, stage, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                with instance._db() as db:
                    db.execute("UPDATE stages SET revision=revision+1 WHERE item_id=? AND stage=?", (item, stage))
                raise RoutingError("revision_conflict")
            return original(instance, item, stage, **kwargs)
        with mock.patch.object(StageRouter, "complete", racing):
            self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
        self.assertEqual(len(calls), 2)
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")

    def test_ordinary_peer_policy_disallow_with_unfresh_client(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        self.observe_at("codex")
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["code"], "routed_peer_implementation")
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude"]}})
        self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
        router = StageRouter(str(self.db), clock=self.clock)
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")
        with self.assertRaisesRegex(RoutingError, "stage_not_found"):
            router.get(receipt["item_id"], "implementation#2")

    def test_peer_classification_removed_supersedes(self):
        receipt, router, before = self.start_handoff()
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}},
                          prefer=["claude"], route_classifications={"codex": ["synthetic"]})
        self.now += 3601
        self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")

    def test_lease_lapse_releases_handoff(self):
        receipt, router, before = self.start_handoff()
        self.now = before["lease_until"] + 1
        self.assertEqual(self.judge_at("claude").code, "routing_receipt_valid")
        self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"])["state"], "complete")

    def test_capacity_exemption_and_keep_independently(self):
        receipt, router, before = self.start_handoff()
        self.assertFalse(gate.automatic_receipt_overtaken(receipt, self.now, str(self.db),
            "implementation", policy_fingerprint=receipt["policy_fingerprint"], capacity_fingerprint="changed"))
        self.observe_at("claude", True, source="recovered")
        outcome = autodecide.ensure_decision(client="claude", repo=str(self.repo), state_root=str(self.state),
            capacity_db=str(self.db), clock=self.clock)
        self.assertEqual(outcome.receipt["stage"], receipt["stage"])
        self.assertEqual(outcome.receipt["considered"]["classification"], "internal_nonclient")
        self.assertTrue(outcome.receipt["considered"]["client_fresh"])
        self.check_binding(receipt, router, before)

    def test_refusal_before_scan_does_not_complete_lapsed_handoff(self):
        receipt, router, before = self.start_handoff()
        self.now = before["lease_until"] + 1
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.observe_at("codex")
        original = autodecide.autoroute.decide
        def lose_peer(*args, **kwargs):
            result = original(*args, **kwargs)
            self.observe_at("codex", False, source=FEED_SOURCE)
            return result
        with mock.patch.object(autodecide.autoroute, "decide", side_effect=lose_peer):
            self.assertEqual(self.judge_at("claude").code, "gate_own_route_refused")
        after = router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual((after["state"], after["revision"], after["assignment"]),
                         (before["state"], before["revision"], before["assignment"]))

    def test_keep_reason_fallback_and_expired_record_race(self):
        receipt, router, before = self.start_handoff()
        original_read = gate.read_receipt
        def without_reason(*args, **kwargs):
            value = original_read(*args, **kwargs)
            if value:
                value.pop("reason", None)
            return value
        with mock.patch.object(gate, "read_receipt", side_effect=without_reason):
            outcome = autodecide.ensure_decision(client="claude", repo=str(self.repo), state_root=str(self.state),
                capacity_db=str(self.db), clock=self.clock)
        self.assertTrue(outcome.receipt["reason"])
        original_record = gate.record_decision
        calls = []
        def expire_once(*args, **kwargs):
            if not calls:
                calls.append(True)
                self.now = before["lease_until"] + 1
                self.observe_at("codex")
                raise RoutingError("stage_lease_expired")
            return original_record(*args, **kwargs)
        with mock.patch.object(gate, "record_decision", side_effect=expire_once):
            outcome = autodecide.ensure_decision(client="claude", repo=str(self.repo), state_root=str(self.state),
                capacity_db=str(self.db), clock=self.clock)
        self.assertEqual(outcome.receipt["stage"], "implementation#2")


class MechanismTests(AutoCase):
    def test_peer_race_refusal_names_peer_row(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}}, prefer=["claude"])
        self.observe("claude", False, source="other-refusal")
        self.observe("codex")
        original = autodecide.autoroute.decide
        def lose_peer(*args, **kwargs):
            result = original(*args, **kwargs)
            self.observe("codex", False, source=FEED_SOURCE)
            return result
        with mock.patch.object(autodecide.autoroute, "decide", side_effect=lose_peer):
            result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.repo),
                state_root=str(self.state), capacity_db=str(self.db),
                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        self.assertEqual(result.code, "gate_own_route_refused")
        self.assertEqual(result.extra["refused_route"], "peer")
        self.assertIn("codex is over its usage ceiling", result.reason)
        self.assertEqual(result.extra["refusal_source"], "quota_over_ceiling")
        peer_row = StageRouter(str(self.db)).report()["capacity"]["codex"]
        self.assertEqual(result.extra["fresh_until"], int(peer_row["fresh_until"]))
        self.assertEqual(sum(StageRouter(str(self.db)).report()["states"].values()), 0)

    def test_stage_binding_legacy_and_archived_schema(self):
        import sqlite3, time
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE stages (item_id TEXT, stage TEXT, state TEXT, owner_id TEXT, owner_route TEXT, revision INTEGER, lease_until REAL)")
            db.execute("INSERT INTO stages VALUES ('i','s','owned','owner','claude',1,?)", (time.time() + 100,))
        receipt = {"item_id": "i", "stage": "s", "owner_id": "owner", "owner_route": "claude"}
        self.assertIsNone(gate.stage_binding(str(self.db), receipt, time.time()))
        with sqlite3.connect(self.db) as db:
            db.execute("ALTER TABLE stages ADD COLUMN archived_at REAL")
            db.execute("UPDATE stages SET archived_at=1")
        self.assertEqual(gate.stage_binding(str(self.db), receipt, time.time()), "stage_not_owned")

    def test_automatic_receipt_repair_advice(self):
        receipt = {"owner_id": "gate-auto:claude"}
        self.assertIn("Enable automatic routing", gate._receipt_repair_advice(receipt, False))
        self.assertNotIn("Enable automatic routing", gate._receipt_repair_advice(receipt, True))
        self.assertNotIn("stage_renew", gate._receipt_repair_advice(receipt, False))

    def test_disabled_automatic_receipt_advice_at_hook(self):
        import time
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude"]}})
        self.assertAllowed(self.hook("claude", self.repo))
        receipt = self.receipt_for(self.repo)
        router = StageRouter(str(self.db))
        router.complete(receipt["item_id"], receipt["stage"], owner_id=receipt["owner_id"],
                        expected_revision=receipt["stage_revision"])
        args = ("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.repo))
        stale = gate.judge(*args, state_root=str(self.state), capacity_db=str(self.db))
        self.assertEqual(stale.code, "stage_not_owned")
        self.assertIn("Enable automatic routing", stale.reason)
        self.assertNotIn("stage_renew", stale.reason)
        expired = gate.judge(*args, state_root=str(self.state), capacity_db=None,
                             clock=lambda: time.time() + 20000)
        self.assertEqual(expired.code, "routing_receipt_expired")
        self.assertIn("Enable automatic routing", expired.reason)
        self.assertNotIn("stage_renew", expired.reason)

    def test_hook_scan_unreadable_is_not_capacity_refusal(self):
        self.observe("claude", False, source=FEED_SOURCE)
        with mock.patch.object(StageRouter, "get", side_effect=RoutingError("private")):
            result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.repo),
                state_root=str(self.state), capacity_db=str(self.db),
                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        self.assertEqual(result.code, "gate_auto_decision_failed")
        self.assertEqual(result.extra["failure_code"], "stage_unreadable")

    def test_generation_scan_unreadable_is_sanitized(self):
        router = mock.Mock()
        router.get.side_effect = RoutingError("private details")
        with self.assertRaises(autodecide.AutoDecisionError) as error:
            autodecide.stage_name(router, "item", "implementation")
        self.assertEqual(error.exception.code, "stage_unreadable")
        self.assertEqual(error.exception.detail_code, "other")

    def test_ordinary_peer_route_still_supersedes_on_capacity_change(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        self.observe("codex")
        self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.assertEqual(receipt["code"], "routed_peer_implementation")
        self.observe("codex", False)
        self.assertAllowed(self.hook("claude", self.repo))
        reused = StageRouter(str(self.db)).get(receipt["item_id"], receipt["stage"])
        self.assertEqual(reused["owner_route"], "claude")
        self.assertEqual(reused["state"], "owned")
        self.assertEqual(self.receipt_for(self.repo)["stage"], receipt["stage"])
        self.assertGreater(reused["revision"], receipt["stage_revision"])


class QueuedJobKeepsStage(AutoCase):
    """The gate must not switch an automatic stage away from a job queued on it."""
    clock = DurableHandoff.clock
    observe_at = DurableHandoff.observe_at
    judge_at = DurableHandoff.judge_at

    def setUp(self):
        super().setUp()
        self.now = 1900000000.0
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        self.allow("claude", "codex")
        self.router = StageRouter(str(self.db), clock=self.clock)
        self.sent = []
        self.queue = ExecutionQueue(self.base / "queue", self.send, clock=self.clock,
                                    model_reserved=reserve_nothing, stage_router=self.router,
                                    require_stage_binding=True)
        self.brief = self.base / "brief.md"
        self.brief.write_text("Synthetic brief", encoding="utf-8")
        self.observe_at("claude")
        self.observe_at("codex", seconds=60)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        self.stage = self.router.get(receipt["item_id"], receipt["stage"])
        self.assertEqual(self.stage["owner_route"], "codex")

    def allow(self, *routes):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient",
                                            "allowed_routes": list(routes)}}, prefer=["codex"])

    def send(self, request, directory):
        self.sent.append(request["job_id"])
        return {"returncode": 0, "harness_ok": True, "harness_status": "complete", "harness_verdict": "read"}

    def run_job(self):
        self.assertEqual(self.queue.run_once("worker")["state"], "complete")

    def submit(self):
        return self.queue.submit(
            caller="claude", provider="codex", repo=str(self.repo), brief=str(self.brief), base="HEAD",
            classification="internal_nonclient", model="gpt-5.4", effort="medium",
            verify_argv=[["git", "status"]], item_id=self.stage["item_id"], stage=self.stage["stage"],
            owner_id=self.stage["owner_id"], stage_revision=self.stage["revision"],
            stage_assignment=self.stage["assignment"], check_active_sessions=False)["job_id"]

    def peer_goes_stale(self):
        self.now += 61
        return self.judge_at("claude")

    def current(self, stage=None):
        return self.router.get(self.stage["item_id"], stage or self.stage["stage"])

    def names(self):
        with self.router._db() as db:
            return [row["stage"] for row in db.execute("SELECT stage FROM stages ORDER BY stage")]

    def refused(self, job):
        self.assertEqual(self.queue.run_once("worker")["error_detail"], "execution_stage_binding_invalid")
        self.assertEqual(self.sent, [])

    def test_queued_job_still_runs_after_the_gate_changes_route_and_back(self):
        job = self.submit()
        for _ in range(3):
            self.assertEqual(self.peer_goes_stale().permission, "allow")
            self.assertEqual(self.receipt_for(self.repo)["owner_route"], "claude")
            self.observe_at("codex", seconds=60)
            self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.assertEqual(self.current()["assignment"], self.stage["assignment"])
        # One stage for each route, however often the decision changes.
        self.assertEqual(self.names(), ["implementation", "implementation#2"])
        self.run_job()
        self.assertEqual(self.sent, [job])

    def test_finished_job_releases_the_stage(self):
        self.submit()
        self.run_job()
        self.assertEqual(len(self.sent), 1)
        self.peer_goes_stale()
        self.assertEqual(self.names(), ["implementation"])
        self.assertEqual(self.current()["owner_route"], "claude")

    def test_one_finished_job_does_not_release_another_queued_job(self):
        first, second = self.submit(), self.submit()
        self.run_job()
        self.peer_goes_stale()
        self.run_job()
        self.assertEqual(sorted(self.sent), sorted([first, second]))

    def test_unreadable_job_record_keeps_the_stage(self):
        job = self.submit()
        (self.base / "queue" / job / "receipt.json").write_text("not json", encoding="utf-8")
        self.peer_goes_stale()
        self.assertEqual(self.current()["owner_route"], "codex")

    def test_queued_job_does_not_lock_out_the_attended_session(self):
        self.submit()
        self.now += 61
        self.observe_at("claude", False, source=FEED_SOURCE)

        def override():
            with (mock.patch.object(gate, "_attended", return_value="claude-desktop"),
                  mock.patch.object(gate.sys, "platform", "darwin"),
                  mock.patch.object(autodecide.autoroute, "probe_load",
                                    return_value=autodecide.autoroute.Load(ratio=0, known=True))):
                os.environ.pop("AGENT_BRIDGE_UNATTENDED", None)
                return gate._attended_ceiling_override("claude", autodecide.gate.repo_key(str(self.repo)),
                                                       "implementation", str(self.state), str(self.db), self.now)

        self.assertEqual(override().permission, "allow")
        # A real handoff, or a peer stage with no job of ours, still blocks it.
        self.router.mark_handoff(self.stage["item_id"], self.stage["stage"], owner_id=self.stage["owner_id"],
                                 route="codex", expected_assignment=self.stage["assignment"])
        self.assertIsNone(override())

    def test_stage_without_a_queued_job_is_still_reused(self):
        self.peer_goes_stale()
        self.assertEqual(self.names(), ["implementation"])
        self.assertEqual(self.current()["owner_route"], "claude")

    def test_route_removed_from_the_policy_still_stops_its_queued_job(self):
        job = self.submit()
        self.allow("claude")
        self.observe_at("claude")
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.assertNotEqual(self.current()["assignment"], self.stage["assignment"])
        self.refused(job)

    def test_job_too_old_to_launch_does_not_keep_the_stage(self):
        self.submit()
        self.now += 24 * 3600
        self.observe_at("claude")
        self.judge_at("claude")
        self.assertEqual(self.current()["state"], "complete")

    def test_job_waiting_past_the_stage_lease_still_runs(self):
        job = self.submit()
        self.now = self.stage["lease_until"] + 1
        self.observe_at("claude")
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.run_job()
        self.assertEqual(self.sent, [job])

    def test_refused_client_leaves_the_queued_jobs_stage_open(self):
        job = self.submit()
        self.now += 61
        self.observe_at("claude", False, source=FEED_SOURCE)
        with self.assertRaises(autodecide.OwnRouteRefused):
            autodecide.ensure_decision(client="claude", repo=str(self.repo), state_root=str(self.state),
                                       capacity_db=str(self.db), clock=self.clock,
                                       load=autodecide.autoroute.Load(ratio=0, known=True))
        self.assertEqual(self.current()["state"], "owned")
        self.run_job()
        self.assertEqual(self.sent, [job])

    def leave_client_stage(self):
        """Queue a job, let the client open its own stage, then route the work away again."""
        self.submit()
        self.assertEqual(self.peer_goes_stale().permission, "allow")
        own = self.receipt_for(self.repo)
        self.assertEqual((own["stage"], own["owner_route"]), ("implementation#2", "claude"))
        self.observe_at("codex", seconds=60)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        return own

    def test_a_receipt_for_a_stage_routed_away_no_longer_allows_edits(self):
        own = self.leave_client_stage()
        self.assertEqual(gate.stage_binding(str(self.db), own, self.now), "stage_not_owned")
        tools = mcp.build_tools("claude", self.router, mock.MagicMock(), mock.MagicMock(),
                                state_root=str(self.state))
        refused = tools["routing_decide"]["handler"](
            {"item_id": own["item_id"], "stage": own["stage"], "owner_id": own["owner_id"],
             "stage_revision": self.current(own["stage"])["revision"], "repo": str(self.repo),
             "reason": "continue"})
        self.assertEqual(refused, {"ok": False, "error": "execution_stage_binding_invalid"})
        # Even a receipt already on disk for that stage is replaced, not followed.
        gate.record_decision(str(self.state), caller="claude", stage_record=self.current(own["stage"]),
                             repo=str(self.repo), reason="continue", ttl_seconds=3600, clock=self.clock)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.assertEqual(self.receipt_for(self.repo)["owner_route"], "codex")

    def test_a_handoff_taken_up_again_closes_the_clients_later_stage(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient",
                                            "allowed_routes": ["claude", "codex"]}}, prefer=["claude"])
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.stage = self.current()
        self.assertEqual(self.stage["handoff_assignment"], self.stage["assignment"])
        self.submit()
        # The handoff's lease runs out while its job waits, so the client works on.
        self.now = self.stage["lease_until"] + 1
        self.observe_at("claude")
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.assertEqual(self.receipt_for(self.repo)["stage"], "implementation#2")
        # The job launches, which makes the handoff live again.
        self.router.require_live_execution_binding(
            self.stage["item_id"], self.stage["stage"], owner_id=self.stage["owner_id"], route="codex",
            revision=self.stage["revision"], assignment=self.stage["assignment"], launch=(self.now, 600))
        self.observe_at("codex", seconds=60)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.assertEqual(self.receipt_for(self.repo)["stage"], "implementation")
        # Its lease ends again. Over the ceiling with no fresh peer, nothing is left to edit under.
        self.now += 601
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").permission, "deny")

    def test_a_kept_receipt_takes_its_stage_up_again_before_it_is_used(self):
        def gemini_keeps_its_own_work():
            autodecide.ensure_decision(client="gemini", repo=str(self.repo), state_root=str(self.state),
                                       capacity_db=str(self.db), clock=self.clock,
                                       load=autodecide.autoroute.Load(ratio=0, known=True))
            self.assertEqual(self.receipt_for(self.repo)["caller"], "gemini")

        self.allow("codex")
        self.submit()
        self.now += 61
        gemini_keeps_its_own_work()
        self.assertEqual(self.judge_at("claude").permission, "allow")
        own = gate.read_receipt(str(self.state), str(self.repo), "claude", grace=False)
        self.assertEqual(own["owner_route"], "claude")
        self.observe_at("codex", seconds=60)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.assertTrue(self.router.superseded(own["item_id"], own["stage"]))
        self.now += 61
        gemini_keeps_its_own_work()
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.assertFalse(self.router.superseded(own["item_id"], own["stage"]))
        # Work it holds again may go on once it is over its ceiling.
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").permission, "allow")

    def test_client_stage_left_beside_a_queued_job_does_not_allow_later_edits(self):
        job = self.submit()
        self.assertEqual(self.peer_goes_stale().permission, "allow")
        self.assertEqual(self.receipt_for(self.repo)["stage"], "implementation#2")
        self.observe_at("codex", seconds=60)
        self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        # Over its ceiling with no fresh peer, the client has nowhere to work.
        self.now += 61
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").permission, "deny")
        # Chosen again, the same stage is taken up again and may be renewed.
        self.observe_at("claude")
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.assertEqual(self.names(), ["implementation", "implementation#2"])
        self.observe_at("claude", False, source=FEED_SOURCE)
        self.assertEqual(self.judge_at("claude").permission, "allow")
        self.run_job()
        self.assertEqual(self.sent, [job])

    def test_handoff_whose_job_launches_during_the_scan_still_holds(self):
        self.router.mark_handoff(self.stage["item_id"], self.stage["stage"], owner_id=self.stage["owner_id"],
                                 route="codex", expected_assignment=self.stage["assignment"])
        self.submit()
        self.now = self.stage["lease_until"] + 1
        self.observe_at("claude")
        real, launched = autodecide.stage_name, []

        def launch_first(router, *args, **kwargs):
            if not launched:
                launched.append(True)
                stage = self.current()
                self.router.require_live_execution_binding(
                    stage["item_id"], stage["stage"], owner_id=stage["owner_id"], route="codex",
                    revision=stage["revision"], assignment=stage["assignment"],
                    launch=(self.now, 1860))
            return real(router, *args, **kwargs)

        with mock.patch.object(autodecide, "stage_name", side_effect=launch_first):
            self.assertEqual(self.judge_at("claude").code, "routed_elsewhere")
        self.assertTrue(launched)
        self.assertEqual(self.names(), ["implementation"])
        self.assertEqual(self.current()["state"], "owned")

    def test_expired_handoff_with_a_queued_job_is_not_closed(self):
        self.router.mark_handoff(self.stage["item_id"], self.stage["stage"], owner_id=self.stage["owner_id"],
                                 route="codex", expected_assignment=self.stage["assignment"])
        job = self.submit()
        self.now = self.stage["lease_until"] + 1
        self.observe_at("claude")
        self.observe_at("codex")
        self.judge_at("claude")
        self.assertEqual(self.current()["state"], "owned")
        self.run_job()
        self.assertEqual(self.sent, [job])

    def test_new_assignment_is_not_held_by_an_older_job(self):
        self.submit()
        self.allow("claude")
        self.observe_at("claude")
        self.judge_at("claude")
        self.allow("claude", "codex")
        self.observe_at("codex", seconds=60)
        self.judge_at("claude")
        self.assertEqual(self.current()["owner_route"], "codex")
        self.peer_goes_stale()
        self.assertEqual(self.names(), ["implementation"])
