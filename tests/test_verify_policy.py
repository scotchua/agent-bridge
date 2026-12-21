"""The verification-command policy shared by both harnesses and the queue."""

import os
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge.execution import claude_task, codex_task, verify_policy
from agent_bridge.execution.verify_policy import VerifyPolicyError, check_verify_argv


class MacOSVerificationProfileTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS verification launcher")
    def test_broker_fakes_run_without_python_or_provider_on_path(self):
        from harness import Sandbox
        from agent_bridge import preflight
        from agent_bridge.execution.verification_diagnostics import JOB_VERIFICATION_MARKER

        with mock.patch.dict(os.environ, {JOB_VERIFICATION_MARKER: "1", "PATH": ""}):
            sandbox = Sandbox()
            try:
                for peer in ("codex", "claude"):
                    self.assertTrue(preflight.check_peer(sandbox.cfg, peer)["version_pinned"])
            finally:
                sandbox.cleanup()

    def test_developer_selection_allowlist_and_environment(self):
        fallback = Path("/Library/Developer/CommandLineTools")
        xcode = Path("/Applications/Xcode.app/Contents/Developer")
        custom = Path("/Library/Developer/Tools")
        escape = Path("/Applications/Escape.app/Contents/Developer")
        targets = {escape: Path("/Users"), custom: custom, xcode: xcode, fallback: fallback}

        def resolve(path, *, strict=False):
            return targets.get(path, path)

        with mock.patch.dict(os.environ, {"DEVELOPER_DIR": "/Users"}), \
             mock.patch.object(Path, "resolve", resolve), mock.patch.object(Path, "is_dir", return_value=True):
            for output in ("/", "/Users", "/private", "/Applications", str(escape),
                           "/Applications/A.app/B.app/Contents/Developer", str(xcode), str(custom)):
                with self.subTest(output=output), mock.patch.object(
                        verify_policy.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=output+"\n")) as run:
                    self.assertEqual(verify_policy.macos_developer_dir(),
                                     Path(output) if Path(output) in (xcode, custom) else fallback)
                    self.assertNotIn("DEVELOPER_DIR", run.call_args.kwargs["env"])
            for failure in (OSError(), mock.Mock(returncode=1, stdout=str(xcode))):
                with mock.patch.object(verify_policy.subprocess, "run", side_effect=[failure]):
                    self.assertEqual(verify_policy.macos_developer_dir(), fallback)
            targets[custom] = targets[fallback] = Path("/Users")
            with mock.patch.object(verify_policy.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=str(custom))):
                self.assertIsNone(verify_policy.macos_developer_dir())

    def test_missing_developer_tools_add_no_grant(self):
        with mock.patch.object(verify_policy.subprocess, "run", side_effect=OSError), \
             mock.patch.object(Path, "resolve", side_effect=FileNotFoundError):
            self.assertIsNone(verify_policy.macos_developer_dir())
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(verify_policy, "macos_developer_dir", return_value=None), \
             mock.patch.object(verify_policy, "APPLE_PRIVATE_FRAMEWORKS", Path(tmp) / "missing"):
            roots = []
            env = verify_policy.macos_verification_env(
                {"PATH": "/usr/bin", "DEVELOPER_DIR": "/Users"}, Path(tmp), roots)
            self.assertEqual(roots, [])
            self.assertNotIn("DEVELOPER_DIR", env)
            self.assertEqual(env["PATH"], "/usr/bin")

    def test_git_exec_path_sanitizes_environment_and_rejects_broad_paths(self):
        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.dict(os.environ, {"HOME": str(Path(tmp) / "home")}),
              mock.patch.object(Path, "home", return_value=Path(tmp) / "home")):
            root = Path(tmp).resolve()
            helpers = root / "tools" / "libexec" / "git-core"
            helpers.mkdir(parents=True)
            repo, source, home = root / "tree", root / "source" / "repo", root / "home"
            developer = root / "developer"
            child = developer / "child"
            protected = [path / "git-core" for path in (repo, source, home)]
            for directory in [child, root / "opt", *protected]:
                directory.mkdir(parents=True)
            env = {"GIT_EXEC_PATH": "/Users", "GIT_DIR": "bad", "HOME": str(home),
                   "PATH": "bad", "LANG": "C", "LC_ALL": "C"}
            git = root / "tools" / "git"
            git.touch()
            for output in (helpers, child, *protected, root / "opt", root, source.parent, home,
                           Path.home(), git, root / "missing", "relative", "/Users", "/private",
                           "/Volumes", "/opt", "/"):
                with (self.subTest(output=output),
                      mock.patch.object(verify_policy, "macos_developer_dir", return_value=developer),
                      mock.patch.object(verify_policy.subprocess, "run",
                                        return_value=mock.Mock(returncode=0, stdout=str(output))) as run):
                    self.assertEqual(verify_policy.git_exec_path(git, repo, env, source_repo=source),
                                     output if output in (helpers, child) else None)
                    self.assertEqual(run.call_args.args[0], [str(git), "--exec-path"])
                    self.assertEqual(run.call_args.kwargs["cwd"], "/")
                    self.assertEqual(run.call_args.kwargs["timeout"], 5)
                    self.assertEqual(run.call_args.kwargs["env"], {
                        "PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C",
                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    })
            self.assertEqual(env["GIT_EXEC_PATH"], "/Users")

    def test_tool_selection_and_sandbox_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            developer = root / "developer"
            tools = developer / "usr" / "bin"
            tools.mkdir(parents=True)
            for name in ("git", "python3"):
                (tools / name).touch(mode=0o755)
            for relative in ("libexec/git-core", "share/git-core/templates"):
                (tools.parent / relative).mkdir(parents=True)

            def find(argv, **kwargs):
                self.assertEqual(argv[:2], ["/usr/bin/xcrun", "--find"])
                self.assertEqual(kwargs["cwd"], "/")
                self.assertEqual(kwargs["timeout"], 5)
                self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "DEVELOPER_DIR": str(developer)})
                return mock.Mock(returncode=0, stdout=str(tools / argv[-1]) + "\n")

            original = {"PATH": "/usr/bin", "DEVELOPER_DIR": "/Users", "xcrun_db": "/outside"}
            for lane in (claude_task, codex_task):
                tree = root / "tree"
                tree.mkdir(exist_ok=True)
                scratch = root / lane.__name__
                with (self.subTest(lane=lane.__name__),
                      mock.patch.object(verify_policy, "macos_developer_dir", return_value=developer),
                      mock.patch.object(verify_policy.subprocess, "run", side_effect=find),
                      mock.patch.object(verify_policy, "git_exec_path", return_value=None),
                      mock.patch.object(lane, "_git_bin", return_value=tools / "git"),
                      mock.patch.object(lane, "_run") as run):
                    lane._sandbox_exec_confined([sys.executable], tree, scratch, original, 1,
                                                lane.hostenv.MACOS_CONFINEMENT)
                    self.assertEqual(run.call_args.args[0][-1], sys.executable)
                    env = run.call_args.kwargs["env"]
                    self.assertEqual(env["DEVELOPER_DIR"], str(developer))
                    self.assertEqual(env["PATH"].split(os.pathsep), [str(scratch / "bin"), "/usr/bin"])
                    self.assertEqual(Path(env["xcrun_db"]), scratch / "xcrun" / "xcrun_db")
                    self.assertTrue(Path(env["xcrun_db"]).parent.is_dir())
                    for name in ("git", "python3"):
                        self.assertEqual((scratch / "bin" / name).resolve(), tools / name)
                    for relative in ("libexec/git-core", "share/git-core/templates"):
                        self.assertEqual((scratch / relative).resolve(), tools.parent / relative)
            self.assertEqual(original["xcrun_db"], "/outside")

    def test_developer_tool_lookup_rejects_escape_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            developer = root / "developer"
            developer.mkdir()
            outside = root / "git"
            outside.touch(mode=0o755)
            link = developer / "git"
            link.symlink_to(outside)
            with mock.patch.object(verify_policy.subprocess, "run", side_effect=[
                    mock.Mock(returncode=0, stdout=str(link)), subprocess.TimeoutExpired("xcrun", 5)]):
                self.assertIsNone(verify_policy.sandbox_developer_tools(developer, root))
            self.assertFalse((root / "bin").exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox required")
    def test_nested_sandbox_runs_developer_tools(self):
        sandbox = codex_task.hostenv.SANDBOX_EXEC
        if not Path(sandbox).is_file():
            self.skipTest("sandbox-exec unavailable")
        probe = subprocess.run([sandbox, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                               capture_output=True, text=True, timeout=5)
        if probe.returncode and ("Operation not permitted" in probe.stderr or "Permission denied" in probe.stderr):
            self.skipTest("nested sandbox-exec unavailable: " + probe.stderr.strip())
        self.assertEqual(probe.returncode, 0, probe.stderr)
        script = """
import subprocess
for prefix in ("", "/usr/bin/"):
    subprocess.run([prefix + "git", "init", "-q"], check=True)
    subprocess.run([prefix + "python3", "-c", "pass"], check=True)
"""
        for lane in (claude_task, codex_task):
            with self.subTest(lane=lane.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tree = root / "tree"
                tree.mkdir()
                result = lane._sandbox_exec_confined(
                    [sys.executable, "-c", script], tree, root / "scratch", {"PATH": "/usr/bin:/bin"},
                    60, lane.hostenv.MACOS_CONFINEMENT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(b"couldn't create cache file", result.stderr)

    def test_apple_frameworks_symlink_is_not_granted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            with mock.patch.object(verify_policy, "APPLE_PRIVATE_FRAMEWORKS", link), \
                 mock.patch.object(verify_policy, "macos_developer_dir", return_value=None):
                roots = []
                verify_policy.macos_verification_env({}, root, roots)
            self.assertEqual(roots, [])

    def test_apple_frameworks_profile_grant(self):
        for lane in (claude_task, codex_task):
            with self.subTest(lane=lane.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tree = root / "tree"
                tree.mkdir()
                frameworks = root / "frameworks"
                frameworks.mkdir()
                with mock.patch.object(verify_policy, "APPLE_PRIVATE_FRAMEWORKS", frameworks), \
                     mock.patch.object(verify_policy, "macos_developer_dir", return_value=None), \
                     mock.patch.object(verify_policy, "git_exec_path", return_value=None), \
                     mock.patch.object(lane, "_run"):
                    lane._sandbox_exec_confined([sys.executable], tree, root / "scratch", {},
                                                1, lane.hostenv.MACOS_CONFINEMENT)
                profile = (root / "scratch" / "verify.sb").read_text()
                read = next(line for line in profile.splitlines() if line.startswith("(allow file-read-data"))
                write = next(line for line in profile.splitlines() if line.startswith("(allow file-write"))
                self.assertIn(f'(subpath {json.dumps(str(frameworks))})', read)
                self.assertNotIn(json.dumps(str(frameworks)), write)

    def test_developer_directory_is_read_only(self):
        for lane in (claude_task, codex_task):
            with self.subTest(lane=lane.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tree = root / "tree"
                tree.mkdir()
                developer = Path("/Applications/DeveloperTest.app/Contents/Developer")
                git = root / "tools" / "git"
                with mock.patch.object(verify_policy, "macos_developer_dir", return_value=developer), \
                     mock.patch.object(verify_policy, "sandbox_developer_tools", return_value=None), \
                     mock.patch.object(verify_policy, "git_exec_path", return_value=root / "git-core"), \
                     mock.patch.object(lane, "_git_bin", return_value=git), mock.patch.object(lane, "_run"):
                    lane._sandbox_exec_confined([sys.executable], tree, root / "scratch", dict(os.environ),
                                                1, lane.hostenv.MACOS_CONFINEMENT)
                profile = (root / "scratch" / "verify.sb").read_text()
                read_rule = next(line for line in profile.splitlines() if line.startswith("(allow file-read-data"))
                write_rule = next(line for line in profile.splitlines() if line.startswith("(allow file-write"))
                def quoted(path):
                    return json.dumps(str(path), ensure_ascii=False)
                self.assertIn(f'(subpath {quoted(developer)})', read_rule)
                self.assertIn(f'(subpath {quoted(developer.parent.parent)})', read_rule)
                self.assertNotIn(f'(subpath {quoted(developer.parent)})', read_rule)
                self.assertIn('(literal "/Library/Preferences/com.apple.dt.Xcode.plist")', read_rule)
                self.assertNotIn('(subpath "/Library/Preferences")', read_rule)
                self.assertNotIn('(literal "/Library/Preferences/com.apple.dt.Xcode.plist")', write_rule)
                self.assertIn(f'(literal {quoted(git.resolve())})', read_rule)
                self.assertIn(f'(subpath {quoted(root / "git-core")})', read_rule)
                self.assertNotIn(quoted(root / "git-core"), write_rule)
                self.assertNotIn(quoted(developer), write_rule)
                self.assertNotIn(quoted(developer.parent.parent), write_rule)
                self.assertNotIn('(subpath "/Applications")', read_rule)
                self.assertNotIn("xcrun_db", write_rule)
                self.assertNotIn(quoted(git.resolve()), write_rule)
                self.assertIn("(deny network*)", profile)


class BareNameTests(unittest.TestCase):
    def test_paths_are_not_bare_names_on_either_platform(self):
        for program in ("tools/pytest", "tools\\pytest"):
            with self.subTest(program=program):
                self.assertFalse(verify_policy._bare_name(program))


class CheckVerifyArgvBoundaryTests(unittest.TestCase):
    def test_outer_container_must_be_a_list(self):
        with self.assertRaisesRegex(VerifyPolicyError, verify_policy.MESSAGE_SHAPE):
            check_verify_argv((["pytest"],))

    def test_python_module_boundary(self):
        for module in ("pytest", "unittest"):
            with self.subTest(module=module):
                command = ["python3", "-m", module]
                self.assertEqual(check_verify_argv([command]), [command])
        with self.assertRaisesRegex(VerifyPolicyError, verify_policy.MESSAGE_PYTHON):
            check_verify_argv([["python3", "-m"]])


class VerifyPolicyTests(unittest.TestCase):
    def test_claude_is_limited_to_plugin_test(self):
        command = ["claude", "plugin", "test", "x"]
        self.assertEqual(check_verify_argv([command]), [command])
        for rejected in (["claude"], ["claude", "-p"],
                         ["claude", "plugin", "install"],
                         ["claude", "--flag", "plugin", "test", "x"],
                         ["claude", "--x", "plugin", "test"]):
            with self.subTest(command=rejected), self.assertRaises(VerifyPolicyError) as caught:
                check_verify_argv([rejected])
            self.assertEqual(str(caught.exception), verify_policy.MESSAGE_PROGRAM)

    def test_the_repository_s_own_test_runner_is_permitted(self):
        # Job d8e5763d in the live queue asked for exactly this and failed as
        # a bare TaskError: the harness allowed only pytest.
        commands = [["python3", "-m", "unittest", "discover", "-s", "tests",
                     "-p", "test_execution_dispatcher.py"]]
        self.assertEqual(check_verify_argv(commands), commands)
        self.assertEqual(check_verify_argv([["python", "-m", "pytest", "-q"]]),
                         [["python", "-m", "pytest", "-q"]])

    def test_the_returned_commands_are_copies(self):
        commands = [["git", "status"]]
        checked = check_verify_argv(commands)
        checked[0].append("--porcelain")
        self.assertEqual(commands, [["git", "status"]])

    def test_refusals_carry_fixed_messages(self):
        cases = {
            "not a list": verify_policy.MESSAGE_SHAPE,
            "shape": verify_policy.MESSAGE_SHAPE,
            "sh": verify_policy.MESSAGE_PROGRAM,
            "path": verify_policy.MESSAGE_PROGRAM,
            "windows path": verify_policy.MESSAGE_PROGRAM,
            "python -c": verify_policy.MESSAGE_PYTHON,
            "python script": verify_policy.MESSAGE_PYTHON,
            "python -m other": verify_policy.MESSAGE_PYTHON,
            "git push": verify_policy.MESSAGE_GIT,
            "git alone": verify_policy.MESSAGE_GIT,
            "newline": verify_policy.MESSAGE_CONTROL,
        }
        inputs = {
            "not a list": "pytest",
            "shape": [["pytest", ""]],
            "sh": [["sh", "-c", "touch escaped"]],
            "path": [["/usr/bin/test", "-e", "x"]],
            "windows path": [["C:\\tools\\pytest.exe"]],
            "python -c": [["python3", "-c", "print(1)"]],
            "python script": [["python3", "setup.py", "test"]],
            "python -m other": [["python", "-m", "http.server"]],
            "git push": [["git", "push"]],
            "git alone": [["git"]],
            "newline": [["pytest", "-k", "a\nb"]],
        }
        for label, message in cases.items():
            with self.subTest(label), self.assertRaises(VerifyPolicyError) as caught:
                check_verify_argv(inputs[label])
            self.assertEqual(str(caught.exception), message)

    def test_emptiness_is_left_to_the_caller(self):
        self.assertEqual(check_verify_argv([]), [])

    def test_both_harnesses_use_this_policy_and_nothing_wider(self):
        for harness in (claude_task, codex_task):
            with self.subTest(harness.__name__):
                self.assertIs(harness.ALLOWED_VERIFY_PROGRAMS,
                              verify_policy.ALLOWED_VERIFY_PROGRAMS)
                with self.assertRaises(harness.TaskError) as caught:
                    harness._verify_argv([["python3", "-c", "print(1)"]])
                self.assertEqual(str(caught.exception), verify_policy.MESSAGE_PYTHON)
                unittest_run = [["python3", "-m", "unittest", "-q"]]
                self.assertEqual(harness._verify_argv(unittest_run), unittest_run)


class VerificationDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.path = self.repo / verify_policy.DEFAULT_FILE
        self.checks = [["python3", "-m", "unittest", "discover", "-s", "tests"]]

    def write(self, commands):
        self.path.write_text(json.dumps({"verify_argv": commands}), encoding="utf-8")

    def test_omitted_and_empty_commands_resolve_the_repo_default(self):
        self.write(self.checks)
        for value in (None, []):
            self.assertEqual(verify_policy.resolve_verification(self.repo, value), (self.checks, "repo", 300))

    def test_no_default_is_visible(self):
        self.assertEqual(verify_policy.resolve_verification(self.repo, None), ([], "none", 300))

    def test_explicit_commands_win_even_over_an_invalid_default_file(self):
        self.path.write_text("invalid", encoding="utf-8")
        self.assertEqual(verify_policy.resolve_verification(self.repo, self.checks), (self.checks, "explicit", 300))

    def test_repo_timeout_is_bounded_and_explicit_timeout_wins(self):
        for timeout in (0, 3601, True, "600"):
            self.path.write_text(json.dumps({"verify_argv": self.checks, "verify_timeout_seconds": timeout}))
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                verify_policy.resolve_verification(self.repo, None)
        self.path.write_text(json.dumps({"verify_argv": self.checks, "verify_timeout_seconds": 1800}))
        self.assertEqual(verify_policy.resolve_verification(self.repo, None), (self.checks, "repo", 1800))
        self.assertEqual(verify_policy.resolve_verification(self.repo, None, timeout=60), (self.checks, "repo", 60))
        self.assertEqual(verify_policy.resolve_verification(self.repo, self.checks), (self.checks, "explicit", 300))

    def test_defaults_cannot_relax_the_command_policy_or_silently_disable_tests(self):
        for value in ([], [["sh", "-c", "exit 0"]], [["python3", "tests/test_suite.py"]],
                      [["python3", "-c", "print(1)"]], [["git", "push"]], [["pytest", "bad\narg"]]):
            with self.subTest(value=value):
                self.write(value)
                with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                    verify_policy.resolve_verification(self.repo, None)
        for value in ("bad json", "[]", '{"verify_argv": [], "env": {}}', " " * (64 * 1024 + 1)):
            self.path.write_text(value, encoding="utf-8")
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                verify_policy.resolve_verification(self.repo, None)

    def test_unreadable_default_is_refused(self):
        with mock.patch.object(Path, "open", side_effect=PermissionError):
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_unreadable"):
                verify_policy.resolve_verification(self.repo, None)

    def test_repository_defaults_are_policy_valid_and_bounded(self):
        repo = Path(__file__).resolve().parents[1]
        checks, source, timeout = verify_policy.resolve_verification(repo, None)
        self.assertEqual(source, "repo")
        self.assertEqual(timeout, 600)
        modules = ["bridge_verify", "test_checkpoint", "test_codex_task", "test_execution_dispatcher",
                   "test_localq_intake", "test_output_router", "test_system_acceptance",
                   "test_verify_policy", "test_automatic_delegation_e2e", "test_local_status",
                   "test_drift", "test_onboard", "test_local_worker", "test_work_split"]
        self.assertEqual(checks, [["python3", "-m", "unittest", "discover", "-s", "tests",
                                   "-p", name + ".py"] for name in modules])
        loader = unittest.TestLoader()
        suite = loader.discover(str(repo / "tests"), pattern="bridge_verify.py")
        self.assertFalse(loader.errors)
        self.assertEqual(suite.countTestCases(), 1)
        # test_local_first has a known failure on main. Keep running that
        # module in the full checks, outside this green dispatch default.
        import bridge_verify
        completed = mock.Mock(returncode=0)
        with mock.patch.object(bridge_verify.subprocess, "run", return_value=completed) as run:
            bridge_verify.BrokerSuite("test_broker_suite").test_broker_suite()
        self.assertEqual(run.call_args.args[0], [sys.executable, str(repo / "tests" / "test_suite.py")])
        completed.returncode = 1
        with mock.patch.object(bridge_verify.subprocess, "run", return_value=completed), self.assertRaises(AssertionError):
            bridge_verify.BrokerSuite("test_broker_suite").test_broker_suite()

    def test_verification_environment_uses_portable_repo_paths_and_removes_pytest_injection(self):
        env = codex_task._verification_env({"PATH": "synthetic", "PYTEST_ADDOPTS": "--override", "PYTHONPATH": "outside"})
        self.assertEqual(env["PYTHONPATH"], os.pathsep.join(("src", "tests")))
        self.assertNotIn("PYTEST_ADDOPTS", env)

if __name__ == "__main__":
    unittest.main()
