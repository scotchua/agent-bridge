"""Certified file path and policy checks, and guard configuration tests."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


def setUpModule():
    global _gate_environment
    clean = {key: value for key, value in os.environ.items()
             if key not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
    _gate_environment = mock.patch.dict(os.environ, clean, clear=True)
    _gate_environment.start()


def tearDownModule():
    _gate_environment.stop()

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge import store  # noqa: E402
from agent_bridge.orchestration import autoroute, delegation_verify, gate, localfirst, mcp  # noqa: E402


class GlobMatchingTests(unittest.TestCase):
    def test_double_star_crosses_directories_single_star_does_not(self):
        cases = [
            ("**/*.log", "app.log", True),
            ("**/*.log", "sub/dir/app.log", True),
            ("**/*.log", "app.logx", False),
            ("**/*.log", "app.txt", False),
            ("**/logs/**", "logs/x", True),
            ("**/logs/**", "a/b/logs/x/y", True),
            ("**/logs/**", "logs", False),
            ("test-output/**", "test-output/foo.txt", True),
            ("test-output/**", "other/foo.txt", False),
            ("*.log", "sub/app.log", False),
            ("*.log", "app.log", True),
            ("a?c.log", "abc.log", True),
            ("a?c.log", "a/c.log", False),
        ]
        for glob, path, expected in cases:
            with self.subTest(glob=glob, path=path):
                self.assertEqual(bool(localfirst.compile_glob(glob).match(path)), expected)

    def test_not_purepath_match_because_it_disagrees_across_python_versions(self):
        """Documents why this project does not use pathlib for this.

        ``pathlib.PurePath.match``'s ``**`` handling changed between the two
        Python versions this project's own CI matrix runs
        (``.github/workflows/tests.yml``: 3.11 and 3.13). A regex compiled
        by this module gives the identical verdict on both, which this test
        pins down for the interpreter actually running it rather than
        asserting anything about the other one.
        """
        self.assertTrue(localfirst.compile_glob("**/*.log").match("a/b/app.log"))
        self.assertTrue(localfirst.compile_glob("**/*.log").match("app.log"))

    def test_a_symlink_that_escapes_the_repository_never_matches(self):
        with tempfile.TemporaryDirectory() as base:
            repo = os.path.join(base, "repo")
            outside = os.path.join(base, "outside")
            os.makedirs(repo)
            os.makedirs(outside)
            target = os.path.join(outside, "secret.log")
            open(target, "w").close()
            link = os.path.join(repo, "logs.log")
            try:
                os.symlink(target, link)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not creatable on this account")
            # The realpath of the link resolves outside repo_root: matches_any
            # is handed that resolved path, exactly as the gate would after
            # following the link, and it must refuse to match.
            resolved = os.path.realpath(link)
            self.assertFalse(localfirst.matches_any(resolved, repo, ("**/*.log",)))

    def test_a_windows_cross_drive_path_never_matches_rather_than_raising(self):
        """Found by adversarial review: on Windows, ntpath.relpath raises
        ValueError for two paths on different drives ("path is on mount
        'D:', start on mount 'C:'") instead of returning a path starting
        with "..". A symlink or junction onto a second drive makes this an
        ordinary occurrence, not a hypothetical, and matches_any's own
        contract ("a path that resolves outside repo_root never matches")
        must hold for that signal exactly as it does for the ordinary one.
        Simulated here with the real exception os.path.relpath raises,
        since this sandbox has no second drive to reproduce it against
        natively.
        """
        from unittest import mock
        with mock.patch("agent_bridge.orchestration.localfirst.os.path.relpath",
                        side_effect=ValueError("path is on mount 'D:', start on mount 'C:'")):
            self.assertFalse(localfirst.matches_any(
                "D:\\other\\file.log", "C:\\repo", ("**/*.log",)))
        # relative_posix_path itself still raises: matches_any is the layer
        # that promises "never matches", not every caller of the helper.
        with mock.patch("agent_bridge.orchestration.localfirst.os.path.relpath",
                        side_effect=ValueError("cross-drive")):
            with self.assertRaises(ValueError):
                localfirst.relative_posix_path("D:\\other\\file.log", "C:\\repo")

    def test_an_invalid_pattern_is_refused_by_name(self):
        with self.assertRaises(localfirst.GlobError):
            localfirst.compile_glob("")
        with self.assertRaises(localfirst.GlobError):
            localfirst.compile_glob("bad\x00pattern")


# --------------------------------------------------------- window arithmetic


class UnderAnyTests(unittest.TestCase):
    """Found by adversarial review: mcp._under_any resolved both sides with
    realpath but dropped os.path.normcase, repeating the exact gap
    gate._under was already hardened against (REVIEW-HISTORY.md finding
    59). os.path.realpath alone does not normalise case for a path
    component that does not yet exist on disk, which several of the
    protected paths (SQLite -wal/-shm sidecars, most plausibly) usually
    are not yet."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_an_exact_root_and_a_path_inside_it_both_match(self):
        root = self.base / "state"
        root.mkdir()
        target = root / "routing" / "file.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}", encoding="utf-8")
        self.assertTrue(mcp._under_any(str(root), (str(root),)))
        self.assertTrue(mcp._under_any(str(target), (str(root),)))

    def test_a_path_outside_every_root_does_not_match(self):
        root = self.base / "state"
        root.mkdir()
        outside = self.base / "elsewhere.json"
        outside.write_text("{}", encoding="utf-8")
        self.assertFalse(mcp._under_any(str(outside), (str(root),)))

    def test_a_root_with_different_case_still_matches_when_normcase_folds_it(self):
        """os.path.normcase is a no-op on POSIX, so this simulates the
        Windows behaviour it exists for by patching normcase to fold case,
        the same technique used elsewhere in this suite (mocking
        os.path.relpath's Windows-only cross-drive ValueError) for a
        platform difference this sandbox cannot produce natively."""
        root = self.base / "State"
        root.mkdir()
        target = root / "file.json"
        target.write_text("{}", encoding="utf-8")
        with mock.patch("agent_bridge.orchestration.mcp.os.path.normcase",
                        side_effect=lambda value: value.lower()):
            self.assertTrue(mcp._under_any(str(target).replace("State", "state"),
                                           (str(root).replace("State", "STATE"),)))

    def test_empty_and_falsy_roots_are_skipped(self):
        self.assertFalse(mcp._under_any(str(self.base), ("", None)))


# -------------------------------------------------------------- policy parsing


class LocalFirstPolicyParsingTests(unittest.TestCase):
    def test_absent_local_first_parses_as_every_default_and_disabled(self):
        policy = autoroute.parse_policy({"version": 1, "repos": {}})
        self.assertFalse(policy.local_first.enabled)
        self.assertEqual(policy.local_first.digest_max_output_chars, 4_000)

    def test_saved_policy_ignores_retired_keys(self):
        with tempfile.TemporaryDirectory() as state:
            path = autoroute.policy_path(state)
            store.atomic_write_json(path, {"version": 1, "local_first": {
                "enabled": True, "digest_max_output_chars": 2000,
                "latency_budget_seconds": 45, "read_gate_min_bytes": 5000,
                "calibration_max_age_days": 10, "digest_grace_seconds": 300,
                "executor_liveness_seconds": 30, "default_globs": ["**/*.out"],
                "inline_output_router": True,
            }})
            policy = autoroute.load_policy(state)
            self.assertEqual(policy.local_first, autoroute.LocalFirstConfig(True, 2000))

    def test_an_unknown_local_first_key_fails_closed(self):
        with self.assertRaises(autoroute.PolicyError):
            autoroute.parse_policy({"version": 1, "repos": {},
                                    "local_first": {"enabled": True, "bogus": 1}})

    def test_local_first_must_be_an_object(self):
        with self.assertRaises(autoroute.PolicyError):
            autoroute.parse_policy({"version": 1, "repos": {}, "local_first": []})

    def test_enabled_must_be_a_bool(self):
        with self.assertRaises(autoroute.PolicyError):
            autoroute.parse_policy({"version": 1, "repos": {},
                                    "local_first": {"enabled": "true"}})

    def test_mechanical_globs_on_a_repo_entry(self):
        document = {"version": 1, "repos": {"/abs/repo": {
            "classification": "internal_nonclient", "allowed_routes": ["claude"],
            "mechanical_ok": True, "mechanical_globs": ["**/*.log", "**/*.log"]}}}
        policy = autoroute.parse_policy(document)
        self.assertEqual(policy.repos["/abs/repo"].mechanical_globs, ("**/*.log",))

    def test_mechanical_globs_must_be_non_empty_strings(self):
        for bad in ([1], [""], "not-a-list"):
            with self.subTest(bad=bad):
                with self.assertRaises(autoroute.PolicyError):
                    autoroute.parse_policy({"version": 1, "repos": {"/abs/repo": {
                        "mechanical_globs": bad}}})

    def test_an_unknown_repo_key_still_fails_closed_with_mechanical_globs_present(self):
        with self.assertRaises(autoroute.PolicyError):
            autoroute.parse_policy({"version": 1, "repos": {"/abs/repo": {
                "mechanical_globs": ["**/*.log"], "unknown_field": 1}}})

    def test_the_shipped_scaffold_parses_and_is_inert(self):
        """onboard._routing_policy_scaffold, exercised without importing onboard
        (which pulls in a lot more than this test needs): the same shape,
        constructed the same way, must parse and must not enable anything."""
        document = {"version": autoroute.POLICY_VERSION, "prefer": [],
                   "declared_available": [], "local_first": {"enabled": False},
                   "max_local_load_ratio": autoroute.DEFAULT_MAX_LOCAL_LOAD, "repos": {}}
        policy = autoroute.parse_policy(document)
        self.assertFalse(policy.local_first.enabled)
        self.assertEqual(policy.repos, {})


class ProtectedLauncherTests(unittest.TestCase):
    """The bridge's own state-changing launchers must be refused to a covered
    client through the protected-path rule, and nothing else must start
    matching just because these patterns were added."""

    def setUp(self):
        lookup = mock.patch.object(gate, "_process_parent", side_effect=OSError("test process table"))
        lookup.start()
        self.addCleanup(lookup.stop)

    def test_the_verify_launcher_is_classified_as_a_write(self):
        for command in (
            "./bin/agent-bridge-orchestration-verify --config x --callers codex,claude --out y",
            "bin/agent-bridge-orchestration-verify calibrate --config x",
            "/home/user/agent-bridge/bin/agent-bridge-orchestration-verify.cmd --config x",
        ):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command))

    def test_the_capacity_feed_launcher_is_classified_as_a_write(self):
        """It writes trusted refusals, so a covered client may not run it,
        not even as a dry run, by launcher path, Windows spelling or ``-m``."""
        for command in (
            "./bin/agent-bridge-capacity-feed --config x --snapshot-dir y --ceiling-percent 90",
            "bin/agent-bridge-capacity-feed --config x --snapshot-dir y --ceiling-percent 90 --dry-run",
            "C:\\bridge\\bin\\Agent-Bridge-Capacity-Feed.CMD --config x",
            "python3 -P -m agent_bridge.orchestration.capacity_feed --config x",
            # A quoted path, or a name run straight into a separator.
            '"./bin/agent-bridge-capacity-feed" --config x',
            "'bin/agent-bridge-capacity-feed' --config x",
            "agent-bridge-capacity-feed;",
            "(agent-bridge-capacity-feed)",
            "python -m agent_bridge.orchestration.capacity_feed;",
            "sh -c 'python3 -m agent_bridge.orchestration.capacity_feed'",
            '"./bin/agent-bridge-orchestration-verify" --config x',
            "python3 -m agent_bridge.orchestration.delegation_verify&& true",
            # Shell quoting the program never sees (review round 2).
            'python -m "agent_bridge.orchestration.capacity_feed"',
            'python "-m" agent_bridge.orchestration.capacity_feed',
            "python -m agent_bridge.orchestration.capacity_fee''d --config x",
            "python -m agent_bridge.orchestration.capacity\\_feed",
            "python3 -m 'agent_bridge.orchestration.delegation_verify' --config x",
            'python "-m" agent_bridge.orchestration.delegation_verify',
            "./bin/agent-bridge-capacity-fe''ed --config x",
            '"./bin/agent-bridge-gate-hook" "install" --config x',
            # ``-m`` sharing a word with other flags, or with the module.
            "python3 -Pm agent_bridge.orchestration.capacity_feed",
            "python3 -magent_bridge.orchestration.capacity_feed",
            "python3 -Im agent_bridge.orchestration.delegation_verify",
        ):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command))
        self.assertFalse(gate.shell_writes("grep -n capacity_feed docs/DELEGATION-GATE.md"))
        # The quote-stripped pass is for the launchers only: a quoted
        # ``"tee"`` is still a search string, not the ``tee`` command.
        self.assertFalse(gate.shell_writes('grep -n "tee" docs/DELEGATION-GATE.md'))
        self.assertFalse(gate.shell_writes("cat bin/agent-bridge-capacity-feed-notes.md"))

    def test_gate_hook_install_is_a_write_but_report_and_audit_are_not(self):
        self.assertTrue(gate.shell_writes(
            "./bin/agent-bridge-gate-hook install --root . --config x --apply"))
        self.assertTrue(gate.shell_writes("bin/agent-bridge-gate-hook.cmd install --config x"))
        self.assertFalse(gate.shell_writes("./bin/agent-bridge-gate-hook report --config x"))
        self.assertFalse(gate.shell_writes("./bin/agent-bridge-gate-hook audit --config x --json"))

    def test_onboard_apply_is_a_write_but_onboard_plan_is_not(self):
        self.assertTrue(gate.shell_writes(
            "python setup_bridge.py onboard apply --answers a.json --candidate c.json"))
        self.assertTrue(gate.shell_writes("python3 setup_bridge.py onboard apply --answers a.json"))
        self.assertFalse(gate.shell_writes("python setup_bridge.py onboard plan --answers a.json"))

    def test_the_launcher_patterns_are_case_insensitive_on_windows_spellings(self):
        """Found by adversarial review: NTFS is case-insensitive and
        case-preserving, so a Windows invocation spelled in a different case
        is the same file and must be recognised as one, the same lesson
        docs/REVIEW-HISTORY.md finding 57 already drew for the del/move/ren
        write verbs and the PowerShell cmdlets. The first assertion is the
        one that matters most: agent-bridge-orchestration-verify is meant to
        be blocked outright, so a case mismatch there was a total bypass of
        that block, not merely a narrower one."""
        self.assertTrue(gate.shell_writes(
            "./bin/Agent-Bridge-Orchestration-Verify.cmd calibrate --config x"))
        self.assertTrue(gate.shell_writes(
            "./bin/AGENT-BRIDGE-GATE-HOOK.CMD Install --root . --config x --apply"))
        self.assertTrue(gate.shell_writes(
            "python Setup_Bridge.py Onboard Apply --answers a.json"))
        self.assertTrue(gate.shell_writes(
            "./bin/AGENT-BRIDGE-SETUP.CMD onboard apply --answers a.json"))
        # And the read-only subcommands stay reads regardless of case.
        self.assertFalse(gate.shell_writes("./bin/Agent-Bridge-Gate-Hook Report --config x"))

    def test_the_module_invoked_directly_with_python_dash_m_is_also_protected(self):
        """Found by adversarial review: every one of the four launcher
        patterns above matches only the launcher SCRIPT's own filename.
        orchestration/delegation_verify.py and orchestration/gate.py are
        ordinary modules with their own __main__ guard, exactly like the
        scripts that exec into them (bin/agent-bridge-gate-hook itself runs
        `exec "$PY" -P -m agent_bridge.orchestration.gate "$@"`), so
        `python3 -m agent_bridge.orchestration.delegation_verify --config
        ... --callers ... --out ...` reaches the exact same main() the
        launcher does while matching none of the filename-based patterns at
        all. Measured live: this was allowed and unlogged
        (shell_read_only_heuristic) for the full live-verification path,
        which makes real, cost-incurring provider calls, not merely for
        calibrate."""
        self.assertTrue(gate.shell_writes(
            "python3 -m agent_bridge.orchestration.delegation_verify calibrate --config x"))
        self.assertTrue(gate.shell_writes(
            "python3 -m agent_bridge.orchestration.delegation_verify --config x "
            "--callers codex,claude --out y"))
        self.assertTrue(gate.shell_writes(
            "python -m agent_bridge.orchestration.gate install --root . --config x --apply"))
        # Case-insensitive here too, for the same reason as the launcher names.
        self.assertTrue(gate.shell_writes(
            "PYTHON3 -M AGENT_BRIDGE.ORCHESTRATION.DELEGATION_VERIFY --config x "
            "--callers codex --out y"))
        # report/audit stay reads via -m, exactly as via the launcher script,
        # and bare hook mode (no subcommand at all, what the installed hook
        # actually runs) is not a write either.
        self.assertFalse(gate.shell_writes(
            "python3 -m agent_bridge.orchestration.gate report --config x"))
        self.assertFalse(gate.shell_writes(
            "python3 -m agent_bridge.orchestration.gate audit --config x --json"))
        self.assertFalse(gate.shell_writes(
            "python3 -m agent_bridge.orchestration.gate --client claude --config x"))

    def test_reading_a_launcher_that_requires_a_second_word_stays_a_read(self):
        """gate-hook and onboard-apply both require a second word ("install",
        "onboard apply") elsewhere in the command, so merely naming the
        launcher file to read its source, with neither word present, is
        unaffected."""
        self.assertFalse(gate.shell_writes("cat bin/agent-bridge-gate-hook"))
        self.assertFalse(gate.shell_writes("grep -n foo setup_bridge.py"))

    def test_reading_the_verify_launcher_is_a_read(self):
        """The verify launcher is blocked outright regardless of subcommand
        (design section 2.4), so its pattern has no second word to require.
        Commands are parsed with argument boundaries, so that applies to
        running it, not to naming its file as a reader's argument."""
        for command in (
            "less bin/agent-bridge-orchestration-verify",
            "cat ./bin/agent-bridge-orchestration-verify",
            "head -5 bin/agent-bridge-orchestration-verify",
            "grep -n PY bin/agent-bridge-orchestration-verify",
            "git log -- bin/agent-bridge-orchestration-verify",
        ):
            with self.subTest(command=command):
                self.assertFalse(gate.shell_writes(command))

    def test_a_reader_told_to_run_a_program_is_not_a_read(self):
        """Readers such as ``rg`` and ``git grep`` have options that execute
        a program. That program is judged as a command, so neither a
        launcher nor a plain write verb becomes a read by being run that
        way, however the option is spelled."""
        launcher = "agent-bridge-orchestration-verify"
        for command in (
            f"rg --pre {launcher} foo .",
            f"rg --pre={launcher} foo .",
            f"rg.exe --pre {launcher} foo .",
            f"rg --hostname-bin {launcher} foo .",
            f"cat x | rg --pre {launcher} foo",
            f"git grep -O{launcher} foo",
            f"git grep -nO{launcher} foo",
            f"git grep --open-files-in-pager={launcher} foo",
            f"git grep --open={launcher} foo",
            f"git -C sub grep -O{launcher} foo",
            f"git --no-pager grep -O{launcher} foo",
            f"git difftool -y -x {launcher}",
            f"git difftool --extcmd={launcher}",
            f"git difftool -yx{launcher}",
            f"git --attr-source HEAD grep -O{launcher} foo",
            f"git bisect run {launcher}",
            f"git ls-remote --upload-pack={launcher} .",
            f"git ls-remote --u {launcher} .",
            f"git archive --remote=. --exe={launcher} HEAD",
            f"less '+10!{launcher}' x",
            f"less '+#{launcher}' x",
            f"more -p '!{launcher}' x",
            f"rg --pre ./bin/{launcher} foo .",
            f"less '+!{launcher}' x",
            f"less '++!{launcher}' x",
            f"less '+|^{launcher}' x",
            f"more '+!{launcher}' x",
            f"bat --pager {launcher} x",
            f"bat --pager={launcher} x",
            "rg --pre rm foo .",
            "git bisect run rm x",
            "git difftool -x 'rm -f' HEAD",
            "bat --pager 'rm x' y",
            "bat --pager=rm y",
            "rg --pre=rm foo .",
            "rg --pre=/bin/rm foo .",
            "git grep -Orm foo",
            "git difftool -x 'rm' HEAD",
            "git difftool --extcmd=rm",
            "git bisect run /bin/rm x",
            "less '+!rm -f a' x",
            "less -p foo '+!rm x' notes",
            "less -Nkkeys rm",
            "less --lesskey-src=keys rm",
            "rg -Fn --pre rm foo",
            "rg -e foo --pre rm .",
            "git bisect run sh -c 'rm x'",
        ):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command))
                self.assertIsNone(gate._shell_write_targets(command, "/work"))

    def test_a_reader_running_a_program_does_not_hide_another_write(self):
        """The conservative scan flags neither ``git -c`` nor ``/bin/rm``, so
        it must add to the precise check rather than replace it."""
        for command in (
            "git -c a=b grep -Ofoo x",
            "git -ca=b difftool",
            "git --exec-path=/x bisect run foo",
            "rg --pre foo x; git -c a=b log",
            "rg --pre foo x > out",
            "/bin/rm foo && bat --pager less x",
            "rm.exe foo && bat --pager less x",
        ):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command))

    def test_ordinary_uses_of_those_readers_stay_reads(self):
        for command in (
            "rg foo .",
            "rg --pretty rm .",
            "rg --pre-glob '*.gz' 'tee x' .",
            "git grep rm",
            "git grep -n 'rm x' -- src",
            "git -C sub grep 'rm x'",
            "git log --grep='bisect run rm x'",
            "git bisect log",
            "less +10 rm",
            "less '+/rm x' notes",
            "less '+/rm|mv' notes",
            "less '+/# rm' notes",
            "less '+/!rm' notes",
            "less -p '!rm x' notes",
            "less -p '+!rm x' notes",
            "less -Np '+!rm x' notes",
            "less -pcheck rm",
            "less -twork rm",
            "grep 'rm x' notes | less -pcheck",
            "rg -Fe --pre rm",
            "rg -A 3 -ie --pre rm",
            "git grep -eTODO -e rm",
            "git grep -e -Orm -e rm",
            "git grep -- -Orm rm",
            "git grep -A2 -Bn rm",
            "rg -- --pre rm",
            "rg -e --pre rm",
            "git bisect view -- run rm",
            "git ls-remote --exit-code origin",
            "bat --pager less notes",
            "git grep -O foo",
            "bat --paging never rm",
            "git ls-remote origin",
        ):
            with self.subTest(command=command):
                self.assertFalse(gate.shell_writes(command))

    def test_the_full_gate_denies_a_write_naming_the_config_as_protected(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            os.makedirs(os.path.join(state, "routing"))
            config_path = os.path.join(base, "orchestration.json")
            store.atomic_write_json(config_path, {"state_root": state,
                                                  "capacity_db": os.path.join(state, "capacity.sqlite3")})
            repo = os.path.join(base, "repo")
            os.makedirs(os.path.join(repo, ".git"))
            protected = gate.protected_paths(state, config_path, os.path.join(base, "home"))
            decision = gate.judge(
                "claude", "Bash",
                {"command": f"./bin/agent-bridge-gate-hook install --config {config_path} --apply"},
                repo, state_root=state, protected=protected)
            self.assertEqual(decision.permission, "deny")
            self.assertEqual(decision.code, "gate_state_protected")

    def test_local_queue_databases_and_heartbeat_join_protected_paths(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            local_queue = os.path.join(base, "local-queue")
            os.makedirs(local_queue)
            protected = gate.protected_paths(state, None, os.path.join(base, "home"),
                                             local_queue_root=local_queue)
            expected = {
                os.path.realpath(os.path.join(local_queue, "localq.sqlite3")),
                os.path.realpath(os.path.join(local_queue, "routing.sqlite3")),
                os.path.realpath(os.path.join(local_queue, "runtime-state.json")),
            }
            self.assertTrue(expected.issubset(set(protected)))

    def test_protected_paths_without_local_queue_root_is_unchanged(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            without = gate.protected_paths(state, None, os.path.join(base, "home"))
            with_empty = gate.protected_paths(state, None, os.path.join(base, "home"),
                                              local_queue_root=None)
            self.assertEqual(without, with_empty)


# ------------------------------------------------------- gate_paths_from_config


class GatePathsFromConfigTests(unittest.TestCase):
    def test_returns_a_default_local_queue_root_when_the_config_omits_it(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            config_path = os.path.join(base, "orchestration.json")
            store.atomic_write_json(config_path, {"state_root": state,
                                                  "capacity_db": os.path.join(state, "capacity.sqlite3")})
            state_root, _, local_queue_root = \
                gate.gate_paths_from_config(config_path)
            self.assertEqual(state_root, state)
            self.assertEqual(local_queue_root, os.path.join(state, "local-queue"))

    def test_returns_the_configured_local_queue_root_when_present(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            custom = os.path.join(base, "elsewhere", "queue")
            config_path = os.path.join(base, "orchestration.json")
            store.atomic_write_json(config_path, {"state_root": state,
                                                  "capacity_db": os.path.join(state, "capacity.sqlite3"),
                                                  "local_queue_root": custom})
            _, _, local_queue_root = gate.gate_paths_from_config(config_path)
            self.assertEqual(local_queue_root, custom)

    def test_a_non_string_worker_executable_is_refused(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            config_path = os.path.join(base, "orchestration.json")
            store.atomic_write_json(config_path, {"state_root": state,
                                                  "capacity_db": os.path.join(state, "capacity.sqlite3"),
                                                  "worker_executable": 7})
            with self.assertRaises(ValueError):
                gate.gate_paths_from_config(config_path)

    def test_state_root_from_config_is_unaffected_by_the_third_value(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            config_path = os.path.join(base, "orchestration.json")
            store.atomic_write_json(config_path, {"state_root": state,
                                                  "capacity_db": os.path.join(state, "capacity.sqlite3")})
            self.assertEqual(gate.state_root_from_config(config_path), state)


if __name__ == "__main__":
    unittest.main()
