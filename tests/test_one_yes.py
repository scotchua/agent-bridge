"""One yes covers one project or one usage limit, and nothing it did not show."""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from agent_bridge import admin, one_yes, operator_settings
from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.orchestration import autoroute, capacity_feed, gate
from test_capacity_feed import NOW, Clock, claude_bucket, codex_bucket, snapshot

WEEK = 6 * 24 * 3600


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


def settings(*routes):
    return mock.patch.object(operator_settings, "resolve", return_value=types.SimpleNamespace(
        routes=frozenset(routes), fail_closed=False, source=operator_settings.SOURCE_OPERATOR))


class ProjectCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "state"
        (self.root / "routing").mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.policy({})
        self.repo = self.make("app")

    def make(self, name):
        repo = self.base / name
        repo.mkdir(parents=True)
        git("init", "-q", cwd=repo)
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
        return repo

    def policy(self, repos, **extra):
        routes = extra.pop("client_derived_routes", [])
        (self.root / "routing" / "routing-policy.json").write_text(json.dumps(
            {"version": 1, "repos": {str(k): v for k, v in repos.items()},
             "client_derived_routes": routes, **extra}), encoding="utf-8")

    def access(self, repo=None):
        return autoroute.load_policy(str(self.root)).for_explicit_repo(str(repo or self.repo))

    def approve(self, answer="own", repo=None):
        repo = str(repo or self.repo)
        seen = one_yes.project_request(str(self.root), repo)["seen"]
        return one_yes.approve_project(str(self.root), repo, answer, seen=seen, approval_ref="test")


class ProjectTests(ProjectCase):
    def test_a_yes_allows_only_that_project(self):
        other = self.make("other")
        self.assertEqual(self.access().rule, "none")
        self.approve()
        access = self.access()
        self.assertEqual((access.rule, access.entry.classification), ("approved", "internal_nonclient"))
        for provider in autoroute.PROVIDER_ROUTES:
            self.assertEqual(access.refusal(provider, autoroute.PEER_CLASSIFICATIONS), {})
        self.assertEqual(self.access(other).rule, "none")

    def test_it_covers_the_projects_own_worktrees(self):
        self.approve()
        git("worktree", "add", "-q", str(self.base / "side"), cwd=self.repo)
        self.assertEqual(self.access(self.base / "side").rule, "approved")

    def test_another_project_put_in_the_same_folder_is_not_covered(self):
        self.approve()
        self.repo.rename(self.base / "aside")
        self.make("app")
        self.assertEqual(self.access().rule, "none")
        self.approve()
        self.assertEqual(self.access().rule, "approved")

    def test_the_first_of_two_open_questions_stands(self):
        seen = one_yes.project_request(str(self.root), str(self.repo))
        with settings("execution"):
            self.approve("client")
            with mock.patch.object(one_yes, "project_request", return_value=seen), \
                    self.assertRaisesRegex(one_yes.ApprovalError, "a moment ago"):
                one_yes.approve_project(str(self.root), str(self.repo), "own", seen=seen["seen"], approval_ref="t")
            self.assertEqual(self.access().entry.classification, "client_derived")

    @unittest.skipIf(os.name == "nt", "links need a privilege")
    def test_a_linked_approvals_folder_is_refused_untouched(self):
        other = self.base / "elsewhere"
        other.mkdir(mode=0o755)
        (self.root / "approvals").symlink_to(other)
        with self.assertRaisesRegex(one_yes.ApprovalError, "is a link"):
            self.approve()
        self.assertEqual((list(other.iterdir()), other.stat().st_mode & 0o777), ([], 0o755))

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_folder_others_could_change_is_refused_and_left_alone(self):
        self.approve()
        folder = self.root / "approvals"
        os.chmod(folder, 0o770)
        self.assertEqual(self.access().rule, "none")
        with self.assertRaisesRegex(one_yes.ApprovalError, "Other accounts"):
            self.approve()
        self.assertEqual((folder.stat().st_mode & 0o777, self.access().rule), (0o770, "none"))

    def test_a_hard_linked_record_counts_for_nothing_and_is_left_alone(self):
        self.approve()
        path = self.root / autoroute.APPROVED_PROJECTS
        os.link(path, self.root / "backup.json")
        before = path.read_bytes()
        self.assertEqual(self.access().rule, "none")
        with self.assertRaises(one_yes.ApprovalError):
            self.approve(repo=self.make("another"))
        self.assertEqual((path.read_bytes(), path.stat().st_nlink), (before, 2))

    def test_an_empty_hard_linked_record_is_left_alone(self):
        self.approve()
        self.assertTrue(one_yes.forget_project(str(self.root), str(self.repo)))
        path = self.root / autoroute.APPROVED_PROJECTS
        os.link(path, self.root / "backup.json")
        with self.assertRaises(one_yes.ApprovalError):
            self.approve()
        self.assertEqual(path.stat().st_nlink, 2)

    def test_an_impossible_path_does_not_stop_the_other_projects(self):
        self.approve()
        path = self.root / autoroute.APPROVED_PROJECTS
        document = json.loads(path.read_text(encoding="utf-8"))
        entry = next(iter(document["projects"].values()))
        document["projects"][str(self.root / "a") + "\0b"] = entry
        path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.access().rule, "approved")

    def test_a_slow_first_yes_does_not_remove_a_newer_one(self):
        load, calls = autoroute.load_policy, []

        def replaced(root):
            calls.append(root)
            if len(calls) == 3:  # The first yes is saved and about to be confirmed.
                try:
                    self.assertTrue(one_yes.forget_project(str(self.root), str(self.repo)))
                    self.approve("client")
                except one_yes.ApprovalError as exc:
                    raise AssertionError("the newer yes was not saved") from exc
            return load(root)
        with settings("execution"), mock.patch.object(autoroute, "load_policy", side_effect=replaced), \
                self.assertRaises(one_yes.ApprovalError):
            self.approve("own")
        saved = autoroute.approved_projects(str(self.root))
        self.assertEqual([entry["classification"] for entry in saved.values()], ["client_derived"])

    def test_an_incomplete_approval_counts_for_nothing(self):
        self.approve()
        path = self.root / autoroute.APPROVED_PROJECTS
        document = json.loads(path.read_text(encoding="utf-8"))
        for field, value in (("approved_at", None), ("approval_ref", None), ("identity", None), ("identity", []),
                             ("identity", [1]), ("classification", None)):
            broken = json.loads(json.dumps(document))
            next(iter(broken["projects"].values()))[field] = value
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.subTest(field=field, value=value):
                self.assertEqual(self.access().rule, "none")
                with self.assertRaises(one_yes.ApprovalError):
                    self.approve()
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), broken)

    def test_it_does_not_reach_a_project_inside_it(self):
        self.approve()
        self.assertEqual(self.access(self.make("app/inner")).rule, "none")

    def test_automatic_hand_offs_do_not_use_it(self):
        self.approve()
        self.assertEqual(autoroute.load_policy(str(self.root)).for_repo(str(self.repo)), autoroute.RepoPolicy())

    def test_an_existing_rule_always_wins(self):
        self.approve()
        for repos, roots in (({self.repo: {"classification": "client_derived", "allowed_routes": []}}, []),
                             ({}, [{"path": str(self.base), "classification": "client_derived",
                                    "allowed_routes": []}])):
            with self.subTest(roots=bool(roots)):
                self.policy(repos, repo_roots=roots)
                self.assertEqual(self.access().entry.allowed_routes, ())
                with self.assertRaisesRegex(one_yes.ApprovalError, "already has a rule"):
                    one_yes.project_request(str(self.root), str(self.repo))

    def test_client_files_need_the_privacy_setting(self):
        with settings(), self.assertRaisesRegex(one_yes.ApprovalError, "Run setup again"):
            self.approve("client")
        self.assertEqual(self.access().rule, "none")
        with settings("execution"):
            self.approve("client")
        self.assertEqual(self.access().entry.classification, "client_derived")

    def test_a_changed_project_or_unknown_answer_is_refused(self):
        with self.assertRaisesRegex(one_yes.ApprovalError, "changed after"):
            one_yes.approve_project(str(self.root), str(self.repo), "own", seen="0" * 64, approval_ref="test")
        with self.assertRaises(one_yes.ApprovalError):
            self.approve("yes")
        self.assertEqual(self.access().rule, "none")

    def test_a_folder_that_is_not_a_project_is_refused(self):
        for folder in (str(self.base / "missing"), str(self.root), "app"):
            with self.subTest(folder=folder), self.assertRaises(one_yes.ApprovalError):
                one_yes.project_request(str(self.root), folder)

    def test_it_can_be_taken_back(self):
        self.approve()
        self.assertTrue(one_yes.forget_project(str(self.root), str(self.repo)))
        self.assertEqual(self.access().rule, "none")
        self.assertFalse(one_yes.forget_project(str(self.root), str(self.repo)))

    def test_a_worktree_takes_back_the_yes_it_was_given(self):
        git("worktree", "add", "-q", str(self.base / "side"), cwd=self.repo)
        self.approve(repo=self.base / "side")
        self.assertTrue(one_yes.forget_project(str(self.root), str(self.base / "side")))
        self.assertEqual(self.access().rule, "none")

    def test_every_yes_is_logged(self):
        self.approve()
        [line] = (self.root / one_yes.LOG_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual({k: json.loads(line)[k] for k in ("kind", "project", "answer", "approval_ref")},
                         {"kind": "project", "project": str(self.repo), "answer": "own", "approval_ref": "test"})

    def test_a_damaged_file_grants_nothing_and_is_not_overwritten(self):
        self.approve()
        path = self.root / autoroute.APPROVED_PROJECTS
        for text in ("{", "[]", json.dumps({"version": 2, "projects": {}}),
                     json.dumps({"version": 1, "projects": {str(self.repo): {
                         "classification": "public", "approval_ref": "x"}}})):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                self.assertEqual(self.access().rule, "none")
                with self.assertRaises(one_yes.ApprovalError):
                    self.approve()
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_file_others_can_change_grants_nothing(self):
        self.approve()
        os.chmod(self.root / autoroute.APPROVED_PROJECTS, 0o666)
        self.assertEqual(self.access().rule, "none")


class LimitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "state"
        self.root.mkdir(mode=0o700)
        self.snaps = self.root / "snapshots"
        self.snaps.mkdir()
        self.db = str(self.root / "capacity.sqlite3")
        self.clock = Clock()
        self.router = StageRouter(self.db, clock=self.clock)

    def feed(self, *buckets, source="codex", at=None):
        if at is not None:
            self.clock.now = at
        shift = self.clock.now - NOW
        data = snapshot(source, [dict(b, freshness_at=b["freshness_at"] + shift) for b in buckets])
        data["received_at"] += shift
        (self.snaps / f"{source}.json").write_text(json.dumps(data), encoding="utf-8")
        return {r["route"]: r for r in capacity_feed.feed(self.router, self.snaps, 90)}[source]

    def test_a_yes_needs_no_newer_reading(self):
        self.feed(codex_bucket(95))
        self.assertTrue(self.stopped())
        self.approve()
        self.pass_at(NOW + 60)  # Codex is read once an hour. This is the same reading.
        self.assertFalse(self.stopped())
        self.feed(codex_bucket(100), at=NOW + 120)
        self.pass_at(NOW + 180)
        self.assertTrue(self.stopped())

    def pass_at(self, at):
        """One usage check with whatever reading is there."""
        self.clock.now = at
        capacity_feed.feed(self.router, self.snaps, 90)

    def stopped(self, service="codex"):
        row = self.router.report()["capacity"].get(service, {})
        return row.get("status") == "unavailable"

    def request(self, service="codex"):
        return one_yes.limit_request(self.db, service, now=self.clock.now)

    def approve(self, service="codex"):
        shown = self.request(service)
        return one_yes.approve_limit(str(self.root), self.db, service, seen=shown["seen"],
                                     approval_ref="test", now=self.clock.now)

    def week(self, used):
        return codex_bucket(used, scope="secondary", window_minutes=10080, resets_in=WEEK)

    def confirm(self, seen, **options):
        return one_yes.approve_limit(str(self.root), self.db, "codex", seen=seen, approval_ref="test",
                                     now=self.clock.now, **options)

    def test_a_yes_counts_from_the_next_usage_check_until_the_weekly_reset(self):
        self.feed(codex_bucket(95), self.week(40))
        self.assertEqual(self.approve()["until"], NOW + WEEK)
        self.assertTrue(self.stopped())
        self.feed(codex_bucket(96), self.week(41), at=NOW + 600)
        self.assertFalse(self.stopped())
        # The next five-hour window needs no second yes. The next week does.
        self.feed(codex_bucket(97, resets_in=9 * 3600), self.week(80), at=NOW + 5 * 3600)
        self.assertFalse(self.stopped())
        self.feed(codex_bucket(95, resets_in=WEEK + 3600), at=NOW + WEEK + 60)
        self.assertTrue(self.stopped())

    def test_it_covers_only_that_service(self):
        self.feed(codex_bucket(95))
        self.feed(claude_bucket(95), source="claude")
        self.approve("codex")
        self.feed(codex_bucket(95), at=NOW + 600)
        self.feed(claude_bucket(95), source="claude")
        self.assertFalse(self.stopped("codex"))
        self.assertTrue(self.stopped("claude"))

    def test_nothing_left_stops_it_whatever_was_approved(self):
        self.feed(codex_bucket(95))
        self.approve()
        self.feed(codex_bucket(100), at=NOW + 600)
        self.assertTrue(self.stopped())
        self.feed(codex_bucket(100), at=NOW + 1200)
        self.assertTrue(self.stopped())

    def test_a_yes_on_old_numbers_cannot_start_a_used_up_service(self):
        # Asked and answered with no newer reading, which then shows 100%.
        self.feed(codex_bucket(95))
        shown = one_yes.limit_request(self.db, "codex", now=self.clock.now)
        self.confirm(shown["seen"])
        self.assertTrue(self.stopped())
        self.feed(codex_bucket(95), self.week(100), at=NOW + 600)
        self.assertTrue(self.stopped())

    def test_a_used_up_week_stays_stopped_until_it_resets_when_readings_leave_it_out(self):
        self.feed(codex_bucket(95), self.week(95))
        self.approve()
        self.feed(codex_bucket(95), self.week(95), at=NOW + 600)
        self.assertFalse(self.stopped())
        self.feed(codex_bucket(95), self.week(100), at=NOW + 1200)
        # Hours of readings without the week, over and under the limit, with a long gap.
        for hours, used in ((1, 95), (2, 5), (4, 96), (5, 5), (6, 95), (30, 5), (31, 97), (32, 5)):
            self.feed(codex_bucket(used, resets_in=(hours + 3) * 3600), at=NOW + hours * 3600)
            with self.subTest(hours=hours):
                self.assertTrue(self.stopped())
        self.feed(codex_bucket(5, resets_in=WEEK + 5 * 3600), at=NOW + WEEK + 60)
        self.assertFalse(self.stopped())

    def test_a_used_up_short_window_that_starts_over_works_again(self):
        self.feed(codex_bucket(95), self.week(50))
        self.approve()
        self.feed(codex_bucket(100), self.week(60), at=NOW + 600)
        self.assertTrue(self.stopped())
        self.feed(codex_bucket(95, resets_in=6 * 3600), self.week(61), at=NOW + 3700)
        self.assertFalse(self.stopped())

    def test_a_window_that_started_over_forgets_the_earlier_100(self):
        self.feed(codex_bucket(100), self.week(95))
        self.feed(codex_bucket(95, resets_in=6 * 3600), self.week(95), at=NOW + 3700)
        self.approve()
        self.feed(codex_bucket(95, resets_in=6 * 3600), self.week(95), at=NOW + 4300)
        self.assertFalse(self.stopped())

    def test_it_is_refused_when_nothing_is_left(self):
        self.feed(codex_bucket(100))
        with self.assertRaisesRegex(one_yes.ApprovalError, "cost money"):
            self.request()

    def test_a_used_up_week_is_remembered_after_a_long_sleep(self):
        self.feed(codex_bucket(50), self.week(100))
        # Asleep for longer than a stop lasts. The new readings leave the week out.
        for hours in (5, 5.2):
            self.feed(codex_bucket(95, resets_in=10 * 3600), at=NOW + hours * 3600)
            with self.assertRaisesRegex(one_yes.ApprovalError, "cost money"):
                self.request()
        # A yes given for something else meets the same memory.
        with self.router._db() as db:
            db.execute("INSERT INTO ceiling_approvals VALUES('codex',?,?,'test')", (NOW + WEEK, self.clock.now))
        self.feed(codex_bucket(95, resets_in=10 * 3600), at=NOW + 5.4 * 3600)
        self.assertTrue(self.stopped())

    def test_the_limit_is_back_before_the_yes_ends_even_with_no_readings(self):
        self.feed(codex_bucket(95))
        end = self.approve()["until"]
        self.feed(codex_bucket(95), self.week(96), at=NOW + 600)
        self.assertFalse(self.stopped())
        (self.snaps / "codex.json").unlink()
        self.pass_at(end - 1200)
        self.assertFalse(self.stopped())
        for after in (-300, 3600, 5 * 3600, 30 * 3600):
            self.pass_at(end + after)
            with self.subTest(after=after):
                self.assertTrue(self.stopped())
        self.pass_at(NOW + WEEK + 700)
        self.assertFalse(self.stopped())

    def test_nothing_is_remembered_against_a_service_that_never_had_a_yes(self):
        self.feed(codex_bucket(20), self.week(100))
        self.feed(codex_bucket(20, resets_in=10 * 3600), at=NOW + 5 * 3600)
        self.assertFalse(self.stopped())

    def test_a_stop_from_memory_ends_when_the_week_starts_over(self):
        self.feed(codex_bucket(95), self.week(95))
        self.approve()
        self.feed(codex_bucket(95), self.week(100), at=NOW + 600)
        self.feed(codex_bucket(95, resets_in=10 * 3600), at=NOW + 6 * 3600)
        self.assertTrue(self.stopped())
        self.feed(codex_bucket(20, resets_in=11 * 3600), codex_bucket(
            1, scope="secondary", window_minutes=10080, resets_in=WEEK + 6 * 3600), at=NOW + 6.2 * 3600)
        self.assertFalse(self.stopped())

    def test_a_reading_repeated_after_the_yes_ended_still_counts(self):
        self.feed(codex_bucket(95))
        end = self.approve()["until"]
        self.feed(codex_bucket(95), self.week(95), at=end - 700)
        self.assertFalse(self.stopped())
        self.pass_at(end + 60)  # The same file, read again.
        (self.snaps / "codex.json").unlink()
        self.pass_at(end + 5 * 3600)
        self.assertTrue(self.stopped())

    def test_a_damaged_memory_reads_as_none(self):
        good = {"key": "a", "resets_at": NOW + 60, "used_percent": 5, "seen_at": NOW}
        for saved in ("null", "7", "{", '{"a": 1}', "[1, null]", "[" * 100_000, b"\xff",
                      json.dumps([good | {"used_percent": 500}]), json.dumps([good | {"seen_at": None}]), json.dumps([good | {"seen_at": 10 ** 310}])):
            with self.subTest(saved=saved[:20]):
                self.router.save_usage_windows("codex", saved)
                self.assertEqual(capacity_feed.last_windows(self.router, "codex", NOW), [])
                self.feed(codex_bucket(95))
                self.assertTrue(self.stopped())
        self.assertEqual(len(capacity_feed.last_windows(self.router, "codex", NOW)), 1)

    def test_a_yes_does_not_change_what_the_administrator_override_holds(self):
        self.feed(codex_bucket(95), self.week(95))
        self.approve()
        self.feed(codex_bucket(95), self.week(95), at=NOW + 600)
        self.assertFalse(self.stopped())
        override = {"expires_at": NOW + 9000}
        with mock.patch.object(capacity_feed.ceiling_override, "active_override", return_value=override):
            self.feed(codex_bucket(5), at=NOW + 1200)
        self.assertIsNone(self.router.ceiling_suspension("codex"))

    def test_a_yes_that_ended_changes_nothing_later(self):
        self.feed(codex_bucket(95))
        end = self.approve()["until"]
        self.feed(codex_bucket(20, resets_in=6 * 3600), self.week(100), at=end + 600)
        self.assertTrue(self.stopped())
        # As with no yes at all, the stop runs out if nothing supports it.
        self.feed(codex_bucket(20, resets_in=12 * 3600), at=end + 6 * 3600)
        self.assertFalse(self.stopped())

    def test_the_administrator_override_still_restores_the_limit(self):
        self.feed(codex_bucket(95), self.week(40))
        end = self.approve()["until"]
        self.assertGreater(end, NOW + WEEK - 60)
        override = {"expires_at": NOW + 7200}
        with mock.patch.object(capacity_feed.ceiling_override, "active_override", return_value=override):
            self.feed(codex_bucket(95), self.week(95), at=NOW + 600)
        self.assertEqual({one["key"] for one in json.loads(self.router.ceiling_suspension("codex")["causes"])},
                         {one["key"] for one in capacity_feed.last_windows(self.router, "codex", NOW + 600)})

    def test_a_refusal_by_the_service_itself_is_not_lifted(self):
        self.feed(codex_bucket(95))
        self.approve()
        self.clock.now = NOW + 60
        self.router.record_refusal(CapacityObservation(
            route="codex", observed_at=NOW + 60, fresh_until=NOW + 3600, available=False, source="provider:refused"),
            causes="[]")
        self.feed(codex_bucket(95), at=NOW + 600)
        self.assertTrue(self.stopped())

    def test_a_refusal_by_the_service_itself_is_not_offered_for_a_yes(self):
        self.router.record_refusal(CapacityObservation(
            route="codex", observed_at=NOW, fresh_until=NOW + 3600, available=False, source="provider:refused"),
            causes="[]")
        with self.assertRaisesRegex(one_yes.ApprovalError, "not stopped by your usage limit"):
            self.request()
        self.feed(codex_bucket(95))
        with self.assertRaises(one_yes.ApprovalError):
            self.request()

    def test_what_was_shown_must_still_be_true(self):
        self.feed(codex_bucket(95))
        service, until = json.loads(self.request()["seen"])
        for seen in ("0" * 64, "[]", "null", "7", json.dumps(["claude", until]), json.dumps([service, until + WEEK]),
                     json.dumps([service, until - 3600]), json.dumps([service, float("nan")]),
                     json.dumps([service, None])):
            with self.subTest(seen=seen), self.assertRaisesRegex(one_yes.ApprovalError, "changed after"):
                self.confirm(seen)
        self.assertIsNone(self.router.ceiling_approved_until("codex", NOW))

    def test_a_reset_time_that_moves_a_little_keeps_the_yes_and_the_earlier_end(self):
        self.feed(codex_bucket(95))
        shown = self.request()
        self.feed(codex_bucket(96, resets_in=3665))
        self.assertEqual(self.confirm(shown["seen"])["until"], shown["until"])

    def test_a_short_window_starting_over_leaves_the_same_question(self):
        self.feed(codex_bucket(20), self.week(95))
        shown = self.request()
        self.feed(codex_bucket(1, resets_in=6 * 3600), self.week(95), at=NOW + 3700)
        self.assertEqual(self.confirm(shown["seen"])["until"], shown["until"])

    def test_nothing_to_approve_below_the_limit_or_twice(self):
        self.feed(codex_bucket(10))
        with self.assertRaises(one_yes.ApprovalError):
            self.request()
        self.feed(codex_bucket(95))
        self.approve()
        with self.assertRaisesRegex(one_yes.ApprovalError, "already has your yes"):
            self.request()

    def test_the_first_of_two_open_questions_stands(self):
        self.feed(codex_bucket(95))
        shown = self.request()
        self.approve()
        with mock.patch.object(one_yes, "limit_request", return_value=dict(shown)), \
                self.assertRaisesRegex(one_yes.ApprovalError, "a moment ago"):
            self.confirm(shown["seen"])

    def test_a_damaged_approval_is_ignored_and_not_overwritten(self):
        for field, value in (("until", NOW + 400 * 24 * 3600), ("until", "soon"), ("approved_at", "x"),
                             ("approved_at", NOW + 1800), ("approval_ref", "")):
            with self.subTest(field=field, value=value):
                self.clock.now = NOW
                self.db = str(self.root / f"{field}-{value}.sqlite3")
                self.router = StageRouter(self.db, clock=self.clock)
                self.feed(codex_bucket(95))
                self.approve()
                with self.router._db() as db:
                    db.execute(f"UPDATE ceiling_approvals SET {field}=?", (value,))
                self.feed(codex_bucket(95), at=NOW + 600)
                self.assertTrue(self.stopped())
                with self.assertRaises(one_yes.ApprovalError):
                    self.approve()
                with self.router._db() as db:
                    self.assertEqual(db.execute(f"SELECT {field} FROM ceiling_approvals").fetchone()[0], value)

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_database_others_can_change_holds_no_approval(self):
        self.feed(codex_bucket(95))
        for path in (self.db, self.root):
            os.chmod(path, 0o777)
            with self.subTest(path=path), self.assertRaises(one_yes.ApprovalError):
                self.approve()
            os.chmod(path, 0o700)
        self.approve()
        os.chmod(self.db, 0o666)
        self.feed(codex_bucket(95), at=NOW + 600)
        self.assertTrue(self.stopped())

    def test_a_hard_linked_database_holds_no_approval(self):
        self.feed(codex_bucket(95))
        self.approve()
        os.link(self.db, self.root / "backup.sqlite3")
        self.assertIsNone(self.router.ceiling_approved_until("codex", NOW))

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_side_file_others_can_change_holds_no_approval(self):
        self.feed(codex_bucket(95))
        with contextlib.closing(sqlite3.connect(self.db)) as held:
            held.execute("SELECT * FROM ceiling_approvals").fetchall()
            self.approve()  # Stays in the side file while ``held`` is open.
            self.assertIsNotNone(self.router.ceiling_approved_until("codex", NOW))
            os.chmod(self.db + "-wal", 0o666)
            self.assertIsNone(self.router.ceiling_approved_until("codex", NOW))

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_restored_side_file_others_can_change_brings_no_approval(self):
        self.feed(codex_bucket(95))
        restored = self.root / "restored"
        restored.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(self.db)) as held:
            held.execute("SELECT * FROM ceiling_approvals").fetchall()
            self.approve()
            copies = [(Path(self.db + end).name, Path(self.db + end).read_bytes()) for end in ("", "-wal")]

        def restore(mode):
            for name, content in copies:
                (restored / name).unlink(missing_ok=True)
                (restored / name).write_bytes(content)
                os.chmod(restored / name, mode if name.endswith("-wal") else 0o600)
            return str(restored / copies[0][0])
        openers = {"feeder": StageRouter, "worker": lambda path: StageRouter(path, existing_only=True).report(),
                   "gate": lambda path: gate._write_presence("codex", path, NOW)}
        for name, opener in openers.items():
            for mode, kept in ((0o600, True), (0o666, False)):
                with self.subTest(name, mode=mode):
                    path = restore(mode)
                    opener(path)
                    self.assertFalse(os.path.exists(path + "-wal"))
                    router = StageRouter(path, read_only=True)
                    self.assertEqual(router.ceiling_approved_until("codex", NOW) is not None, kept)

    def test_a_log_line_cut_short_does_not_swallow_the_next(self):
        self.feed(codex_bucket(95))
        folder = self.root / "approvals"
        folder.mkdir(mode=0o700)
        log = folder / "log.jsonl"
        log.write_bytes(b'{"kind": "lim')
        os.chmod(log, 0o600)
        self.approve()
        lines = log.read_bytes().split(b"\n")
        self.assertEqual((lines[0], len(lines), lines[2]), (b'{"kind": "lim', 3, b""))
        self.assertEqual(json.loads(lines[1])["service"], "codex")

    @unittest.skipUnless(os.name == "nt", "Windows permissions")
    def test_a_database_file_shared_on_windows_holds_no_approval(self):
        self.feed(codex_bucket(95))
        self.approve()
        self.assertIsNotNone(self.router.ceiling_approved_until("codex", NOW))
        subprocess.run(["icacls", self.db, "/grant", "*S-1-5-32-545:(M)"], check=True, capture_output=True)
        self.assertIsNone(self.router.ceiling_approved_until("codex", NOW))

    def test_a_log_that_is_linked_or_shared_is_refused_untouched(self):
        self.feed(codex_bucket(95))
        folder, other = self.root / "approvals", self.root / "other"
        folder.mkdir(mode=0o700)
        other.write_text("mine", encoding="utf-8")
        log = folder / "log.jsonl"
        os.link(other, log)
        with self.assertRaisesRegex(one_yes.ApprovalError, "log of your approvals"):
            self.approve()
        self.assertEqual(other.read_text(encoding="utf-8"), "mine")
        if os.name != "nt":
            log.unlink()
            log.write_text("", encoding="utf-8")
            os.chmod(log, 0o666)
            with self.assertRaisesRegex(one_yes.ApprovalError, "log of your approvals"):
                self.approve()
        self.assertIsNone(self.router.ceiling_approved_until("codex", NOW))

    def test_it_is_logged(self):
        self.feed(codex_bucket(95))
        self.approve()
        [line] = (self.root / one_yes.LOG_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual((json.loads(line)["kind"], json.loads(line)["service"]), ("limit", "codex"))


class TerminalTests(ProjectCase):
    def run_admin(self, *argv, answer="", terminal=True):
        config = types.SimpleNamespace(state_root=self.root, capacity_db=self.root / "capacity.sqlite3")
        stdin = io.StringIO(answer)
        stdin.isatty = lambda: terminal
        out = io.StringIO()
        with mock.patch.object(admin.drift, "discover_config", return_value="x"), \
                mock.patch.object(admin.orchestration_config, "load", return_value=config), \
                mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out):
            return admin.main(list(argv)), out.getvalue()

    def test_only_an_answer_typed_at_a_terminal_counts(self):
        for answer, terminal, code in (("own\n", False, 2), ("yes\n", True, 1), ("", True, 1)):
            with self.subTest(answer=answer, terminal=terminal):
                self.assertEqual(self.run_admin("approve-project", str(self.repo), answer=answer,
                                                terminal=terminal)[0], code)
                self.assertEqual(self.access().rule, "none")
        code, out = self.run_admin("approve-project", str(self.repo), answer="own\n")
        self.assertEqual((code, self.access().rule), (0, "approved"))
        self.assertIn(ascii(str(self.repo)), out)

    def test_list_and_take_back(self):
        self.run_admin("approve-project", str(self.repo), answer="own\n")
        self.assertIn(f"own: {ascii(str(self.repo))}", self.run_admin("approvals")[1])
        self.assertEqual(self.run_admin("approvals", "--forget", str(self.repo))[0], 0)
        self.assertIn("No projects", self.run_admin("approvals")[1])

    def test_a_limit(self):
        database = self.root / "capacity.sqlite3"
        router = StageRouter(database)
        now = router.clock()
        router.record_refusal(CapacityObservation(
            route="codex", observed_at=now - 1, fresh_until=now + 3600, available=False,
            source=capacity_feed.FEED_SOURCE),
            causes=json.dumps([{"key": "codex|primary|codex|300", "resets_at": now + 3600, "used_percent": 95}]))
        self.assertEqual(self.run_admin("approve-limit", "codex", answer="no\n")[0], 1)
        self.assertIsNone(router.ceiling_approved_until("codex", now))
        code, out = self.run_admin("approve-limit", "codex", answer="yes\n")
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(router.ceiling_approved_until("codex", now + 2))


if __name__ == "__main__":
    unittest.main()
