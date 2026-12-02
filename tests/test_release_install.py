"""Manifest-bound release installation into one task folder, and its gate form.

Everything here is synthetic and temporary: a throwaway HOME, a throwaway
ledger, a synthetic release of 17 Python files (16 launchers and a pin test),
a snapshot, a review and a queue, activated last. The task uses the real lock
layout (``task.json.claim.lock``, ``nightly/queue.lock``,
``nightly/state/owner.lock``). No model calls, no real task data, no user
configuration.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import py_compile
import shlex
import stat
import subprocess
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

from agent_bridge.capacity_router import CapacityObservation, StageRouter  # noqa: E402
from agent_bridge.orchestration import gate, release_install as ri  # noqa: E402

FIELD = ri.ACTIVATION_FIELD
PYTHON = os.path.realpath(sys.executable)
INSTALLER = os.path.realpath(ri.__file__)
VERIFY_APPROVAL = ri._verify_approval
# Exercise the isolated CLI with a synthetic authority, never a system store.
# This override exists only inside the test child, not in the production CLI.
ISOLATED_FIXTURE = ("import runpy, sys\n"
                    "m = runpy.run_path(sys.argv.pop(1))\n"
                    "m['main'].__globals__['_verify_approval'] = lambda *args: None\n"
                    "raise SystemExit(m['main']())\n")
HOLD_LOCK = ("import fcntl, os, sys\n"
             "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
             "fcntl.flock(fd, fcntl.LOCK_EX)\n"
             "print('held', flush=True)\n"
             "sys.stdin.read()\n")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def release_files() -> dict[str, bytes]:
    """In manifest order: 17 Python files, then snapshot, review and queue."""
    files = {f"release/launcher_{n:02d}.py": f'"""synthetic launcher {n}"""\nNAME = {n}\n'.encode()
             for n in range(1, 17)}
    pins = {name: sha(data) for name, data in files.items()}
    files["release/test_release_pin.py"] = (
        '"""synthetic pin test"""\nPINS = ' + json.dumps(pins, sort_keys=True) + "\n").encode()
    files["nightly/state/snapshot.json"] = b'{"snapshot": "synthetic"}\n'
    files["nightly/review.json"] = b'{"review": "synthetic", "verdict": "accept"}\n'
    files["nightly/queue.jsonl"] = b'{"entry": 1}\n{"entry": 2}\n'
    return files


#: The published index bytes for one real release, verbatim.
ACTUAL_INDEX = (
    b'{"agent_bridge/__init__.py":"539e52b03a73961d715ee9ed72159efbc430e587763f1f10d39d4f2f8bd977df",'
    b'"agent_bridge/bounded_capture.py":"e354d94df36aca13e51432fc341f75e7ca63445dff01639b9b814044c653ad81",'
    b'"agent_bridge/localq/__init__.py":"24e193e2228d9aac6f7408712930e03523139460e1230abbf2d03bbc5de94f06",'
    b'"agent_bridge/localq/quality.py":"5684736b3a8f701cfb1c2d1ae235e29d4a9c5f87b65241e3c1b0f188fdf5036b",'
    b'"agent_bridge/localq/runtime.py":"495c35c23e8aac0c415eea8ed0d7bbf7b3a4a3a5877820c4039d0aa42a71b1cd",'
    b'"agent_bridge/localq/spool.py":"dd38d4be31d4876fbc7b7037d4f1ab7274f012fc89f5a598df6cec87351a666d",'
    b'"agent_bridge/platform/__init__.py":"f78ae3a7f5643012846180fe521679a846d59db513cb6161625e7616228e904b",'
    b'"agent_bridge/platform/base.py":"da82aa91f9ebab211f5ad90fc5ab171ea24cd86f4b4827939ee8d8cc759e4761",'
    b'"agent_bridge/platform/posix.py":"07616ac8f1823f2088ee8cfea2990afcad4038ce714cd7129eaffb42deaed36a",'
    b'"agent_bridge/store.py":"6bb5b69640a7a703760959c44d75168a9aa951e87d444172c75d52477ffc88c0"}\n')
ACTUAL_RELEASE = "82dfe39b6eeab4aedc578258f96d683674fdd3a9cefcc418f78e7dec20ab4b4a"
PACKAGE_NAMES = list(json.loads(ACTUAL_INDEX))
ORDINARY_NIGHTLY = [f"nightly/channel-{n:02d}.json" for n in range(1, 23)]


def canonical_index(hashes: dict[str, str]) -> bytes:
    """Independent of the installer: compact, sorted, UTF-8, one LF."""
    return (json.dumps(hashes, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def package_release_files() -> tuple[str, dict[str, bytes]]:
    """22 ordinary nightly files and one package with synthetic sources."""
    files = {name: f'{{"channel": "{name}"}}\n'.encode() for name in ORDINARY_NIGHTLY}
    sources = {name: f'"""synthetic {name}"""\nVALUE = {n}\n'.encode()
               for n, name in enumerate(PACKAGE_NAMES)}
    index = canonical_index({name: sha(data) for name, data in sources.items()})
    release = sha(index)
    prefix = f"nightly/bridge-runtime/{release}/"
    files[prefix + "files.json"] = index
    files.update({prefix + "src/" + name: data for name, data in sources.items()})
    return release, files


@unittest.skipUnless(os.name == "posix", "the release installer is POSIX-only")
class ReleaseInstallCase(unittest.TestCase):
    def setUp(self):
        lookup = mock.patch.object(gate, "_process_parent", side_effect=OSError("test process table"))
        lookup.start()
        self.addCleanup(lookup.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(os.path.realpath(temp.name)) / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.state = self.home / "Claude/team-state/orchestration/runtime"
        (self.state / "routing").mkdir(parents=True)
        self.db = self.state / "capacity.sqlite3"
        self.tasks = self.home / "Claude/team-state/tasks"
        self.item = "synthetic-task"
        self.task = self.tasks / self.item
        (self.task / "nightly/state").mkdir(parents=True)
        for lock in ri.LOCKS:
            (self.task / lock).write_bytes(b"")
        self.old_queue = b'{"entry": 1}\n'
        (self.task / "nightly/queue.jsonl").write_bytes(self.old_queue)
        os.chmod(self.task / "nightly/queue.jsonl", 0o644)
        now = time.time()
        router = StageRouter(str(self.db))
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=now, fresh_until=now + 3600, available=True,
            source="test-operator"), trusted=True)
        router.register(self.item, "release", allowed_routes=["codex"])
        router.assign(self.item, "release", owner_id="codex-session", lease_seconds=600,
                      expected_revision=0)
        self.write_record(now + 600)
        self.files = release_files()
        self.payload = self.fixture()
        self.digest = ""
        self.approval = mock.patch.object(ri, "_verify_approval", return_value=None)
        self.approval.start()
        self.addCleanup(self.approval.stop)

    # ------------------------------------------------------------ fixture

    def write_record(self, lease: float, field=None):
        record = {"title": "synthetic", "workload": {"revision": 3, "claim": {
            "owner": "codex-session", "stage": "release", "lease_expires_at": lease}},
            FIELD: field if field is not None else {"release": "r0"}, "notes": ["keep"]}
        (self.task / "task.json").write_text(json.dumps(record), encoding="utf-8")

    def manifest(self, item: str | None = None) -> dict:
        entries = [{"path": name, "sha256": sha(data),
                    "previous_sha256": sha(self.old_queue) if name == "nightly/queue.jsonl" else None}
                   for name, data in self.files.items()]
        return {"schema": ri.SCHEMA, "task": item or self.item,
                "claim": {"owner": "codex-session", "stage": "release"},
                "locks": list(ri.LOCKS), "files": entries,
                "activation": {"field": FIELD, "previous": {"value": {"release": "r0"}},
                               "value": {"release": "r1", "channel": "stable"}}}

    def fixture(self, item: str | None = None) -> Path:
        payload = Path(tempfile.mkdtemp(dir=self.home))
        for name, data in self.files.items():
            target = payload / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (payload / "manifest.json").write_text(json.dumps(self.manifest(item), indent=2),
                                               encoding="utf-8")
        return payload

    def accept(self, payload: Path | None = None) -> str:
        result = ri.accept(str(self.state), str((payload or self.payload) / "manifest.json"),
                           str(payload or self.payload), str(self.tasks), str(self.db))
        self.assertEqual(result["status"], "accepted")
        if payload is None:
            self.digest = result["manifest_sha256"]
        return result["manifest_sha256"]

    def words(self, **change) -> list[str]:
        values = dict(python=PYTHON, installer=INSTALLER, state_root=str(self.state),
                      tasks_root=str(self.tasks), capacity_db=str(self.db), task=self.item,
                      manifest_sha256=self.digest)
        values.update(change)
        return ri.command_words(**values)

    def run_install(self, **change):
        return ri.install(str(self.state), str(self.tasks), str(self.db),
                          change.get("task", self.item), change.get("digest", self.digest),
                          now=change.get("now"))

    def run_process(self):
        completed = self.entry_process(self.words()[8:])
        return completed.returncode, json.loads(completed.stdout)

    def entry_process(self, args):
        return subprocess.run([PYTHON, "-I", "-S", "-B", "-c", ISOLATED_FIXTURE,
                               INSTALLER, *args], env={"LANG": "en_US.UTF-8"},
                              capture_output=True, timeout=60, check=False)

    def tree(self) -> dict:
        """Every entry under the tasks and the store, never opening a non-regular file."""
        out = {}
        for base in (self.tasks, self.state / ri.STORE_DIR):
            for path in sorted(base.rglob("*")):
                key = str(path)
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    out[key] = ("link", os.readlink(path))
                elif stat.S_ISREG(mode):
                    out[key] = path.read_bytes()
                elif stat.S_ISDIR(mode):
                    out[key] = "dir"
                else:
                    out[key] = ("special", stat.S_IFMT(mode))
        return out

    def record(self) -> dict:
        return json.loads((self.task / "task.json").read_text(encoding="utf-8"))

    def judge(self, command: str, client: str = "codex"):
        return gate.judge(client, "Bash", {"command": command}, str(self.home),
                          state_root=str(self.state), capacity_db=str(self.db),
                          protected=gate.protected_paths(str(self.state), None, str(self.home),
                                                         str(self.db)))

    def pinned(self):
        """Pin the gate to this interpreter by exact path (a venv test runner
        would otherwise fail the gate's pyvenv.cfg check)."""
        return mock.patch.object(gate.literal_records, "_interpreter_path_is_clean",
                                 lambda path: path == PYTHON)

    def assertRefused(self, code: str, **change):
        with self.assertRaises(ri.InstallError) as caught:
            self.run_install(**change)
        self.assertEqual(caught.exception.code, code, caught.exception.detail)
        return caught.exception

    def assertInstalled(self):
        for name, data in self.files.items():
            self.assertEqual((self.task / name).read_bytes(), data, name)
        self.assertEqual(self.record()[FIELD], {"release": "r1", "channel": "stable"})


def regular_only_fdopen():
    """``os.fdopen`` that fails the test if it is ever handed a non-regular file."""
    real = os.fdopen

    def checked(fd, *args, **kwargs):
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AssertionError("os.fdopen received a non-regular file descriptor")
        return real(fd, *args, **kwargs)

    return mock.patch.object(ri.os, "fdopen", checked)


def make_special(path: Path, kind: str) -> None:
    if kind == "folder":
        path.mkdir()
    else:
        os.mkfifo(path)


def remove_special(path: Path, kind: str) -> None:
    if kind == "folder":
        path.rmdir()
    else:
        path.unlink()


SPECIAL_KINDS = ("folder", "fifo") if hasattr(os, "mkfifo") else ("folder",)


class InstallerLaunchRoutingTests(unittest.TestCase):
    def test_wrapped_literal_launches_require_the_canonical_form(self):
        wrappers = ("nice", "nice -n 10", "time", "time -f %E -o timing.txt",
                    "timeout 30", "timeout -k 5 --signal TERM 30", "nohup",
                    "env -u PYTHONPATH", "env --unset PYTHONPATH",
                    "sudo -u operator", "sudo -g staff", "sudo -u operator -g staff --",
                    "nice -n 5 time timeout 30 nohup env -u PYTHONPATH sudo -u operator")
        launches = ("release_install.py install", "python3 -I -S -B release_install.py install",
                    "python3 -m agent_bridge.orchestration.release_install accept")
        for wrapper in wrappers:
            for launch in launches:
                with self.subTest(wrapper=wrapper, launch=launch):
                    decision = gate._judge_release_install(
                        "codex", f"{wrapper} {launch}", state_root="unused",
                        protected=(), capacity_db=None)
                    self.assertIsNotNone(decision)
                    self.assertEqual((decision.allowed, decision.code),
                                     (False, "release_install_unresolved"))

    def test_wrapped_reads_and_prose_keep_ordinary_routing(self):
        for command in ("nice cat release_install.py", "timeout 30 cat release_install.py",
                        "env -u release_install.py cat README.md",
                        "sudo -u release_install.py cat README.md",
                        "time git commit -m 'release_install.py install'",
                        "nohup grep 'release_install.py accept' docs/RELEASE-INSTALL.md"):
            with self.subTest(command=command):
                self.assertIsNone(gate._judge_release_install(
                    "codex", command, state_root="unused", protected=(), capacity_db=None))


@unittest.skipUnless(os.name == "posix", "the approval authority requires POSIX")
class ApprovalAuthorityTests(unittest.TestCase):
    def test_root_owned_nonwritable_evidence_is_required_including_acl_access(self):
        trusted = mock.Mock(st_uid=0, st_mode=stat.S_IFREG | 0o644)
        with mock.patch.object(ri.os, "geteuid", return_value=501):
            for uid, mode, access in ((501, 0o644, False), (0, 0o664, False),
                                      (0, 0o644, True)):
                with self.subTest(uid=uid, mode=mode, access=access):
                    info = mock.Mock(st_uid=uid, st_mode=stat.S_IFREG | mode)
                    with mock.patch.object(ri.os, "access", return_value=access):
                        with self.assertRaises(ri.InstallError) as caught:
                            ri._trusted_authority("/synthetic", info, directory=False)
                    self.assertEqual(caught.exception.code, "operator_approval_untrusted")
            with mock.patch.object(ri.os, "access", return_value=False) as access:
                ri._trusted_authority("/synthetic", trusted, directory=False)
                access.assert_called_once_with("/synthetic", os.W_OK, effective_ids=True)
            with mock.patch.object(ri.os, "access", side_effect=NotImplementedError):
                with self.assertRaises(ri.InstallError) as caught:
                    ri._trusted_authority("/synthetic", trusted, directory=False)
                self.assertEqual(caught.exception.code, "operator_approval_unavailable")

    def test_verifier_binds_exact_evidence_state_and_digest_and_observes_revocation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state = str(root / "state")
            digest = "a" * 64
            name, evidence = ri._authorization(state, digest)
            path = root / name
            path.write_bytes(evidence)
            root.chmod(0o755)
            path.chmod(0o644)
            real_fstat = os.fstat

            def root_stat(fd):
                info = real_fstat(fd)
                values = list(info)
                values[4] = 0  # synthetic root-owned evidence, no system files touched
                return os.stat_result(values)

            with mock.patch.object(ri, "_authority_dir",
                                   side_effect=lambda: os.open(root, ri._DIRFLAGS)), \
                    mock.patch.object(ri, "AUTHORIZATION_ROOT", str(root)), \
                    mock.patch.object(ri.os, "geteuid", return_value=501), \
                    mock.patch.object(ri.os, "fstat", side_effect=root_stat), \
                    mock.patch.object(ri.os, "access", return_value=False):
                VERIFY_APPROVAL(state, digest)
                path.write_bytes(evidence.replace(b'"version":1', b'"version":2'))
                with self.assertRaises(ri.InstallError) as caught:
                    VERIFY_APPROVAL(state, digest)
                self.assertEqual(caught.exception.code, "operator_approval_untrusted")
                path.write_bytes(evidence)
                for changed_state, changed_digest in ((state + "-other", digest),
                                                       (state, "b" * 64)):
                    with self.assertRaises(ri.InstallError) as caught:
                        VERIFY_APPROVAL(changed_state, changed_digest)
                    self.assertEqual(caught.exception.code, "operator_approval_unavailable")
                path.unlink()
                with self.assertRaises(ri.InstallError) as caught:
                    VERIFY_APPROVAL(state, digest)
                self.assertEqual(caught.exception.code, "operator_approval_unavailable")
                # Links and special files never substitute for evidence.
                outside = root / "outside"
                outside.write_bytes(evidence)
                path.symlink_to(outside)
                with self.assertRaises(ri.InstallError):
                    VERIFY_APPROVAL(state, digest)
                path.unlink()
                if hasattr(os, "mkfifo"):
                    os.mkfifo(path)
                    with self.assertRaises(ri.InstallError) as caught:
                        VERIFY_APPROVAL(state, digest)
                    self.assertEqual(caught.exception.code, "operator_approval_untrusted")

    def test_authority_walk_rejects_untrusted_ancestors_and_root_clients(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(ri, "AUTHORIZATION_ROOT", str(Path(temp).resolve())), \
                mock.patch.object(ri.os, "geteuid", return_value=501):
            # A user-controlled trust root, even with correct bytes, is unusable.
            with self.assertRaises(ri.InstallError) as caught:
                VERIFY_APPROVAL("/synthetic", "a" * 64)
            self.assertEqual(caught.exception.code, "operator_approval_untrusted")
        with mock.patch.object(ri.os, "geteuid", return_value=0):
            with self.assertRaises(ri.InstallError) as caught:
                VERIFY_APPROVAL("/synthetic", "a" * 64)
            self.assertEqual(caught.exception.code, "operator_approval_untrusted")

    def test_authorize_publishes_only_scoped_evidence_under_fixed_authority(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "authority"
            with mock.patch.object(ri, "AUTHORIZATION_ROOT", str(root)), \
                    mock.patch.object(ri, "_trusted_authority"), \
                    mock.patch.object(ri.os, "geteuid", return_value=0):
                result = ri.authorize("/synthetic", "a" * 64)
            name, evidence = ri._authorization("/synthetic", "a" * 64)
            self.assertEqual(result["authorization"], str(root / name))
            self.assertEqual((root / name).read_bytes(), evidence)
            self.assertEqual(stat.S_IMODE((root / name).stat().st_mode), 0o644)
            self.assertEqual(list(root.iterdir()), [root / name])


class OperatorAcceptanceTests(ReleaseInstallCase):
    def test_all_review_bypasses_cannot_create_approval(self):
        self.approval.stop()  # These children and the gate use the real boundary.
        launchers = self.home / "launchers"
        launchers.mkdir()
        script = launchers / "release_install.py"
        script.write_bytes(Path(INSTALLER).read_bytes())
        cache = launchers / "__pycache__/release_install.cpython-312.pyc"
        cache.parent.mkdir()
        py_compile.compile(str(script), cfile=str(cache), doraise=True)
        args = ["accept", "--state-root", str(self.state),
                "--manifest", str(self.payload / "manifest.json"),
                "--payload-dir", str(self.payload), "--tasks-root", str(self.tasks),
                "--capacity-db", str(self.db)]
        tail = shlex.join(args[1:])
        code = ("import runpy,sys; sys.argv=" + repr([str(script), *args]) +
                "; runpy.run_path(" + repr(str(script)) + ",run_name='__main__')")
        commands = [
            f"{shlex.quote(PYTHON)} {shlex.quote(str(script))} $(echo accept) {tail}",
            f"{shlex.quote(PYTHON)} {shlex.quote(str(launchers))}/release_inst?ll.py accept {tail}",
            shlex.join([PYTHON, str(cache), *args]),
            shlex.join([PYTHON, "-c", code]),
        ]
        snapshot = self.tree()
        self.digest = sha((self.payload / "manifest.json").read_bytes())
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(["/bin/sh", "-c", command],
                                        env={"HOME": str(self.home), "LANG": "en_US.UTF-8"},
                                        capture_output=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(json.loads(result.stdout)["code"], {
                    "operator_approval_unavailable", "operator_approval_untrusted"})
                self.assertEqual(self.tree(), snapshot)
        # Forging the entire old cache still cannot authorize canonical install.
        for entry in self.manifest()["files"]:
            target = self.state / ri.STORE_DIR / ri.BLOB_DIR / entry["sha256"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.files[entry["path"]])
        approved = self.state / ri.STORE_DIR / ri.APPROVED_DIR / (self.digest + ".json")
        approved.parent.mkdir()
        approved.write_bytes((self.payload / "manifest.json").read_bytes())
        with self.pinned():
            self.assertEqual(self.judge(shlex.join(self.words())).code,
                             "release_install_not_approved")
        snapshot = self.tree()
        result = subprocess.run(self.words(), capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn(json.loads(result.stdout)["code"], {
            "operator_approval_unavailable", "operator_approval_untrusted"})
        self.assertEqual(self.tree(), snapshot)

    def test_authorize_needs_separate_privilege(self):
        with mock.patch.object(ri.os, "geteuid", return_value=501), \
                mock.patch.object(ri, "_authority_dir") as authority:
            with self.assertRaises(ri.InstallError) as caught:
                ri.authorize(str(self.state), "a" * 64)
            self.assertEqual(caught.exception.code, "operator_privilege_required")
            authority.assert_not_called()

    def test_read_only_mentions_and_commit_prose_keep_ordinary_routing(self):
        for command in ("grep -n 'release_install accept' docs/RELEASE-INSTALL.md",
                        'git commit -m "Add release_install install path"',
                        "grep -n accept < release_install.py",
                        "grep ';' release_install.py"):
            with self.subTest(command=command):
                self.assertIsNone(gate._judge_release_install(
                    "codex", command, state_root=str(self.state), protected=(),
                    capacity_db=str(self.db)))
                decision = self.judge(command)
                self.assertTrue(decision.allowed, decision)
                self.assertNotIn("release_install", decision.code)
        self.assertEqual(gate.classify("codex", "Bash", {"command":
            "grep -n 'release_install accept' docs/RELEASE-INSTALL.md"}, str(self.home)),
            ("shell_read", []))

    def test_clean_entry_points_accept_judge_install_and_activate_last(self):
        lock_inodes = {lock: os.stat(self.task / lock).st_ino for lock in ri.LOCKS}
        before = self.record()
        accepted = self.entry_process(
            ["accept",
             "--state-root", str(self.state), "--manifest", str(self.payload / "manifest.json"),
             "--payload-dir", str(self.payload), "--tasks-root", str(self.tasks),
             "--capacity-db", str(self.db)])
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        result = json.loads(accepted.stdout)
        self.digest = result["manifest_sha256"]
        self.assertEqual(result["command"], shlex.join(self.words()))
        manifest = json.loads((self.state / ri.STORE_DIR / ri.APPROVED_DIR
                               / f"{self.digest}.json").read_bytes())
        python_files = [e["path"] for e in manifest["files"] if e["path"].endswith(".py")]
        self.assertEqual(len(python_files), 17)
        self.assertIn("release/test_release_pin.py", python_files)
        self.assertEqual([e["path"] for e in manifest["files"]][-3:],
                         ["nightly/state/snapshot.json", "nightly/review.json",
                          "nightly/queue.jsonl"])
        with self.pinned():
            decision = self.judge(result["command"])
            self.assertEqual((decision.permission, decision.code), ("allow", "release_install"))
            self.assertEqual(decision.extra["manifest_sha256"], self.digest)
            self.assertFalse(self.judge(result["command"], "claude").allowed)   # route binds
        self.assertEqual(self.record(), before)                  # judging writes nothing
        installed = self.entry_process(shlex.split(result["command"])[8:])
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(json.loads(installed.stdout)["status"], "installed")
        self.assertInstalled()
        after = self.record()
        self.assertEqual({k: v for k, v in after.items() if k != FIELD},
                         {k: v for k, v in before.items() if k != FIELD})
        for name in self.files:
            if name != "nightly/queue.jsonl":
                self.assertEqual(stat.S_IMODE((self.task / name).stat().st_mode), 0o600, name)
        self.assertEqual(stat.S_IMODE((self.task / "release").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.task / "nightly/queue.jsonl").stat().st_mode), 0o644)
        self.assertEqual({lock: os.stat(self.task / lock).st_ino for lock in ri.LOCKS},
                         lock_inodes)                            # locks never replaced
        for lock in ri.LOCKS:
            self.assertEqual((self.task / lock).read_bytes(), b"")
        self.assertFalse([p for p in self.task.rglob("*") if p.name.endswith(ri.TEMP_SUFFIX)])
        snapshot = self.tree()
        again = self.entry_process(shlex.split(result["command"])[8:])
        self.assertEqual(json.loads(again.stdout)["status"], "already_installed")
        self.assertEqual(self.tree(), snapshot)

    def test_non_regular_operator_payload_refuses_before_any_store_write(self):
        # A payload nobody accepted yet, so any store write would show up.
        payload = self.fixture(item="other-task")
        target = payload / "nightly/review.json"
        target.unlink()
        for kind in SPECIAL_KINDS:
            with self.subTest(kind=kind):
                make_special(target, kind)
                snapshot = self.tree()
                with regular_only_fdopen(), self.assertRaises(ri.InstallError) as caught:
                    ri.accept(str(self.state), str(payload / "manifest.json"), str(payload),
                              str(self.tasks), str(self.db))
                self.assertEqual(caught.exception.code, "payload_missing",
                                 caught.exception.detail)
                self.assertEqual(self.tree(), snapshot)
                self.assertFalse((self.state / ri.STORE_DIR).exists())
                remove_special(target, kind)
        target.write_bytes(self.files["nightly/review.json"])
        self.accept(payload)


class NightlyPackageTests(ReleaseInstallCase):
    """The versioned library package beside 22 ordinary nightly files."""

    def setUp(self):
        super().setUp()
        self.release, self.files = package_release_files()
        self.prefix = f"nightly/bridge-runtime/{self.release}/"
        self.payload = self.fixture()

    def assertManifestInvalid(self, value):
        with self.assertRaises(ri.InstallError) as caught:
            ri.validate_manifest(value, self.item)
        self.assertEqual(caught.exception.code, "manifest_invalid")

    def test_package_installs_through_public_entry_points(self):
        self.assertEqual(len(self.files), 33)
        before = self.record()
        accepted = self.entry_process(
            ["accept",
             "--state-root", str(self.state), "--manifest", str(self.payload / "manifest.json"),
             "--payload-dir", str(self.payload), "--tasks-root", str(self.tasks),
             "--capacity-db", str(self.db)])
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        result = json.loads(accepted.stdout)
        self.digest = result["manifest_sha256"]
        self.assertEqual(result["command"], shlex.join(self.words()))
        with self.pinned():
            decision = self.judge(result["command"])
            self.assertEqual((decision.permission, decision.code), ("allow", "release_install"))
        self.assertEqual(self.record(), before)
        installed = self.entry_process(shlex.split(result["command"])[8:])
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(json.loads(installed.stdout),
                         {"status": "installed", "task": self.item, "manifest_sha256": self.digest,
                          "written": 33, "activated": True})
        self.assertInstalled()
        # The installed index names exactly the installed sources by hash.
        root = self.task / self.prefix
        index = (root / "files.json").read_bytes()
        self.assertEqual(sha(index), self.release)
        self.assertEqual(index, canonical_index(json.loads(index)))
        self.assertEqual(json.loads(index), {name: sha((root / "src" / name).read_bytes())
                                             for name in PACKAGE_NAMES})
        for folder in ("nightly/bridge-runtime", self.prefix + "src/agent_bridge/localq"):
            self.assertEqual(stat.S_IMODE((self.task / folder).stat().st_mode), 0o700)
        self.assertFalse([p for p in self.task.rglob("*") if p.name.endswith(ri.TEMP_SUFFIX)])
        snapshot = self.tree()
        again = self.entry_process(shlex.split(result["command"])[8:])
        self.assertEqual(json.loads(again.stdout)["status"], "already_installed")
        self.assertEqual(self.tree(), snapshot)

    def test_actual_index_shape_and_hashes_validate_schema_only(self):
        self.assertEqual(sha(ACTUAL_INDEX), ACTUAL_RELEASE)
        hashes = json.loads(ACTUAL_INDEX)
        self.assertEqual(canonical_index(hashes), ACTUAL_INDEX)
        self.assertEqual(ri.package_index(hashes), ACTUAL_INDEX)
        self.assertEqual(tuple(hashes), ri.PACKAGE_SOURCES)
        prefix = f"nightly/bridge-runtime/{ACTUAL_RELEASE}/"
        value = self.manifest()
        value["files"] = (
            [{"path": name, "sha256": "0" * 64, "previous_sha256": None}
             for name in ORDINARY_NIGHTLY]
            + [{"path": prefix + "files.json", "sha256": ACTUAL_RELEASE, "previous_sha256": None}]
            + [{"path": prefix + "src/" + name, "sha256": digest, "previous_sha256": None}
               for name, digest in hashes.items()])
        self.assertIs(ri.validate_manifest(value, self.item), value)
        targets = ri.write_targets(value, "f" * 64)
        # nightly/ and six package folders, 33 files and temporaries, the record pair.
        self.assertEqual(len(targets), 7 + 2 * 33 + 2)
        self.assertIn(("nightly", "bridge-runtime", ACTUAL_RELEASE, "src", "agent_bridge",
                       "localq", "__init__.py"), targets)

    def test_write_set_enumerates_every_folder_temporary_and_file(self):
        self.accept()
        _, targets = ri.plan(str(self.state), str(self.tasks), self.item, self.digest)
        task = str(self.task)
        expected = {os.path.join(task, "task.json"),
                    os.path.join(task, ri.temp_name("task.json", self.digest))}
        for name in self.files:
            parts = name.split("/")
            expected.update(os.path.join(task, *parts[:i]) for i in range(1, len(parts)))
            expected.add(os.path.join(task, *parts[:-1], ri.temp_name(parts[-1], self.digest)))
            expected.add(os.path.join(task, *parts))
        self.assertEqual(len(targets), len(set(targets)))
        self.assertEqual(set(targets), expected)
        self.assertEqual(len(targets), 7 + 2 * 33 + 2)
        for lock in ri.LOCKS:
            self.assertNotIn(os.path.join(task, *lock.split("/")), targets)

    def test_invalid_packages_are_manifest_invalid(self):
        base = self.manifest()
        index_path = self.prefix + "files.json"
        source = self.prefix + "src/agent_bridge/store.py"
        other = "0" * 64

        def entry(path, digest=None):
            return {"path": path, "sha256": digest or "a" * 64, "previous_sha256": None}

        def edit(change):
            value = json.loads(json.dumps(base))
            change(value["files"])
            return value

        def set_hash(path, digest):
            return lambda files: next(f for f in files if f["path"] == path).update(sha256=digest)

        def rename(old, new):
            return lambda files: next(f for f in files if f["path"] == old).update(path=new)

        cases = {
            "missing source": lambda files: files.remove(
                next(f for f in files if f["path"] == source)),
            "missing index": lambda files: files.remove(
                next(f for f in files if f["path"] == index_path)),
            "extra source": lambda files: files.append(entry(self.prefix + "src/agent_bridge/x.py")),
            "extra release file": lambda files: files.append(entry(self.prefix + "notes.txt")),
            "bytecode in src": lambda files: files.append(
                entry(self.prefix + "src/agent_bridge/__pycache__/store.cpython-312.pyc")),
            "second release": lambda files: files.append(
                entry(f"nightly/bridge-runtime/{other}/files.json", other)),
            "source hash not in index": set_hash(source, other),
            "index hash differs": set_hash(index_path, other),
            "release differs from index": lambda files: [
                f.update(path=f["path"].replace(self.release, other)) for f in files],
            "uppercase release": lambda files: [
                f.update(path=f["path"].replace(self.release, self.release.upper()))
                for f in files],
            "namespace case": rename(source, source.replace("bridge-runtime", "Bridge-Runtime")),
            "traversal": rename(source, self.prefix + "src/../files.json"),
            "namespace file": lambda files: files.append(entry("nightly/bridge-runtime")),
            "flat namespace file": lambda files: files.append(entry("nightly/bridge-runtime/x")),
            "package name elsewhere": lambda files: files.append(
                entry("release/agent_bridge/__init__.py")),
            "deep path elsewhere": lambda files: files.append(entry("nightly/a/b/c/d.json")),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.assertManifestInvalid(edit(change))
        ri.validate_manifest(base, self.item)                       # the base stays valid

    def test_invalid_input_refuses_before_any_write(self):
        # An approved but inconsistent manifest: accept, plan, gate and install refuse.
        value = self.manifest()
        value["files"] = [f for f in value["files"]
                          if f["path"] != self.prefix + "src/agent_bridge/store.py"]
        bad = self.home / "bad"
        bad.mkdir()
        (bad / "manifest.json").write_text(json.dumps(value), encoding="utf-8")
        snapshot = self.tree()
        with self.assertRaises(ri.InstallError) as caught:
            ri.accept(str(self.state), str(bad / "manifest.json"), str(self.payload),
                      str(self.tasks), str(self.db))
        self.assertEqual(caught.exception.code, "manifest_invalid")
        self.assertFalse((self.state / ri.STORE_DIR).exists())
        # Non-canonical index bytes (same mapping, pretty-printed) never reach the store.
        index = self.payload / self.prefix / "files.json"
        good = index.read_bytes()
        index.write_text(json.dumps(json.loads(good), indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ri.InstallError) as caught:
            ri.accept(str(self.state), str(self.payload / "manifest.json"), str(self.payload),
                      str(self.tasks), str(self.db))
        self.assertEqual(caught.exception.code, "payload_hash_mismatch")
        self.assertFalse((self.state / ri.STORE_DIR).exists())
        index.write_bytes(good)
        self.assertEqual(self.tree(), snapshot)
        self.accept()
        raw = json.dumps(value).encode()
        (self.state / ri.STORE_DIR / ri.APPROVED_DIR / (sha(raw) + ".json")).write_bytes(raw)
        snapshot = self.tree()
        self.assertRefused("manifest_invalid", digest=sha(raw))
        with self.pinned():
            self.assertEqual(self.judge(shlex.join(self.words(manifest_sha256=sha(raw)))).code,
                             "release_install_not_approved")
        self.assertEqual(self.tree(), snapshot)
        # A tampered index blob in the store.
        blob = self.state / ri.STORE_DIR / ri.BLOB_DIR / self.release
        blob.write_bytes(good[:-1])
        snapshot = self.tree()
        self.assertRefused("blob_hash_mismatch")
        self.assertEqual(self.tree(), snapshot)
        blob.write_bytes(good)
        # The last source's destination is a folder: nothing earlier is written.
        last = self.task / self.prefix / "src/agent_bridge/store.py"
        last.mkdir(parents=True)
        snapshot = self.tree()
        self.assertRefused("destination_type_refused")
        self.assertEqual(self.tree(), snapshot)
        last.rmdir()
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertInstalled()

    def test_package_still_needs_operator_authorization(self):
        self.approval.stop()
        snapshot = self.tree()
        with self.assertRaises(ri.InstallError) as caught:
            ri.accept(str(self.state), str(self.payload / "manifest.json"), str(self.payload),
                      str(self.tasks), str(self.db))
        self.assertIn(caught.exception.code,
                      {"operator_approval_unavailable", "operator_approval_untrusted"})
        self.assertEqual(self.tree(), snapshot)
        self.assertFalse((self.state / ri.STORE_DIR).exists())


class LockTests(ReleaseInstallCase):
    def setUp(self):
        super().setUp()
        self.accept()

    def hold(self, relative: str) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-I", "-c", HOLD_LOCK,
                                    str(self.task / relative)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(process.stdout.readline().strip(), b"held")
        return process

    def release(self, process: subprocess.Popen) -> None:
        process.stdin.close()
        process.wait(timeout=30)
        process.stdout.close()

    def test_an_independent_holder_of_any_canonical_lock_refuses_before_changes(self):
        snapshot = self.tree()
        for lock in ri.LOCKS:
            with self.subTest(lock=lock):
                process = self.hold(lock)
                try:
                    status, out = self.run_process()
                finally:
                    self.release(process)
                self.assertEqual((status, out["code"], out["detail"]), (2, "lock_busy", lock))
                self.assertEqual(self.tree(), snapshot)
        status, out = self.run_process()
        self.assertEqual((status, out["status"]), (0, "installed"))

    def test_missing_or_linked_locks_refuse_and_are_never_created(self):
        for lock in ri.LOCKS:
            with self.subTest(lock=lock):
                (self.task / lock).unlink()
                snapshot = self.tree()
                error = self.assertRefused("lock_missing")
                self.assertEqual(error.detail, lock)
                self.assertEqual(self.tree(), snapshot)
                (self.task / lock).write_bytes(b"")
        outside = self.home / "outside.lock"
        outside.write_bytes(b"")
        (self.task / ri.LOCKS[0]).unlink()
        (self.task / ri.LOCKS[0]).symlink_to(outside)
        snapshot = self.tree()
        self.assertRefused("link_refused")
        self.assertEqual(self.tree(), snapshot)

    def test_lock_schema_and_overlap_are_enforced(self):
        base = self.manifest()
        bad_locks = [list(reversed(ri.LOCKS)), list(ri.LOCKS[:2]), ["claim.lock", "queue.lock"],
                     [*ri.LOCKS, "extra.lock"]]
        bad_paths = ["task.json", "task.json.claim.lock", "nightly/queue.lock",
                     "nightly/state/owner.lock", "nightly/state", "nightly",
                     "task.json/x", "nightly/queue.lock/x", "Nightly/State/Owner.lock",
                     "../x", ".git/config", "a/b/c/d/e", ".hidden"]
        for locks in bad_locks:
            with self.subTest(locks=locks):
                value = json.loads(json.dumps(base))
                value["locks"] = locks
                with self.assertRaises(ri.InstallError) as caught:
                    ri.validate_manifest(value, self.item)
                self.assertEqual(caught.exception.code, "manifest_invalid")
        for path in bad_paths:
            with self.subTest(path=path):
                value = json.loads(json.dumps(base))
                value["files"][0]["path"] = path
                with self.assertRaises(ri.InstallError) as caught:
                    ri.validate_manifest(value, self.item)
                self.assertEqual(caught.exception.code, "manifest_invalid")


class WriteSetTests(ReleaseInstallCase):
    """The gate and the installer share one write set, and it is complete."""

    def setUp(self):
        super().setUp()
        self.accept()

    def temp(self, relative: str) -> Path:
        path = self.task / relative
        return path.parent / ri.temp_name(path.name, self.digest)

    def fd_path(self, fd: int) -> str:
        info = os.fstat(fd)
        for folder, _, _ in os.walk(self.task):
            found = os.stat(folder)
            if (found.st_dev, found.st_ino) == (info.st_dev, info.st_ino):
                return folder
        return "<outside the task>"

    def mutations(self, action) -> set[str]:
        """Every path ``action`` asks the OS to create, rename, unlink or remove."""
        touched: set[str] = set()
        real = {name: getattr(os, name) for name in ("open", "mkdir", "unlink", "rmdir",
                                                     "replace", "rename")}

        def at(name, dir_fd):
            return os.path.join(self.fd_path(dir_fd), name) if dir_fd is not None else str(name)

        def spy_open(path, flags, *args, dir_fd=None, **kwargs):
            if flags & os.O_CREAT:
                touched.add(at(path, dir_fd))
            return real["open"](path, flags, *args, dir_fd=dir_fd, **kwargs)

        def single(name):
            def spy(path, *args, dir_fd=None, **kwargs):
                touched.add(at(path, dir_fd))
                return real[name](path, *args, dir_fd=dir_fd, **kwargs)
            return spy

        def pair(name):
            def spy(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
                touched.add(at(src, src_dir_fd))
                touched.add(at(dst, dst_dir_fd))
                return real[name](src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            return spy

        spies = {"open": spy_open, "mkdir": single("mkdir"), "unlink": single("unlink"),
                 "rmdir": single("rmdir"), "replace": pair("replace"), "rename": pair("rename")}
        # A spy stands in for its real function in ``os.supports_dir_fd``
        # exactly when the real function supports ``dir_fd``, so production
        # capability checks see this platform's true answer.
        supports = set(os.supports_dir_fd) | {spies[name] for name in spies
                                              if real[name] in os.supports_dir_fd}
        with mock.patch.object(ri.os, "supports_dir_fd", supports), \
                mock.patch.object(ri.os, "open", spies["open"]), \
                mock.patch.object(ri.os, "mkdir", spies["mkdir"]), \
                mock.patch.object(ri.os, "unlink", spies["unlink"]), \
                mock.patch.object(ri.os, "rmdir", spies["rmdir"]), \
                mock.patch.object(ri.os, "replace", spies["replace"]), \
                mock.patch.object(ri.os, "rename", spies["rename"]):
            action()
        return touched

    def test_the_gate_classifies_every_path_the_installer_touches(self):
        _, targets = ri.plan(str(self.state), str(self.tasks), self.item, self.digest)
        task = str(self.task)
        expected = {os.path.join(task, "task.json"), str(self.temp("task.json"))}
        for name in self.files:
            parts = name.split("/")
            expected.update(os.path.join(task, *parts[:i]) for i in range(1, len(parts)))
            expected.update({str(self.temp(name)), os.path.join(task, *parts)})
        self.assertEqual(len(targets), len(set(targets)))
        self.assertEqual(set(targets), expected)
        # 20 files and their temporaries, release/, nightly/, nightly/state/, the record pair.
        self.assertEqual(len(targets), 2 * len(self.files) + 3 + 2)
        self.assertEqual(targets, ri.plan(str(self.state), str(self.tasks), self.item,
                                          self.digest)[1])           # deterministic
        for path in targets:      # never the task folder, the task root or anything above
            self.assertTrue(path.startswith(task + os.sep), path)
        for lock in ri.LOCKS:
            self.assertNotIn(os.path.join(task, *lock.split("/")), targets)
        classified: list[list[str]] = []
        real = gate._judge_task_records

        def spy(client, paths, capacity_db, now):
            classified.append(list(paths))
            return real(client, paths, capacity_db, now)

        with self.pinned(), mock.patch.object(gate, "_judge_task_records", spy):
            decision = self.judge(shlex.join(self.words()))
        self.assertEqual((decision.permission, decision.code), ("allow", "release_install"))
        self.assertEqual(classified, [targets])
        touched = self.mutations(self.run_install)
        self.assertLessEqual(touched, set(targets))
        self.assertIn(os.path.join(task, "release"), touched)      # a created folder
        self.assertIn(str(self.temp("task.json")), touched)
        self.assertIn(str(self.temp("nightly/queue.jsonl")), touched)
        self.assertInstalled()

    def test_a_protected_temporary_denies_before_any_write(self):
        command = shlex.join(self.words())
        snapshot = self.tree()
        with self.pinned():
            for relative in ("nightly/review.json", "task.json"):
                with self.subTest(relative=relative):
                    temp = str(self.temp(relative))
                    decision = gate._judge_release_install(
                        "codex", command, state_root=str(self.state), protected=(temp,),
                        capacity_db=str(self.db))
                    self.assertEqual((decision.permission, decision.code),
                                     ("deny", "gate_state_protected"))
                    self.assertEqual(decision.repos, (temp,))
            # A name outside the write set is not this install's concern.
            generic = str(self.task / "nightly" / (".review.json" + ri.TEMP_SUFFIX))
            decision = gate._judge_release_install(
                "codex", command, state_root=str(self.state), protected=(generic,),
                capacity_db=str(self.db))
            self.assertEqual(decision.code, "release_install")
        self.assertEqual(self.tree(), snapshot)

    def test_a_preexisting_unowned_temporary_is_refused_and_kept(self):
        generic = self.task / "nightly" / (".review.json" + ri.TEMP_SUFFIX)
        generic.write_bytes(b"unrelated notes\n")
        for relative in ("nightly/review.json", "task.json"):
            with self.subTest(relative=relative):
                temp = self.temp(relative)
                temp.write_bytes(b"[someone else's notes]\n")
                snapshot = self.tree()
                error = self.assertRefused("temporary_conflict")
                self.assertEqual(error.detail, str(temp.relative_to(self.task)))
                self.assertEqual(self.tree(), snapshot)                # kept, nothing written
                temp.unlink()
        # An interrupted write of this install's own is replaced on retry.
        partial = self.temp("nightly/review.json")
        partial.write_bytes(self.files["nightly/review.json"][:9])
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertFalse(partial.exists())
        self.assertEqual(generic.read_bytes(), b"unrelated notes\n")  # other names untouched
        self.assertInstalled()


class RefusalTests(ReleaseInstallCase):
    def setUp(self):
        super().setUp()
        self.accept()

    def test_rejections_write_nothing(self):
        other = self.accept(self.fixture(item="other-task"))
        cases = {
            "manifest_not_approved": dict(digest="0" * 64),
            "manifest_task_mismatch": dict(digest=other),
            "claim_not_live": dict(now=time.time() + 700),
        }
        snapshot = self.tree()
        for code, change in cases.items():
            with self.subTest(code=code):
                self.assertRefused(code, **change)
                self.assertEqual(self.tree(), snapshot)
        self.assertRefused("task_missing", task="other-task", digest=other)
        (self.task / "nightly/queue.jsonl").write_bytes(b"changed\n")
        snapshot = self.tree()
        self.assertRefused("stale_state")
        self.assertEqual(self.tree(), snapshot)
        (self.task / "nightly/queue.jsonl").write_bytes(self.old_queue)
        self.write_record(time.time() + 600, {"release": "someone-else"})
        snapshot = self.tree()
        self.assertRefused("stale_activation")
        self.assertEqual(self.tree(), snapshot)
        self.write_record(time.time() + 3600)        # ledger lease ends first
        snapshot = self.tree()
        self.assertRefused("ledger_not_owned", now=time.time() + 650)
        self.assertEqual(self.tree(), snapshot)

    def test_claim_binding_released_at_and_nonfinite_task_json(self):
        record = self.record()
        for field, value, code in (("owner", "other", "claim_mismatch"),
                                   ("stage", "other", "claim_mismatch"),
                                   ("released_at", time.time(), "claim_not_live")):
            changed = json.loads(json.dumps(record))
            changed["workload"]["claim"][field] = value
            (self.task / "task.json").write_text(json.dumps(changed), encoding="utf-8")
            snapshot = self.tree()
            self.assertRefused(code)
            self.assertEqual(self.tree(), snapshot)
        (self.task / "task.json").write_text(
            json.dumps(record)[:-1] + ', "overflow": 1e400}', encoding="utf-8")
        snapshot = self.tree()
        self.assertRefused("task_record_unreadable")
        self.assertEqual(self.tree(), snapshot)
        status, result = self.run_process()
        self.assertEqual((status, result["status"], result["code"]),
                         (2, "refused", "task_record_unreadable"))
        self.assertEqual(self.tree(), snapshot)

    def test_gate_codes_bind_task_links_claim_and_ledger(self):
        command = shlex.join(self.words())
        with self.pinned():
            # Moving the task aside leaves a valid approval for a missing task.
            aside = self.tasks / "aside"
            self.task.rename(aside)
            self.assertEqual(self.judge(command).code, "release_install_task_missing")
            aside.rename(self.task)
            target = self.home / "outside"
            target.mkdir()
            (self.task / "release").symlink_to(target, target_is_directory=True)
            self.assertEqual(self.judge(command).code, "release_install_link")
            (self.task / "release").unlink()
            with mock.patch.object(gate, "_task_ledger_rows", side_effect=OSError):
                self.assertEqual(self.judge(command).code, "stage_db_unavailable")
            # The claim remains live and ledger-consistent, but differs from
            # the manifest that the operator authorized.
            for field in ("owner", "stage"):
                with self.subTest(field=field):
                    changed = self.manifest()
                    changed["claim"][field] = "another-" + field
                    raw = json.dumps(changed).encode()
                    approved = self.state / ri.STORE_DIR / ri.APPROVED_DIR / (sha(raw) + ".json")
                    approved.write_bytes(raw)
                    decision = self.judge(shlex.join(self.words(manifest_sha256=sha(raw))))
                    self.assertEqual((decision.allowed, decision.code),
                                     (False, "release_install_claim"))

    def test_bad_hashes_write_nothing(self):
        blob = self.state / ri.STORE_DIR / ri.BLOB_DIR / sha(self.files["nightly/review.json"])
        good = blob.read_bytes()
        blob.write_bytes(b"tampered")
        snapshot = self.tree()
        self.assertRefused("blob_hash_mismatch")
        self.assertEqual(self.tree(), snapshot)
        blob.write_bytes(good)
        approved = self.state / ri.STORE_DIR / ri.APPROVED_DIR / f"{self.digest}.json"
        approved.write_bytes(approved.read_bytes() + b" ")
        snapshot = self.tree()
        self.assertRefused("manifest_digest_mismatch")
        with self.pinned():
            self.assertEqual(self.judge(shlex.join(self.words())).code,
                             "release_install_not_approved")
        self.assertEqual(self.tree(), snapshot)

    def test_every_destination_is_preflighted_before_the_first_write(self):
        # The last payload's slot is a folder: nothing earlier may be written.
        (self.task / "nightly/queue.jsonl").unlink()
        (self.task / "nightly/queue.jsonl").mkdir()
        snapshot = self.tree()
        self.assertRefused("destination_type_refused")
        self.assertEqual(self.tree(), snapshot)
        (self.task / "nightly/queue.jsonl").rmdir()
        (self.task / "nightly/queue.jsonl").write_bytes(self.old_queue)
        # A parent that is a file.
        (self.task / "release").write_bytes(b"")
        snapshot = self.tree()
        self.assertRefused("destination_type_refused")
        self.assertEqual(self.tree(), snapshot)
        (self.task / "release").unlink()
        # This install's temporary that is not a plain file.
        stray = self.task / "nightly" / ri.temp_name("review.json", self.digest)
        stray.mkdir()
        snapshot = self.tree()
        self.assertRefused("destination_type_refused")
        self.assertEqual(self.tree(), snapshot)
        stray.rmdir()
        # A complete leftover of this install's own is replaced and gone afterwards.
        stray.write_bytes(self.files["nightly/review.json"])
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertFalse(stray.exists())

    def test_non_regular_destinations_refuse_without_writes_or_file_objects(self):
        # Present-and-replaced, absent-expected and the record itself, each as
        # a folder and a FIFO. The type is checked before any file object.
        saved = {name: (self.task / name).read_bytes()
                 for name in ("nightly/queue.jsonl", "task.json")}
        for name in ("nightly/queue.jsonl", "nightly/review.json", "task.json"):
            for kind in SPECIAL_KINDS:
                with self.subTest(name=name, kind=kind):
                    target = self.task / name
                    if name in saved:
                        target.unlink()
                    make_special(target, kind)
                    snapshot = self.tree()
                    with regular_only_fdopen():
                        error = self.assertRefused("destination_type_refused")
                    self.assertIn(target.name, error.detail)
                    self.assertEqual(self.tree(), snapshot)
                    remove_special(target, kind)
                    if name in saved:
                        target.write_bytes(saved[name])
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertInstalled()

    def test_non_regular_store_blob_refuses_without_writes(self):
        blob = self.state / ri.STORE_DIR / ri.BLOB_DIR / sha(self.files["nightly/review.json"])
        good = blob.read_bytes()
        blob.unlink()
        for kind in SPECIAL_KINDS:
            with self.subTest(kind=kind):
                make_special(blob, kind)
                snapshot = self.tree()
                with regular_only_fdopen():
                    self.assertRefused("blob_missing")
                self.assertEqual(self.tree(), snapshot)
                remove_special(blob, kind)
        blob.write_bytes(good)

    def test_every_descriptor_is_closed_exactly_once(self):
        opened: list[int] = []
        closed: list[int] = []
        real_open, real_close = os.open, os.close

        def spy_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def spy_close(fd):
            closed.append(fd)
            real_close(fd)

        blob = str(self.state / ri.STORE_DIR / ri.BLOB_DIR / sha(self.files["nightly/review.json"]))
        task_fd = real_open(str(self.task), os.O_RDONLY)
        try:
            with mock.patch.object(ri.os, "open", spy_open), \
                    mock.patch.object(ri.os, "close", spy_close):
                # A folder is refused by fstat; no file object is ever made.
                with mock.patch.object(ri.os, "fdopen", side_effect=AssertionError):
                    with self.assertRaises(ri.InstallError) as caught:
                        ri._read_at(task_fd, "nightly", ri.MAX_FILE_BYTES)
                    self.assertEqual(caught.exception.code, "destination_type_refused")
                    with self.assertRaises(ri.InstallError) as caught:
                        ri._read_regular(str(self.task / "nightly"), ri.MAX_FILE_BYTES,
                                         "payload_missing")
                    self.assertEqual(caught.exception.code, "payload_missing")
                # Wrapping a regular file fails: the descriptor is still closed, once.
                failure = OSError(errno.EIO, "simulated fdopen failure")
                with mock.patch.object(ri.os, "fdopen", side_effect=failure):
                    with self.assertRaises(ri.InstallError) as caught:
                        ri._read_at(task_fd, "task.json", ri.MAX_RECORD_BYTES)
                    self.assertEqual(caught.exception.code, "io_error")
                    with self.assertRaises(ri.InstallError) as caught:
                        ri._read_regular(blob, ri.MAX_FILE_BYTES, "blob_missing")
                    self.assertEqual(caught.exception.code, "blob_missing")
                # The ordinary path closes through the file object, also once.
                data, _ = ri._read_at(task_fd, "task.json", ri.MAX_RECORD_BYTES)
                with self.assertRaises(OSError):
                    os.fstat(opened[-1])                           # already closed by its file
                self.assertEqual(data, (self.task / "task.json").read_bytes())
        finally:
            real_close(task_fd)
        self.assertEqual(len(opened), 5)
        self.assertEqual(sorted(closed), sorted(opened[:4]))      # the fifth closes via its file

    def test_links_protected_paths_and_nested_repositories_refuse(self):
        command = shlex.join(self.words())
        (self.task / "release").symlink_to(self.state, target_is_directory=True)
        snapshot = self.tree()
        with self.pinned():
            self.assertEqual(self.judge(command).code, "gate_state_protected")
        self.assertRefused("link_refused")
        self.assertEqual(self.tree(), snapshot)
        (self.task / "release").unlink()
        (self.task / ".git").mkdir()
        with self.pinned():
            self.assertEqual(self.judge(command).code, "release_install_repository")
        self.assertRefused("nested_repository")
        (self.task / ".git").rmdir()
        (self.task / "nightly/.git").mkdir()
        snapshot = self.tree()
        self.assertRefused("nested_repository")
        self.assertEqual(self.tree(), snapshot)

    def test_non_posix_refuses_and_import_needs_no_fcntl(self):
        self.assertNotIn("fcntl", vars(ri))
        snapshot = self.tree()
        with mock.patch.object(ri, "_supported", return_value=False):
            self.assertRefused("unsupported_platform")
            with self.assertRaises(ri.InstallError) as caught:
                ri.accept(str(self.state), str(self.payload / "manifest.json"),
                          str(self.payload), str(self.tasks), str(self.db))
            self.assertEqual(caught.exception.code, "unsupported_platform")
        self.assertEqual(self.tree(), snapshot)

    def test_only_the_canonical_form_is_recognised(self):
        good = self.words()
        variants = [
            good[:2] + [f"PYTHONPATH={self.home}"] + good[2:],             # dependency path
            good[:-4] + good[-2:] + good[-4:-2],                           # reordered flags
            good[:-1] + ["--extra"],
            self.words(tasks_root=str(self.home)),                         # other task root
            self.words(installer=str(self.home / "release_install.py")),   # unpinned file
            self.words(python="/nonexistent/python3"),                     # unpinned interpreter
            [sys.executable, INSTALLER, *good[8:]],
            [sys.executable, "-m", "agent_bridge.orchestration.release_install", *good[8:]],
            [sys.executable, INSTALLER, "accept", "--state-root", str(self.state)],
        ]
        with self.pinned():
            for index, words in enumerate(variants):
                with self.subTest(words=words):
                    decision = self.judge(shlex.join(words))
                    self.assertEqual((decision.allowed, decision.code),
                                     (False, "release_install_not_approved" if index == 2
                                      else "release_install_unresolved"))
            self.assertEqual(self.judge(shlex.join(variants[1])).code, "release_install_unresolved")
        self.assertIsNone(gate._judge_release_install(
            "codex", f"cat {shlex.quote(INSTALLER)}", state_root=str(self.state),
            protected=(), capacity_db=str(self.db)))
        self.assertEqual(ri.main(["install", "--task", self.item]), 2)


class RecoveryTests(ReleaseInstallCase):
    def setUp(self):
        super().setUp()
        self.accept()

    @staticmethod
    def fail_on(name: str):
        def hook(written: str):
            if written == name:
                raise OSError("simulated fsync failure after rename")
        return hook

    def test_post_rename_failure_on_a_payload_rolls_back_verified(self):
        snapshot = self.tree()
        with mock.patch.object(ri, "_FAULT_HOOK", self.fail_on("launcher_05.py")):
            error = self.assertRefused("write_failed")
        self.assertIn("rolled back", error.detail)
        self.assertEqual(self.tree(), snapshot)

    def test_post_rename_failure_on_activation_rolls_back_record_and_payloads(self):
        snapshot = self.tree()
        with mock.patch.object(ri, "_FAULT_HOOK", self.fail_on("task.json")):
            error = self.assertRefused("write_failed")
        self.assertIn("rolled back", error.detail)
        self.assertEqual(self.tree(), snapshot)
        self.assertEqual(self.record()[FIELD], {"release": "r0"})
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertInstalled()

    def test_final_verification_failure_rolls_back(self):
        snapshot = self.tree()
        with mock.patch.object(ri, "_verify_final",
                               side_effect=ri.InstallError("verify_failed", "simulated")):
            error = self.assertRefused("verify_failed")
        self.assertIn("rolled back", error.detail)
        self.assertEqual(self.tree(), snapshot)

    def test_unrestorable_activation_never_reverts_payloads(self):
        restore = ri._restore

        def no_record(item_fd, parts, previous, digest):
            if parts == [ri.TASK_RECORD]:
                raise OSError("simulated")
            return restore(item_fd, parts, previous, digest)

        with mock.patch.object(ri, "_FAULT_HOOK", self.fail_on("task.json")), \
                mock.patch.object(ri, "_restore", no_record):
            error = self.assertRefused("rollback_incomplete")
        self.assertNotIn("rolled back", error.detail)
        self.assertInstalled()          # active record, so every payload stays new
        self.assertEqual(self.run_install()["status"], "already_installed")

    def test_interruption_completes_forward_on_retry(self):
        # A crash leaves no chance to roll back: simulate it, then retry.
        with mock.patch.object(ri, "_FAULT_HOOK", self.fail_on("launcher_05.py")), \
                mock.patch.object(ri, "_rollback", return_value=True):
            self.assertRefused("write_failed")
        self.assertEqual(self.record()[FIELD], {"release": "r0"})     # never activated early
        self.assertEqual(self.run_install()["status"], "installed")
        self.assertEqual(self.run_install()["status"], "already_installed")
        self.assertInstalled()

    def test_interrupted_restore_with_previous_bytes_requires_manual_recovery(self):
        previous = (self.task / "task.json").read_bytes()
        self.run_install()
        # A crash during restoration leaves old bytes in the temporary while
        # the destination still carries the activated record. Preserve it for
        # operator inspection; automatic recovery of this window is deferred.
        temporary = self.task / ri.temp_name("task.json", self.digest)
        temporary.write_bytes(previous)
        snapshot = self.tree()
        error = self.assertRefused("temporary_conflict")
        self.assertEqual(error.detail, temporary.name)
        self.assertEqual(self.tree(), snapshot)
        status, result = self.run_process()
        self.assertEqual((status, result["status"], result["code"], result["detail"]),
                         (2, "refused", "temporary_conflict", temporary.name))
        self.assertEqual(self.tree(), snapshot)
        temporary.unlink()  # operator removes the inspected rollback temporary
        self.assertEqual(self.run_install()["status"], "already_installed")
        self.assertInstalled()

    def test_interrupted_payload_restore_names_the_nested_temporary(self):
        # Use previous bytes that are not a prefix of the new queue.
        self.old_queue = b'{"entry": 0}\n'
        (self.task / "nightly/queue.jsonl").write_bytes(self.old_queue)
        (self.payload / "manifest.json").write_text(json.dumps(self.manifest()), encoding="utf-8")
        self.accept()
        self.run_install()
        temporary = self.task / "nightly" / ri.temp_name("queue.jsonl", self.digest)
        temporary.write_bytes(self.old_queue)
        snapshot = self.tree()
        error = self.assertRefused("temporary_conflict")
        self.assertEqual(error.detail, str(temporary.relative_to(self.task)))
        self.assertEqual(self.tree(), snapshot)


if __name__ == "__main__":
    unittest.main()
