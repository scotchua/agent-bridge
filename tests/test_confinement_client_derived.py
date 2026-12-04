"""Client-derived material and the verification confinement backend.

Synthetic fixtures only. ``client_derived`` is carried only when the
operator's execution opt-in is on for the request AND the backend confines
reads, writes and network and has been independently verified. Every other
combination refuses by name, and hosts with no backend still refuse.
"""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_bridge.execution import claude_task, codex_task, hostenv  # noqa: E402

_REAL_ISFILE = os.path.isfile


def _darwin_backend(**kw):
    with mock.patch.object(hostenv.os.path, "isfile",
                           side_effect=lambda p: p == hostenv.SANDBOX_EXEC or _REAL_ISFILE(p)):
        return hostenv.confinement("client_derived", system="Darwin", **kw)


class ConfinementPolicyTests(unittest.TestCase):
    """Pure policy: runs on any host."""

    def test_macos_with_opt_in_carries_client_derived(self):
        backend = _darwin_backend(client_derived_opt_in=True)
        self.assertIs(backend, hostenv.MACOS_CONFINEMENT)
        self.assertTrue(backend.fully_isolated())

    def test_macos_without_opt_in_refuses_and_says_why(self):
        with self.assertRaises(hostenv.HostCapabilityError) as caught:
            _darwin_backend()
        self.assertEqual(caught.exception.code, "verification_confinement_insufficient")
        self.assertIn("opt-in", caught.exception.detail)
        self.assertNotIn("confines no reads", caught.exception.detail)

    def test_opt_in_false_is_the_default(self):
        self.assertFalse(hostenv.MACOS_CONFINEMENT.permits("client_derived"))
        self.assertNotIn("client_derived", hostenv.MACOS_CONFINEMENT.classifications)

    def test_linux_with_opt_in_refuses_naming_unconfined_reads(self):
        with mock.patch.object(hostenv, "_userns_usable", return_value=True):
            with self.assertRaises(hostenv.HostCapabilityError) as caught:
                hostenv.confinement("client_derived", system="Linux",
                                    client_derived_opt_in=True)
        self.assertEqual(caught.exception.code, "verification_confinement_insufficient")
        self.assertIn("confines reads", caught.exception.detail)
        self.assertIn("is independently verified", caught.exception.detail)

    def test_each_missing_isolation_property_refuses_by_name(self):
        base = dict(name="test-backend", denies_network=True, confines_reads=True,
                    confines_writes=True, independently_verified=True,
                    classifications=frozenset({"synthetic"}))
        labels = {"denies_network": "denies network", "confines_reads": "confines reads",
                  "confines_writes": "confines writes",
                  "independently_verified": "is independently verified"}
        self.assertTrue(hostenv.Confinement(**base).permits(
            "client_derived", client_derived_opt_in=True))
        for field, label in labels.items():
            weak = hostenv.Confinement(**{**base, field: False})
            reason = weak.refusal("client_derived", client_derived_opt_in=True)
            self.assertIsNotNone(reason, field)
            self.assertIn(label, reason)

    def test_unknown_host_refuses_unavailable_regardless_of_opt_in(self):
        for opt_in in (False, True):
            with self.assertRaises(hostenv.HostCapabilityError) as caught:
                hostenv.confinement("client_derived", system="Plan9",
                                    client_derived_opt_in=opt_in)
            self.assertEqual(caught.exception.code, "verification_confinement_unavailable")

    def test_macos_without_sandbox_exec_refuses_unavailable(self):
        with mock.patch.object(hostenv.os.path, "isfile", return_value=False):
            with self.assertRaises(hostenv.HostCapabilityError) as caught:
                hostenv.confinement("client_derived", system="Darwin",
                                    client_derived_opt_in=True)
        self.assertEqual(caught.exception.code, "verification_confinement_unavailable")

    def test_existing_classifications_unchanged(self):
        mac, linux = hostenv.MACOS_CONFINEMENT, hostenv.LINUX_CONFINEMENT
        for c in ("synthetic", "public", "internal_nonclient"):
            self.assertTrue(mac.permits(c), c)
        self.assertTrue(linux.permits("synthetic"))
        for c in ("public", "internal_nonclient"):
            reason = linux.refusal(c)
            self.assertIn("confines no reads", reason)
        self.assertFalse(mac.permits("unknown_class"))
        self.assertNotIn("confines no reads", mac.refusal("unknown_class"))

    def test_describe_reports_the_opt_in_result(self):
        with mock.patch.object(hostenv.os.path, "isfile",
                               side_effect=lambda p: p == hostenv.SANDBOX_EXEC or _REAL_ISFILE(p)):
            off = hostenv.describe("client_derived", system="Darwin")
            on = hostenv.describe("client_derived", system="Darwin", client_derived_opt_in=True)
        self.assertEqual(off["confinement_refusal"], "verification_confinement_insufficient")
        self.assertEqual(on["confinement"], hostenv.MACOS_SANDBOX_EXEC)
        self.assertTrue(on["confines_reads"])


class LaneWiringTests(unittest.TestCase):
    """Both lanes pass the resolved operator opt-in, and only for client_derived."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        home = self.root / "home"
        (home / ".agent-bridge" / "claude-home").mkdir(mode=0o700, parents=True)
        patch = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        patch.start(); self.addCleanup(patch.stop)
        self.store = home / ".agent-bridge" / "claude-home"
        self.repo = self.root / "repo"; self.repo.mkdir()
        # The host's resolved git, not a bare "git": on macOS /usr/bin/git is
        # an xcrun shim that loads from Xcode.app, which a job's verification
        # sandbox does not let it read (CONF-T4). The lanes use this resolver.
        git = str(hostenv.resolve_git())
        for argv in ([git, "init", "-q"], [git, "config", "user.email", "t@example.invalid"],
                     [git, "config", "user.name", "T"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "value.txt").write_text("before\n")
        subprocess.run([git, "add", "value.txt"], cwd=self.repo, check=True)
        subprocess.run([git, "commit", "-qm", "base"], cwd=self.repo, check=True)
        self.brief = self.root / "brief.md"; self.brief.write_text("Synthetic change.\n")
        self.fake = self.root / "fakebin"
        self.fake.write_text("#!/bin/sh\nexit 0\n")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)

    def _claude(self, classification, routes):
        return claude_task.run_task(
            brief=self.brief, repo=self.repo, task_root=self.root / "tasks",
            claude_bin=self.fake, claude_config_dir=self.store,
            classification=classification, model="fake", effort="low",
            client_derived_routes=routes, verify_argv=[["git", "diff", "--check"]])

    def _codex(self, classification, routes):
        return codex_task._run_admitted(
            brief=self.brief, repo=self.repo, task_root=self.root / "tasks",
            codex_bin=self.fake, admission=None, codex_home=self.root / "codex-home",
            classification=classification, client_derived_routes=routes,
            verify_argv=[["git", "diff", "--check"]], verification_default="explicit")

    def _probe(self, lane, call, classification, routes):
        seen = {}

        def stop(classification, **kw):
            seen.update(kw, classification=classification)
            raise lane.TaskError("probe-stop")

        with mock.patch.object(lane, "_require_confinement", side_effect=stop):
            with self.assertRaises(lane.TaskError) as caught:
                call(classification, routes)
        return seen, str(caught.exception)

    def test_opt_in_passed_when_execution_route_enabled(self):
        for lane, call in ((claude_task, self._claude), (codex_task, self._codex)):
            seen, _ = self._probe(lane, call, "client_derived", ("execution",))
            self.assertEqual(seen, {"classification": "client_derived",
                                    "client_derived_opt_in": True}, lane.__name__)

    def test_no_opt_in_for_other_classifications(self):
        for lane, call in ((claude_task, self._claude), (codex_task, self._codex)):
            seen, _ = self._probe(lane, call, "synthetic", ("execution",))
            self.assertEqual(seen["client_derived_opt_in"], False, lane.__name__)

    def test_opt_out_still_refused_at_admission(self):
        for lane, call in ((claude_task, self._claude), (codex_task, self._codex)):
            seen, message = self._probe(lane, call, "client_derived", ())
            self.assertEqual(seen, {}, lane.__name__)
            self.assertIn("refuses client-derived material", message)


def _real_macos_backend():
    try:
        return hostenv.confinement("client_derived", client_derived_opt_in=True)
    except hostenv.HostCapabilityError:
        return None


@unittest.skipUnless(sys.platform == "darwin" and _real_macos_backend() is not None,
                     "needs the real macOS sandbox-exec backend")
class RealMacosIsolationCanaries(unittest.TestCase):
    """The backend selected for client_derived actually holds its three claims."""

    def setUp(self):
        import verification_capabilities
        verification_capabilities.requires_nested_confinement(self)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tree = self.root / "tree"; self.tree.mkdir()
        self.backend = _real_macos_backend()
        self.n = 0

    def _run(self, code, tree=None):
        return self._argv([sys.executable, "-c", code], tree)

    def _argv(self, argv, tree=None):
        self.n += 1
        return claude_task._sandboxed(argv, tree or self.tree,
                                      self.root / f"scratch-{self.n}", claude_task._env(),
                                      20, self.backend)

    def _assert_denied(self, result):
        # A sandbox denial, not a process that never ran.
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(b"PermissionError" in result.stderr
                        or b"Operation not permitted" in result.stderr, result.stderr[:400])

    def test_read_outside_worktree_denied(self):
        secret = self.root / "outside-secret"; secret.write_text("synthetic-canary")
        result = self._run(f"print(open({str(secret)!r}).read())")
        self._assert_denied(result)
        self.assertNotIn(b"synthetic-canary", result.stdout + result.stderr)

    def test_linked_worktree_keeps_source_checkout_unreadable(self):
        # The lane verifies in a 'git worktree add' tree, whose profile also
        # allows named git internals. The source working tree must stay closed.
        src = self.root / "src-repo"; src.mkdir()
        git = ["git", "-c", "user.email=synthetic@example.invalid", "-c", "user.name=Synthetic"]
        subprocess.run([*git, "init", "-q", str(src)], check=True)
        (src / "tracked.txt").write_text("tracked\n")
        subprocess.run([*git, "-C", str(src), "add", "-A"], check=True)
        subprocess.run([*git, "-C", str(src), "commit", "-qm", "base"], check=True)
        (src / "uncommitted-secret.txt").write_text("synthetic-canary")
        wt = self.root / "verification-worktree"
        subprocess.run([*git, "-C", str(src), "worktree", "add", "-q", str(wt)], check=True)
        status = self._argv(["git", "status", "--porcelain"], tree=wt)
        self.assertEqual(status.returncode, 0, status.stderr[:400])
        leak = self._run(f"print(open({str(src / 'uncommitted-secret.txt')!r}).read())", tree=wt)
        self._assert_denied(leak)
        self.assertNotIn(b"synthetic-canary", leak.stdout + leak.stderr)

    def test_read_inside_worktree_allowed(self):
        (self.tree / "inside.txt").write_text("inside-ok")
        result = self._run(f"print(open({str(self.tree / 'inside.txt')!r}).read())")
        self.assertEqual(result.returncode, 0, result.stderr[:400])
        self.assertIn(b"inside-ok", result.stdout)

    def test_write_outside_worktree_denied(self):
        target = self.root / "outside-write"
        result = self._run(f"open({str(target)!r},'w').write('escape')")
        self._assert_denied(result)
        self.assertFalse(target.exists())

    def test_network_denied(self):
        # Only a permission errno counts. A timeout, an unreachable host or an
        # unavailable address (an offline or misconfigured runner) must not
        # pass as sandbox denial.
        code = ("import errno,socket,sys\n"
                "try:\n"
                "    socket.create_connection(('1.1.1.1', 443), timeout=3)\n"
                "except OSError as e:\n"
                "    print('errno', e.errno, file=sys.stderr)\n"
                "    sys.exit(0 if e.errno in (errno.EPERM, errno.EACCES) else 8)\n"
                "sys.exit(9)\n")
        result = self._run(code)
        self.assertEqual(result.returncode, 0, result.stderr[:400])


if __name__ == "__main__":
    unittest.main()
