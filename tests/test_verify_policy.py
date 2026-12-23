"""The verification policy shared by the provider harnesses and the queue."""

import os
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import platform_support
from agent_bridge.execution import claude_task, codex_task, job_source, verify_policy
from agent_bridge.execution.verify_policy import VerifyPolicyError, check_verify_argv
from git_fixture import commit_all, head_commit, make_git_repo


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


@unittest.skipIf(os.name == "nt", "Homebrew is not on Windows")
class HomebrewPythonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.brew = Path(tmp.name).resolve() / "homebrew"
        self.cellar = self.brew / "Cellar"
        self.python = self.cellar / "python@3.12/3.12.16_1/Frameworks/Python.framework/Versions/3.12"
        self.python.mkdir(parents=True)

    def package(self, name, keg=None):
        keg = keg or self.cellar / name / "3.6.4"
        (keg / "lib").mkdir(parents=True, exist_ok=True)
        (self.brew / "opt").mkdir(exist_ok=True)
        (self.brew / "opt" / name).symlink_to(keg, target_is_directory=True)
        return keg / "lib"

    def roots(self, prefix):
        with mock.patch.object(verify_policy, "HOMEBREW", self.brew), \
             mock.patch.object(verify_policy.sys, "base_prefix", str(prefix)):
            return verify_policy.homebrew_python_read_roots()

    def test_normal_layout_adds_that_python_and_its_named_libraries_only(self):
        sqlite, openssl3, openssl4 = map(self.package, ("sqlite", "openssl@3", "openssl@4"))
        for name in ("node", "openssl", "openssl@4-private", "openssl@x"):
            self.package(name)
        opt_python = self.brew / "opt" / "python@3.12"
        opt_python.symlink_to(self.cellar / "python@3.12/3.12.16_1", target_is_directory=True)
        prefix = opt_python / "Frameworks/Python.framework/Versions/3.12"
        self.assertEqual(self.roots(prefix), [self.python, sqlite, openssl3, openssl4])

    def test_a_library_link_that_leads_elsewhere_adds_nothing(self):
        self.package("openssl@3", self.brew.parent / "private")
        self.package("openssl@4", self.cellar / "openssl@3" / "3.6.4")
        self.package("xz", self.cellar)
        self.package("sqlite", self.cellar / "node" / "24.1")
        self.assertEqual(self.roots(self.python), [self.python])

    def test_python_from_anywhere_else_adds_nothing(self):
        for prefix in ("/usr", "/Library/Frameworks/Python.framework/Versions/3.14", str(self.brew) + "-other",
                       str(self.brew.parent)):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.roots(prefix), [])

    def test_unusual_homebrew_python_is_refused_in_plain_words(self):
        for prefix in (self.brew, self.cellar, self.cellar / "python@3.12", self.cellar / "python@3.12/3.12.16_1",
                       self.python.parent, self.python.with_name("3.13"), self.python / "lib",
                       self.brew / "Caskroom/miniconda/base",
                       self.cellar / "python@3.12/.hidden/Frameworks/Python.framework/Versions/3.12"):
            with self.subTest(prefix=prefix), self.assertRaises(VerifyPolicyError) as caught:
                self.roots(prefix)
            self.assertIn("Install Python from python.org", str(caught.exception))

    def test_lanes_report_the_refusal_and_leave_other_programs_alone(self):
        refused = mock.Mock(side_effect=VerifyPolicyError(verify_policy.MESSAGE_HOMEBREW_PYTHON))
        for lane in (claude_task, codex_task):
            for index, command in enumerate(([sys.executable], ["git", "status"], ["npm", "test"])):
                with self.subTest(lane=lane.__name__, command=command), tempfile.TemporaryDirectory() as tmp, \
                     mock.patch.object(verify_policy, "homebrew_python_read_roots", refused), \
                     mock.patch.object(verify_policy, "macos_developer_dir", return_value=None), \
                     mock.patch.object(verify_policy, "git_exec_path", return_value=None), \
                     mock.patch.object(lane, "_run") as run:
                    root = Path(tmp).resolve()
                    (root / "tree").mkdir()
                    arguments = (command, root / "tree", root / "scratch", {}, 1, lane.hostenv.MACOS_CONFINEMENT)
                    if index:
                        lane._sandbox_exec_confined(*arguments)
                        run.assert_called_once()
                    else:
                        with self.assertRaisesRegex(lane.TaskError, "python.org"):
                            lane._sandbox_exec_confined(*arguments)
                        run.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox required")
    def test_real_homebrew_python_runs_tests_and_stays_walled_in(self):
        pythons = sorted(Path("/opt/homebrew/opt").glob("python@3.*/bin/python3.*[0-9]"))
        if not pythons:
            self.skipTest("Homebrew Python is not installed")
        sandbox = codex_task.hostenv.SANDBOX_EXEC
        if subprocess.run([sandbox, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True).returncode:
            self.skipTest("nested sandbox-exec unavailable")
        outside = "/opt/homebrew/bin/brew"
        inner = ("import ctypes, decimal, hashlib, lzma, sqlite3, ssl, unittest\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_reads(self):\n"
                 f"        self.assertRaises(PermissionError, open, {outside!r})\n")
        outer = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_bridge.execution import claude_task, codex_task
for lane in (claude_task, codex_task):
    result = lane._sandbox_exec_confined([sys.executable, "-m", "unittest", "test_inner"], Path(sys.argv[2]),
                                         Path(sys.argv[2]).parent / lane.__name__, {"PATH": "/usr/bin:/bin"}, 60,
                                         lane.hostenv.MACOS_CONFINEMENT)
    assert result.returncode == 0, (result.returncode, result.stderr)
"""
        source = str(Path(verify_policy.__file__).resolve().parents[2])
        self.assertTrue(Path(outside).is_file())
        for python in pythons:
            for kind in ("direct", "venv", "copied venv"):
                with self.subTest(python=python.name, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    (root / "tree").mkdir()
                    (root / "tree" / "test_inner.py").write_text(inner, encoding="utf-8")
                    program = python
                    if kind != "direct":
                        subprocess.run([python, "-m", "venv", "--without-pip",
                                        "--copies" if kind == "copied venv" else "--symlinks", root / "venv"], check=True)
                        program = root / "venv" / "bin" / "python3"
                    done = subprocess.run([program, "-c", outer, source, root / "tree"], capture_output=True, text=True)
                    self.assertEqual(done.returncode, 0, done.stderr)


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
        self.repo = make_git_repo(Path(self.temp.name) / "repo")
        self.path = self.repo / verify_policy.DEFAULT_FILE
        self.checks = [["python3", "-m", "unittest", "discover", "-s", "tests"]]

    def commit(self, text):
        self.path.write_text(text, encoding="utf-8")
        return commit_all(self.repo)

    def write(self, commands):
        return self.commit(json.dumps({"verify_argv": commands}))

    def resolve(self, commands=None, *, commit=None, **kwargs):
        return verify_policy.resolve_verification(
            self.repo, commands, commit=commit or head_commit(self.repo), **kwargs)

    def test_omitted_and_empty_commands_resolve_the_repo_default(self):
        self.write(self.checks)
        for value in (None, []):
            self.assertEqual(self.resolve(value), (self.checks, "repo", 300))

    def test_no_default_is_visible(self):
        self.assertEqual(self.resolve(), ([], "none", 300))

    def test_explicit_commands_win_even_over_an_invalid_default_file(self):
        self.commit("invalid")
        self.assertEqual(self.resolve(self.checks), (self.checks, "explicit", 300))

    def test_explicit_commands_never_read_the_default(self):
        self.write([["git", "status"]])
        with mock.patch.object(job_source, "read_committed_file") as read:
            self.assertEqual(verify_policy.resolve_verification(self.repo, self.checks, commit=None),
                             (self.checks, "explicit", 300))
            with self.assertRaisesRegex(VerifyPolicyError, verify_policy.MESSAGE_PROGRAM):
                verify_policy.resolve_verification(self.repo, [["sh", "-c", "exit 0"]], commit=None)
        read.assert_not_called()

    def test_a_missing_commit_refuses_instead_of_reading_the_working_tree(self):
        self.write(self.checks)
        with self.assertRaisesRegex(VerifyPolicyError, "verification_default_unreadable"):
            verify_policy.resolve_verification(self.repo, None, commit=None)

    def test_base_that_predates_the_default_has_none(self):
        base = head_commit(self.repo)
        self.write(self.checks)
        self.assertEqual(self.resolve(commit=base), ([], "none", 300))
        self.assertEqual(self.resolve(commit=base, timeout=60), ([], "none", 60))

    def test_only_the_base_commit_supplies_the_default(self):
        base = self.commit(json.dumps({"verify_argv": self.checks, "verify_timeout_seconds": 700}))
        self.commit(json.dumps({"verify_argv": [["git", "status"]], "verify_timeout_seconds": 800}))
        for text in (json.dumps({"verify_argv": [["git", "diff"]]}), "invalid"):
            self.path.write_text(text, encoding="utf-8")
            self.assertEqual(self.resolve(commit=base), (self.checks, "repo", 700))
        # Staging the edit changes nothing either.
        subprocess.run(["git", "add", self.path.name], cwd=self.repo, check=True)
        self.assertEqual(self.resolve(commit=base), (self.checks, "repo", 700))

    def test_working_tree_presence_does_not_matter(self):
        self.path.write_text(json.dumps({"verify_argv": self.checks}), encoding="utf-8")
        self.assertEqual(self.resolve(), ([], "none", 300))
        commit_all(self.repo)
        self.path.unlink()
        self.assertEqual(self.resolve(), (self.checks, "repo", 300))

    def test_only_a_regular_file_at_the_base_is_accepted(self):
        self.path.mkdir()
        (self.path / "nested.json").write_text("{}", encoding="utf-8")
        commit = commit_all(self.repo)
        with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
            self.resolve(commit=commit)

    def test_symlink_at_the_base_is_refused(self):
        platform_support.require_symlinks(self)
        (self.repo / "real.json").write_text(json.dumps({"verify_argv": self.checks}), encoding="utf-8")
        self.path.symlink_to("real.json")
        commit = commit_all(self.repo)
        with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
            self.resolve(commit=commit)

    def test_oversize_default_is_refused_before_its_content_is_read(self):
        commit = self.commit(" " * (64 * 1024 + 1))
        real = job_source._run_git
        with mock.patch.object(job_source, "_run_git", side_effect=real) as run:
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                self.resolve(commit=commit)
        self.assertEqual([call.args[1] for call in run.call_args_list], ["ls-tree"])

    def test_repo_timeout_is_bounded_and_explicit_timeout_wins(self):
        for timeout in (0, 3601, True, "600"):
            self.commit(json.dumps({"verify_argv": self.checks, "verify_timeout_seconds": timeout}))
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                self.resolve()
        self.commit(json.dumps({"verify_argv": self.checks, "verify_timeout_seconds": 1800}))
        self.assertEqual(self.resolve(), (self.checks, "repo", 1800))
        self.assertEqual(self.resolve(timeout=60), (self.checks, "repo", 60))
        self.assertEqual(self.resolve(self.checks), (self.checks, "explicit", 300))

    def test_defaults_cannot_relax_the_command_policy_or_silently_disable_tests(self):
        for value in ([], [["sh", "-c", "exit 0"]], [["python3", "tests/test_suite.py"]],
                      [["python3", "-c", "print(1)"]], [["git", "push"]], [["pytest", "bad\narg"]]):
            with self.subTest(value=value):
                self.write(value)
                with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                    self.resolve()
        for value in ("bad json", "[]", '{"verify_argv": [], "env": {}}', " " * (64 * 1024 + 1)):
            self.commit(value)
            with self.assertRaisesRegex(VerifyPolicyError, "verification_default_invalid"):
                self.resolve()

    def test_a_git_failure_is_unreadable_and_never_absent(self):
        commit = self.write(self.checks)
        real = job_source._run_git
        for failing in ("ls-tree", "cat-file"):
            def run(cwd, *args, **kwargs):
                if args[0] == failing:
                    raise job_source.JobSourceError("job_source_git_failed")
                return real(cwd, *args, **kwargs)
            with self.subTest(failing=failing), mock.patch.object(job_source, "_run_git", side_effect=run):
                with self.assertRaisesRegex(VerifyPolicyError, "verification_default_unreadable"):
                    self.resolve(commit=commit)
        # The same holds for a real failure: a commit this repository lacks.
        with self.assertRaisesRegex(VerifyPolicyError, "verification_default_unreadable"):
            self.resolve(commit="0" * 39 + "1")

    def test_repository_defaults_are_policy_valid_and_bounded(self):
        repo = Path(__file__).resolve().parents[1]
        # This test runs inside verification, where the worktree's Git
        # metadata may be unreadable, so hand the policy the file's bytes.
        raw = (repo / verify_policy.DEFAULT_FILE).read_bytes()
        self.assertLessEqual(len(raw), verify_policy.DEFAULT_MAX_BYTES)
        with mock.patch.object(job_source, "read_committed_file", return_value=raw):
            checks, source, timeout = verify_policy.resolve_verification(repo, None, commit="base")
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
        with mock.patch.dict(os.environ, {"PYTEST_ADDOPTS": "--override", "PYTHONPATH": "outside"}):
            env = verify_policy.verification_env()
        self.assertEqual(env["PYTHONPATH"], os.pathsep.join(("src", "tests")))
        self.assertNotIn("PYTEST_ADDOPTS", env)

    def test_sandbox_environment_drops_provider_credential_settings(self):
        banned = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_HOME")
        env = verify_policy.sandbox_verification_env(
            {"PATH": "synthetic", **dict.fromkeys(banned, "synthetic")}, Path("scratch"))
        self.assertEqual(env["PATH"], "synthetic")
        self.assertFalse(set(banned).intersection(env))

    def test_windows_verification_environment_uses_system_variables_and_scratch_home(self):
        scratch = Path("scratch")
        system = {"SYSTEMROOT": "system", "COMSPEC": "shell", "PATHEXT": ".EXE"}
        with mock.patch.dict(os.environ, {**system, "USERPROFILE": "parent"}), \
             mock.patch.object(os, "name", "nt"), mock.patch.object(os, "pathsep", ";"):
            env = verify_policy.sandbox_verification_env(verify_policy.verification_env(), scratch)
        self.assertEqual({key: env[key] for key in system}, system)
        self.assertEqual(env["USERPROFILE"], str(scratch))
        self.assertEqual(env["PYTHONPATH"], "src;tests")


@unittest.skipUnless(os.name == "posix", "POSIX implementation harnesses")
class ProviderVerificationEnvironmentTests(unittest.TestCase):
    def test_verification_environment_and_consultation_startup(self):
        from test_codex_task import FAKE_CODEX_TEMPLATE
        from test_gemini_execution import FAKE_AGY_SCRIPT, _git, _init_repo
        from agent_bridge.execution import gemini_task, hostenv, verification_diagnostics

        banned = set(gemini_task.BANNED_ENV_KEYS) | {
            "AGENT_BRIDGE_DEPTH", "AGENT_BRIDGE_GEMINI_WORKTREE", "AGENT_BRIDGE_GEMINI_READONLY",
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
            "CODEX_HOME", "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN",
            "CLAUDE_SECURESTORAGE_CONFIG_DIR", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN", "AZURE_OPENAI_API_KEY", "GITHUB_TOKEN",
        }
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as patches:
            root = Path(tmp).resolve()
            home = root / "home"
            store = home / ".agent-bridge" / "claude-home"
            store.mkdir(mode=0o700, parents=True)
            patches.enter_context(mock.patch.dict(os.environ, {
                **dict.fromkeys(banned, "synthetic"),
                "HOME": str(home), "USERPROFILE": str(home),
            }))
            patches.enter_context(mock.patch.object(
                claude_task.claude_token, "child_auth_env",
                return_value={"CLAUDE_CODE_OAUTH_TOKEN": "synthetic"},
            ))
            patches.enter_context(mock.patch.object(codex_task.codex_promotion, "account_home", return_value=home))
            repo, _ = _init_repo(root)
            source = Path(__file__).resolve().parents[1]
            shutil.copytree(source / "src" / "agent_bridge", repo / "src" / "agent_bridge",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(source / "config" / "broker.json", repo / "broker.json")
            (repo / "test_consultation.py").write_text(r"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

class ConsultationTest(unittest.TestCase):
    def test_initialize(self):
        cfg = json.loads(Path("broker.json").read_text(encoding="utf-8"))
        scratch = Path(os.environ["HOME"])
        cfg["state_root"] = str(scratch / "state")
        config = scratch / "broker.json"
        config.write_text(json.dumps(cfg), encoding="utf-8")
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05"}}
        result = subprocess.run(
            [sys.executable, "-m", "agent_bridge.mcp_server", "--caller", "claude",
             "--config", str(config)],
            input=json.dumps(request) + "\n", text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("result", json.loads(result.stdout))
""", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "verification fixture")
            base = _git(repo, "rev-parse", "HEAD")
            brief = root / "brief.md"
            brief.write_text("Update the fixture.\n", encoding="utf-8")
            log = root / "gemini.jsonl"
            claude = root / "claude"
            claude.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in *\"auth status\"*) "
                "echo '{\"loggedIn\":true,\"authMethod\":\"claude.ai\",\"subscriptionType\":\"team\"}'; exit;; esac\n"
                "echo updated > app.py\necho '{\"result\":\"done\",\"is_error\":false}'\n",
                encoding="utf-8",
            )
            codex = root / "codex"
            codex.write_text(FAKE_CODEX_TEMPLATE.format(mode="ok", login="chatgpt", corrupt_target=None)
                             .replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1), encoding="utf-8")
            gemini = root / "gemini"
            gemini.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", str(log))
                              .replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1), encoding="utf-8")
            for executable in (claude, codex, gemini):
                executable.chmod(0o700)

            # Stub the OS launcher so this test needs no nested namespace.
            patches.enter_context(mock.patch.object(
                hostenv, "confinement", return_value=hostenv.LINUX_CONFINEMENT,
            ))
            patches.enter_context(mock.patch.object(
                hostenv, "confined_argv", side_effect=lambda command, **_: command,
            ))
            environments = []

            def capture(run):
                def run_and_record(argv, **kwargs):
                    child = kwargs["env"]
                    if verification_diagnostics.JOB_VERIFICATION_MARKER in child:
                        environments.append(child.copy())
                    return run(argv, **kwargs)
                return run_and_record

            for lane in (claude_task, codex_task):
                patches.enter_context(mock.patch.object(lane, "_run", side_effect=capture(lane._run)))
            common = dict(brief=brief, repo=repo, base=base, classification="synthetic",
                          verify_argv=[["python3", "-m", "unittest", "test_consultation"]])
            results = [
                claude_task.run_task(**common, task_root=root / "claude-tasks", claude_bin=claude,
                                     claude_config_dir=store, model="fake", effort="low"),
                codex_task.run_task(**common, task_root=root / "codex-tasks", codex_bin=codex,
                                    codex_home=root / "codex-home", model="default", reasoning_effort="low",
                                    promotion_dir=root / "promotion"),
                gemini_task.run_task(**common, task_root=root / "gemini-tasks", gemini_bin=gemini),
            ]
            for result in results:
                self.assertEqual(result["status"], "complete",
                                 (Path(result["job_dir"]) / "verify-1.stderr").read_text())
            self.assertEqual(json.loads(log.read_text())["depth"], "1")
            self.assertEqual(len(environments), 3)
            normalized = []
            for env in environments:
                self.assertFalse(banned.intersection(env))
                scratch = env["HOME"]
                for key in ("TMPDIR", "TMP", "TEMP"):
                    self.assertEqual(env[key], scratch)
                self.assertEqual(Path(env[verification_diagnostics.SKIP_RECORD_PATH]).parent, Path(scratch))
                normalized.append({key: value.replace(scratch, "<scratch>") for key, value in env.items()})
            self.assertEqual(normalized, [normalized[0]] * 3)


if __name__ == "__main__":
    unittest.main()
