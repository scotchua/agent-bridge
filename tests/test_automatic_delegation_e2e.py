"""The complete automatic-delegation workflow, driven end to end.

Every other test module here checks one component. This one runs the workflow
a user actually gets, in a temporary home, through the real parts:

* the gate hook **installed** into an isolated ``~/.claude/settings.json`` and
  ``$CODEX_HOME/hooks.json`` by the real installer, then invoked through the
  installed launcher as a subprocess;
* the real orchestration MCP server as a **subprocess over stdio**, which is
  the surface an assistant actually talks to;
* the real ``ExecutionQueue`` and the real ``SubprocessHarnessExecutor``
  running the real ``claude_task.py`` and ``codex_task.py``, which create real
  git worktrees, capture a real patch, re-apply it to a second real worktree,
  run verification under the host's real confinement backend, and snapshot the
  source repository for integrity;
* the real local lane: automatic intake, the durable queue, the service loop,
  the worker child adapter, and a real HTTP round trip to a model service;
* the real audit report over the records all of that left behind.

**What is standing in, stated exactly.** The provider CLIs and the local model
are stand-in executables (``tests/fakes/fake_exec_*.py``,
``tests/fakes/fake_local_worker.py``). ``codex_task.py`` runs through
``tests/fixtures/codex_task_isolated_home.py``, which only lets CLI promotion
admission treat the temporary home as the account home. No Claude, Codex or Ollama account is
contacted and no allowance is spent. So this proves the dispatch machinery,
the enforcement, the receipts and the recovery; it does not prove any
provider's own login or model behaviour. That needs the same commands run
against signed-in CLIs on a real host, which is a separate, authorised step.

Everything else here is the production code path.
"""

from __future__ import annotations

import errno
import json
import os
# Suppress desktop alerts in tests, including subprocesses that inherit this environment.
os.environ["AGENT_BRIDGE_NO_DESKTOP_ALERTS"] = "1"
os.environ["AGENT_BRIDGE_NO_AUTO_REQUALIFY"] = "1"
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKES = Path(__file__).resolve().parent / "fakes"
# codex_task.py itself, run through a test-only launcher that treats the
# temporary HOME as the account home; admission refuses any other HOME.
CODEX_TASK_LAUNCHER = Path(__file__).resolve().parent / "fixtures" / "codex_task_isolated_home.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge import store  # noqa: E402
from agent_bridge.capacity_router import CapacityObservation, StageRouter  # noqa: E402
from agent_bridge.execution import hostenv  # noqa: E402
from agent_bridge.localq.spool import ResourceSnapshot  # noqa: E402
from agent_bridge.orchestration import audit, autodecide, autoroute, gate  # noqa: E402
from agent_bridge.orchestration.execution_queue import (  # noqa: E402
    ExecutionQueue, Harnesses, SubprocessHarnessExecutor,
    reserve_nothing,
)
import verification_capabilities

def _verify_python() -> str | None:
    """The interpreter name to verify with, or None if this host has neither.

    ``sys.executable`` cannot be used: ``verify_policy`` requires a program
    named without a path, on purpose. So the name has to be bare, and which
    bare name exists is a property of the host. This was hardcoded to
    ``python``, which cost a reviewer three failures on macOS, where a bare
    ``python`` has not existed since the system Python 2 was removed and the
    setup documentation says ``python3`` for that reason. Some Windows
    installs are the other way round. Probing is the only honest answer, and
    a host with neither skips rather than reporting a failure that is about
    the machine instead of the code.
    """
    for name in ("python3", "python"):
        if shutil.which(name):
            return name
    return None


VERIFY_PYTHON = _verify_python()
#: A verification command the allowlist accepts and that needs no third-party
#: package, so the synthetic repository can actually be verified anywhere.
VERIFY = [VERIFY_PYTHON or "python3", "-m", "unittest", "discover", "-s", ".",
          "-p", "test_calc.py"]
#: Applied to every test whose assertion depends on verification running.
needs_python = unittest.skipUnless(
    VERIFY_PYTHON, "no bare python3 or python on PATH; verification cannot run")

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = ("import unittest\nimport calc\n\n\n"
        "class AddTest(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(calc.add(2, 2), 4)\n")


class PortableSampler:
    """A resource reading that works on every host the suite runs on.

    ``localq.runtime.MacSampler`` shells out to macOS-only probes. The queue
    takes a sampler through a seam precisely so the lane can be exercised
    elsewhere; this reports a machine with capacity so admission is about the
    routing policy under test rather than about this host's load.
    """

    def __init__(self, clock=time.time):
        self.clock = clock
        self.last_details = {"source": "portable-test-sampler"}

    def sample(self):
        return ResourceSnapshot(self.clock(), "normal", "normal", True, 600.0, 0.0,
                                cpu_idle_ratio=0.9)


class ModelService(BaseHTTPRequestHandler):
    """A stand-in model endpoint. Real HTTP, real request and response bodies."""

    requests: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append((self.path, payload))
        body = json.dumps({
            "model": "stand-in-local-model",
            "response": "SUMMARY: three synthetic log lines describe one "
                        "timeout and two retries.",
            "done": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, timeout=120,
                          capture_output=True)


class Workflow(unittest.TestCase):
    """One temporary home holding everything a real installation would."""

    maxDiff = None

    @classmethod
    def setUpClass(cls):
        try:
            cls.backend = hostenv.confinement("synthetic")
        except hostenv.HostCapabilityError as exc:
            raise unittest.SkipTest(
                "this host cannot confine verification commands, so the "
                f"execution lanes refuse by design: {exc.code}") from None

    def setUp(self):
        process_patch = mock.patch.object(gate, "_process_parent", side_effect=OSError("test process table"))
        process_patch.start()
        self.addCleanup(process_patch.stop)
        # Repo-default verification now discovers this workflow inside an
        # already-confined job. Probe and record unsupported nested/loopback
        # capabilities using the same helpers as the other harness suites.
        verification_capabilities.requires_nested_confinement(self)
        verification_capabilities.requires_loopback(self)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

        # An isolated home. Nothing here touches the real user's settings.
        self.home = self.base / "home"
        self.codex_home = self.home / ".codex"
        (self.home / ".claude").mkdir(parents=True)
        self.codex_home.mkdir(parents=True)
        self.lane_claude_store = self.home / ".agent-bridge" / "claude-home"
        self.lane_claude_store.mkdir(parents=True)
        self.lane_codex_home = self.home / ".agent-bridge" / "codex-home"
        self.lane_codex_home.mkdir(parents=True)
        for path in (self.home / ".agent-bridge", self.lane_claude_store,
                     self.lane_codex_home):
            os.chmod(path, 0o700)

        # Stand-in provider CLIs and local worker.
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for name, source in (("claude", "fake_exec_claude.py"),
                             ("codex", "fake_exec_codex.py"),
                             ("local-worker", "fake_local_worker.py")):
            target = self.bin / name
            shutil.copy(FAKES / source, target)
            os.chmod(target, 0o755)
        self.control = {"mode": "ok", "write": {"calc.py": FIXED}}
        self.write_control()

        # The synthetic repository. Invented material, a deliberate bug.
        self.repo = self.base / "repo"
        self.repo.mkdir()
        git("init", "-q", ".", cwd=self.repo)
        git("config", "user.email", "synthetic@example.invalid", cwd=self.repo)
        git("config", "user.name", "Synthetic", cwd=self.repo)
        (self.repo / "calc.py").write_text(BUGGY, encoding="utf-8")
        (self.repo / "test_calc.py").write_text(TEST, encoding="utf-8")
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "synthetic seed with a deliberate bug", cwd=self.repo)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.repo),
                                   capture_output=True, text=True, timeout=60,
                                   check=True).stdout.strip()
        self.brief = self.base / "brief.txt"
        self.brief.write_text("Fix calc.add so that it returns the sum. "
                              "Change only calc.py.\n", encoding="utf-8")

        # State, queues and the one configuration both the gate and the
        # worker read.
        self.state = self.base / "state"
        (self.state / "routing").mkdir(parents=True)
        os.chmod(self.state, 0o700)
        self.local_root = self.state / "local-queue"
        self.exec_root = self.state / "execution-queue"
        self.worker_state = self.state / "local-worker-state"
        self.worker_state.mkdir()
        os.chmod(self.worker_state, 0o700)
        self.db = self.state / "capacity.sqlite3"
        self.config = self.base / "orchestration.json"
        self.config.write_text(json.dumps({
            "config_version": "1",
            "state_root": str(self.state),
            "local_queue_root": str(self.local_root),
            "gate_mode": "routing", "capacity_db": str(self.db),
            "worker_executable": str(self.bin / "local-worker"),
            "worker_state": str(self.worker_state),
            "execution_queue_root": str(self.exec_root),
            "codex_task_executable": str(CODEX_TASK_LAUNCHER),
            "claude_task_executable": str(ROOT / "src/agent_bridge/execution/claude_task.py"),
            "python_executable": os.path.realpath(sys.executable),
            "claude_config_dir": str(self.lane_claude_store),
            "interval_seconds": 1.0,
        }, indent=2), encoding="utf-8")
        os.chmod(self.config, 0o600)

        # The model service, for the local lane.
        ModelService.requests = []
        try:
            self.http = ThreadingHTTPServer(("127.0.0.1", 0), ModelService)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                self.skipTest(f"loopback bind refused: {exc}")
            raise
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_http)
        (self.worker_state / "endpoint.txt").write_text(
            f"http://127.0.0.1:{self.http.server_port}", encoding="utf-8")

    def _stop_http(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=10)

    # ------------------------------------------------------------- fixtures

    def write_control(self):
        (self.home / "fake-exec.json").write_text(json.dumps(self.control),
                                                  encoding="utf-8")

    def write_policy(self, **entry):
        document = {"version": 1, "prefer": ["codex", "claude", "local"],
                    "repos": {str(self.repo): entry}}
        path = Path(autoroute.policy_path(str(self.state)))
        path.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(path, 0o600)

    def observe(self, route, seconds=3600):
        router = StageRouter(str(self.db))
        now = time.time()
        router.observe_capacity(CapacityObservation(
            route=route, observed_at=now, fresh_until=now + seconds,
            available=True, source="e2e-operator-observation"), trusted=True)

    def env(self):
        return {**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                "PYTHONPATH": str(ROOT / "src")}

    # --------------------------------------------------------------- drivers

    def install_gate(self):
        """The real installer, into the isolated home."""
        return gate.install(str(self.home), str(ROOT), str(self.config),
                            ("claude", "codex"), apply=True)

    def run_installed_hook(self, client, payload):
        """Through the launcher the installer wrote, as the host would."""
        command = gate.hook_command(str(ROOT), client, str(self.config))
        completed = subprocess.run(command, shell=True, input=json.dumps(payload).encode(),
                                   capture_output=True, timeout=180, env=self.env())
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def edit_attempt(self, client, relative="calc.py"):
        """One gated edit, using the editing tool that client actually has.

        Codex has no ``Edit`` tool: its editing tool is ``apply_patch``. This
        helper sent ``Edit`` for both clients, so every codex call classified
        as not gated and was allowed without the receipt being read at all.
        Two assertions elsewhere in this file rested on that, and both were
        vacuous: that codex may edit a repository whose stage it owns, and
        that the allowed edit was judged against the existing receipt rather
        than producing a second decision.
        """
        if client == "codex":
            payload = {"tool_name": "apply_patch", "tool_input": {
                "input": f"*** Begin Patch\n*** Update File: {relative}\n"
                         "@@\n-x\n+y\n*** End Patch\n"}}
        else:
            payload = {"tool_name": "Edit",
                       "tool_input": {"file_path": str(self.repo / relative)}}
        return self.run_installed_hook(client, {
            "hook_event_name": "PreToolUse", **payload, "cwd": str(self.repo)})

    def mcp(self, caller, calls):
        """The orchestration MCP server as a subprocess over stdio."""
        frames = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}]
        for index, (name, arguments) in enumerate(calls, start=2):
            frames.append({"jsonrpc": "2.0", "id": index, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}})
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.server",
             "--caller", caller, "--config", str(self.config)],
            input=("\n".join(json.dumps(frame) for frame in frames) + "\n").encode(),
            capture_output=True, timeout=300, env=self.env())
        self.assertEqual(completed.returncode, 0, completed.stderr)
        replies = {}
        for line in completed.stdout.decode("utf-8").splitlines():
            if not line.strip():
                continue
            message = json.loads(line)
            replies[message.get("id")] = message
        return replies

    def tool_result(self, replies, request_id):
        return replies[request_id]["result"]["structuredContent"]

    def execution_queue(self):
        """The real queue with the real harness executor."""
        return ExecutionQueue(str(self.exec_root), SubprocessHarnessExecutor(Harnesses(
            codex=CODEX_TASK_LAUNCHER,
            claude=ROOT / "src/agent_bridge/execution/claude_task.py",
            python=Path(os.path.realpath(sys.executable)),
            claude_config_dir=self.lane_claude_store)),
            recover_interrupted=False, model_reserved=reserve_nothing,
            state_root=str(self.state))

    def drain_execution(self, expected=1):
        """Run the worker's own loop body against the real harnesses.

        ``HOME`` and ``PATH`` must be the isolated ones while this runs: the
        harnesses read ``Path.home()`` for the lane's store and resolve the
        provider executable on ``PATH``.
        """
        previous = {key: os.environ.get(key) for key in ("HOME", "PATH", "CODEX_HOME")}
        os.environ.update({key: value for key, value in self.env().items()
                           if key in ("HOME", "PATH", "CODEX_HOME")})
        try:
            queue = self.execution_queue()
            results = []
            for _ in range(expected):
                result = queue.run_once(f"e2e-worker-{len(results)}")
                if result is None:
                    break
                results.append(result)
            return results
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class TheUserWorkflow(Workflow):
    def test_install_decide_dispatch_verify_and_audit(self):
        """One pass through everything, in the order a user meets it."""

        # 1. Install. The real installer writes both hook entries.
        report = self.install_gate()
        self.assertTrue(report["applied"])
        settings = json.loads((self.home / ".claude" / "settings.json").read_text())
        self.assertTrue(any(gate._is_ours(item)
                            for item in settings["hooks"]["PreToolUse"]))
        hooks = json.loads((self.codex_home / "hooks.json").read_text())
        self.assertTrue(any(gate._is_ours(item)
                            for item in hooks["hooks"]["PreToolUse"]))

        # 2. The operator classifies the repository and reports peer capacity.
        self.write_policy(classification="synthetic",
                          allowed_routes=["claude", "codex"])
        self.observe("codex")

        # 3. Claude Code tries to edit. Nobody said "send this to Codex".
        result = self.edit_attempt("claude")
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertTrue(reason.endswith("[routed_elsewhere]"), reason)
        self.assertIn("routed to codex", reason)

        receipt = gate.read_receipt(str(self.state), str(self.repo))
        self.assertTrue(receipt["automatic"])
        self.assertEqual(receipt["owner_route"], "codex")
        self.assertEqual(receipt["code"], "routed_peer_implementation")

        intent = autodecide.read_intent(str(self.state), str(self.repo))
        self.assertEqual(intent["next_call"], "execution_dispatch")

        # 4. The assistant makes the one call the gate named, through the
        #    real MCP server. No stage_register, no stage_claim.
        replies = self.mcp("claude", [("execution_dispatch", {
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief),
            "base": self.head, "classification": "synthetic", "model": "default",
            "effort": "medium", "verify_argv": [VERIFY],
            "item_id": intent["item_id"], "stage": intent["stage"],
            "owner_id": intent["owner_id"],
            "stage_revision": intent["stage_revision"]})])
        dispatched = self.tool_result(replies, 2)
        self.assertTrue(dispatched["ok"], dispatched)
        self.assertEqual(dispatched["state"], "queued")
        job_id = dispatched["job_id"]

        # The intent is met, so it leaves the audit's bypass column.
        self.assertIsNone(autodecide.read_intent(str(self.state), str(self.repo)))

        # 5. The worker runs the real Codex harness.
        states = self.drain_execution()
        self.assertEqual([row["state"] for row in states], ["complete"], states)

        # 6. The assistant reads the receipt back through the MCP server.
        replies = self.mcp("claude", [("execution_result", {"job_id": job_id})])
        outcome = self.tool_result(replies, 2)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["state"], "complete")
        for permission in ("permission_to_apply", "permission_to_commit",
                           "permission_to_push", "permission_to_merge"):
            self.assertFalse(outcome[permission])
        harness = outcome["harness"]
        self.assertTrue(harness["harness_ok"])
        self.assertEqual(harness["harness_status"], "complete")
        self.assertEqual(harness["harness_verdict"], "read")

        # 7. The patch exists, is unapplied, and the source is untouched.
        job_dir = self.exec_root / job_id
        patches = list((job_dir / "harness").glob("*/changes.patch"))
        self.assertEqual(len(patches), 1, list((job_dir / "harness").iterdir()))
        patch = patches[0].read_text(encoding="utf-8")
        self.assertIn("-    return a - b", patch)
        self.assertIn("+    return a + b", patch)
        self.assertEqual((self.repo / "calc.py").read_text(encoding="utf-8"), BUGGY)
        self.assertEqual(subprocess.run(
            ["git", "status", "--porcelain=v2", "--untracked-files=all"],
            cwd=str(self.repo), capture_output=True, text=True, timeout=60,
            check=True).stdout, "")

        # 8. The verification really ran, under this host's real confinement.
        lane = json.loads((patches[0].parent / "receipt.json").read_text())
        self.assertEqual(lane["status"], "complete")
        self.assertEqual(lane["verification_confinement"], self.backend.name)
        self.assertTrue(lane["confinement_denies_network"])
        self.assertEqual([row["returncode"] for row in lane["verification"]], [0])
        self.assertEqual(lane["verification"][0]["argv"], VERIFY)
        self.assertTrue(lane["source_integrity_match"])
        self.assertTrue(lane["fresh_worktree_patch_match"])
        self.assertFalse(lane["permission_to_land"])
        # Neither worktree is left behind.
        self.assertTrue(lane["cleanup"]["generation_removed"])
        self.assertTrue(lane["cleanup"]["verification_removed"])

        # 9. Codex, which owns the stage, may edit the repository. Through
        # apply_patch, which is the editing tool Codex actually has: driven
        # with "Edit" this call was not gated at all and proved nothing.
        self.assertEqual(self.edit_attempt("codex"), {})

        # 10. The audit accounts for all of it.
        document = audit.report(str(self.state), home=str(self.home),
                                config_path=str(self.config), since_hours=0.0)
        self.assertEqual(document["routed"]["count"], 1)
        self.assertEqual(document["routed"]["by_route"], {"codex": 1})
        self.assertEqual(document["eligible"]["count"], 1)
        # One decision, not one per tool call: Codex's allowed edit above
        # was judged against the receipt that already existed.
        self.assertEqual(document["automatic_share"]["decisions"], 1)
        self.assertEqual(document["automatic_share"]["made_automatically"], 1)
        self.assertEqual(
            document["automatic_share"]["made_by_an_agent_calling_routing_decide"], 0)
        self.assertEqual(
            document["bypasses"]["observed"]["routed_but_never_dispatched"]["count"], 0)
        self.assertEqual(document["bypasses"]["observed"]["clients_without_the_hook"], [])
        self.assertEqual(document["failures"]["gate"]["count"], 0)
        self.assertEqual(document["failures"]["execution_queue"]["states"],
                         {"complete": 1})
        self.assertTrue(document["hook_coverage"]["claude"]["installed"])
        self.assertTrue(document["hook_coverage"]["codex"]["installed"])
        self.assertTrue(document["hook_coverage"]["claude"]["automatic_routing"])
        # And it still says what it cannot see.
        self.assertTrue(document["bypasses"]["not_countable"])


class BothDirections(Workflow):
    """Codex to Claude and Claude to Codex, through the same queue."""

    def dispatch(self, caller, provider, item_suffix):
        # execution_dispatch now derives classification from the operator's
        # policy rather than the caller's own claim; admit this repo for
        # both routes so the dispatch below is eligible, matching what the
        # call itself asserts.
        self.write_policy(classification="synthetic", allowed_routes=["claude", "codex"])
        router = StageRouter(str(self.db))
        now = time.time()
        router.observe_capacity(CapacityObservation(
            route=provider, observed_at=now, fresh_until=now + 3600,
            available=True, source="e2e-operator-observation"), trusted=True)
        item = f"e2e-{item_suffix}"
        router.register(item, "implement", allowed_routes=[provider])
        owned = router.assign(item, "implement", owner_id=f"{caller}-session",
                              lease_seconds=1800, expected_revision=0)
        replies = self.mcp(caller, [("execution_dispatch", {
            "provider": provider, "repo": str(self.repo), "brief": str(self.brief),
            "base": self.head, "classification": "synthetic", "model": "default"
            if provider == "codex" else "sonnet", "effort": "medium",
            "verify_argv": [VERIFY], "item_id": item, "stage": "implement",
            "owner_id": owned["owner_id"], "stage_revision": owned["revision"]})])
        result = self.tool_result(replies, 2)
        self.assertTrue(result["ok"], result)
        return result["job_id"]

    def test_codex_to_claude_and_claude_to_codex_both_produce_verified_patches(self):
        codex_to_claude = self.dispatch("codex", "claude", "c2c")
        claude_to_codex = self.dispatch("claude", "codex", "c2x")

        states = self.drain_execution(expected=2)
        self.assertEqual(sorted(row["state"] for row in states),
                         ["complete", "complete"], states)

        for job_id, provider in ((codex_to_claude, "claude"),
                                 (claude_to_codex, "codex")):
            receipt = json.loads(
                (self.exec_root / job_id / "receipt.json").read_text())
            self.assertEqual(receipt["state"], "complete", receipt)
            self.assertEqual(receipt["provider"], provider)
            lane = json.loads(next(
                (self.exec_root / job_id / "harness").glob("*/receipt.json")
            ).read_text())
            self.assertEqual(lane["status"], "complete")
            self.assertEqual(lane["route"], f"{provider}-subscription-cli")
            self.assertTrue(lane["source_integrity_match"])
            self.assertEqual([row["returncode"] for row in lane["verification"]], [0])
            # The repaired git resolution and confinement selection, recorded.
            self.assertEqual(lane["git_executable"], str(hostenv.resolve_git()))
            self.assertEqual(lane["verification_confinement"], self.backend.name)

        # One source repository, two independent unapplied patches, untouched.
        self.assertEqual((self.repo / "calc.py").read_text(encoding="utf-8"), BUGGY)

    def test_a_caller_cannot_dispatch_to_its_own_provider(self):
        # Admit the repo for both routes so the self-dispatch attempt below
        # reaches the caller/provider check it means to exercise, rather
        # than being refused earlier for having no eligible route at all.
        self.write_policy(classification="synthetic", allowed_routes=["claude", "codex"])
        router = StageRouter(str(self.db))
        now = time.time()
        router.observe_capacity(CapacityObservation(
            route="claude", observed_at=now, fresh_until=now + 3600,
            available=True, source="e2e-operator-observation"), trusted=True)
        router.register("self-dispatch", "implement", allowed_routes=["claude"])
        owned = router.assign("self-dispatch", "implement", owner_id="claude-session",
                              lease_seconds=1800, expected_revision=0)
        replies = self.mcp("claude", [("execution_dispatch", {
            "provider": "claude", "repo": str(self.repo), "brief": str(self.brief),
            "base": self.head, "classification": "synthetic", "model": "sonnet",
            "effort": "medium", "verify_argv": [VERIFY], "item_id": "self-dispatch",
            "stage": "implement", "owner_id": owned["owner_id"],
            "stage_revision": owned["revision"]})])
        result = self.tool_result(replies, 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "provider_not_eligible_for_caller")

    def test_paid_fallback_is_refused_at_the_queue(self):
        self.write_policy(classification="synthetic", allowed_routes=["claude", "codex"])
        router = StageRouter(str(self.db))
        now = time.time()
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=now, fresh_until=now + 3600,
            available=True, source="e2e-operator-observation"), trusted=True)
        router.register("paid", "implement", allowed_routes=["codex"])
        owned = router.assign("paid", "implement", owner_id="claude-session",
                              lease_seconds=1800, expected_revision=0)
        replies = self.mcp("claude", [("execution_dispatch", {
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief),
            "base": self.head, "classification": "synthetic", "model": "default",
            "effort": "medium", "verify_argv": [VERIFY], "item_id": "paid",
            "stage": "implement", "owner_id": owned["owner_id"],
            "stage_revision": owned["revision"], "paid_fallback": True})])
        result = self.tool_result(replies, 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "paid_fallback_forbidden")


class LocalLane(Workflow):
    """Either assistant, to a local model, with the admission automatic.

    The docstring used to say "without anyone asking for it", and an
    adversarial review was right that this test does not show that: it calls
    ``work_route_local`` itself. What is automatic here is everything after
    that call. The gate cannot route file edits to a local worker that does
    not edit files, so the choice of lane is the assistant's; the
    classification, the privacy refusal, the submission and the absence of
    any paid fallback are not.
    """

    def route_local(self, caller, text, task_type="log_triage",
                    classification="internal_nonclient"):
        replies = self.mcp(caller, [("work_route_local", {
            "task_type": task_type, "input": text, "priority": "interactive",
            "classification": classification, "purpose": "work"})])
        return self.tool_result(replies, 2)

    def drain_local(self):
        from agent_bridge.localq.service import Service

        service = Service(str(self.local_root), str(self.bin / "local-worker"),
                          str(self.worker_state), sampler=PortableSampler())
        return service.once()

    def test_eligible_mechanical_text_is_admitted_and_drafted_automatically(self):
        text = "\n".join(f"2026-09-15T10:{minute:02d}:00 WARN retry {minute}"
                         for minute in range(40))
        decision = self.route_local("codex", text)
        # The intake classified and submitted with nothing further asked of
        # anyone. The call itself was the assistant's: see the class docstring.
        self.assertTrue(decision["ok"], decision)
        self.assertEqual(decision["decision"], "local")
        self.assertEqual(decision["reason"], "eligible_mechanical_work")
        self.assertEqual(decision["fallback"], "none")
        self.assertTrue(decision["receipt_id"])
        job_id = decision["job_id"]

        self.drain_local()

        replies = self.mcp("codex", [("work_result", {"job_id": job_id})])
        result = self.tool_result(replies, 2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["ready"])
        self.assertEqual(result["disposition"], {"executor": "child",
                                                 "outcome": "complete"})
        # The draft came back from the model service, and stays a draft.
        self.assertEqual(result["result"]["output"]["task"], "log_triage")
        self.assertIn("SUMMARY", result["result"]["output"]["text"])
        # A real HTTP round trip to the model service happened.
        self.assertEqual(len(ModelService.requests), 1)
        self.assertEqual(ModelService.requests[0][0], "/api/generate")

    def test_both_assistants_can_reach_the_local_lane(self):
        text = "\n".join(f"line {index} of synthetic material" for index in range(60))
        for caller in ("claude", "codex"):
            decision = self.route_local(caller, text + f"\ncaller {caller}")
            self.assertEqual(decision["decision"], "local", decision)
            self.assertEqual(decision["caller"], caller)

    def test_client_derived_material_is_refused_on_the_private_worker(self):
        # Operator, 2026-09-24: the on-device model takes client data, but only
        # through the certified Gemma backend once the Ollama safety check
        # passes (ollama-gate design v3, section 1a). This harness runs the
        # private worker, so client-derived work is refused at admission.
        text = "\n".join(f"line {index}" for index in range(60))
        decision = self.route_local("claude", text, classification="client_derived")
        self.assertEqual(decision, {"ok": False, "error": "client_data_backend_unsupported"})

    def test_an_unclassified_unit_is_still_refused_with_no_cloud_fallback(self):
        text = "\n".join(f"line {index}" for index in range(60))
        decision = self.route_local("claude", text, classification="unclassified")
        self.assertEqual(decision["decision"], "refused")
        self.assertEqual(decision["reason"], "classification_refused")
        self.assertEqual(decision["fallback"], "none")
        self.assertIsNone(decision["job_id"])

    def test_work_needing_judgment_is_refused_rather_than_sent_local(self):
        text = "\n".join(f"line {index}" for index in range(60))
        decision = self.route_local("claude", text, task_type="design_review")
        self.assertEqual(decision["decision"], "refused")
        self.assertEqual(decision["reason"], "task_requires_cloud_or_human_judgment")

    def test_the_routing_receipt_is_immutable(self):
        text = "\n".join(f"line {index}" for index in range(60))
        first = self.route_local("claude", text)
        again = self.route_local("claude", text)
        self.assertEqual(first["receipt_id"], again["receipt_id"])
        self.assertTrue(again["deduplicated"])


class RestartRecovery(Workflow):
    """A worker that dies mid-job must never silently repeat a provider send."""

    def queued_job(self):
        # execution_dispatch now derives classification from the operator's
        # policy rather than trusting the caller's own claim (an adversarial
        # review found the old handler took a caller-supplied
        # "classification" argument at face value), so this repo must
        # actually be classified and codex actually admitted, matching what
        # the dispatch call below asserts.
        self.write_policy(classification="synthetic", allowed_routes=["claude", "codex"])
        router = StageRouter(str(self.db))
        now = time.time()
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=now, fresh_until=now + 3600,
            available=True, source="e2e-operator-observation"), trusted=True)
        router.register("restart", "implement", allowed_routes=["codex"])
        owned = router.assign("restart", "implement", owner_id="claude-session",
                              lease_seconds=1800, expected_revision=0)
        replies = self.mcp("claude", [("execution_dispatch", {
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief),
            "base": self.head, "classification": "synthetic", "model": "default",
            "effort": "medium", "verify_argv": [VERIFY], "item_id": "restart",
            "stage": "implement", "owner_id": owned["owner_id"],
            "stage_revision": owned["revision"]})])
        result = self.tool_result(replies, 2)
        self.assertTrue(result["ok"], result)
        return result["job_id"]

    def test_a_job_interrupted_while_running_is_blocked_for_reconciliation(self):
        job_id = self.queued_job()
        directory = self.exec_root / job_id
        # Exactly the on-disk state a worker killed mid-send leaves: a claim
        # taken and the receipt marked running.
        (directory / "claim.lock").write_bytes(b"")
        receipt = json.loads((directory / "receipt.json").read_text())
        receipt.update(state="running", worker_id="killed-worker",
                       started_at=time.time())
        (directory / "receipt.json").write_text(json.dumps(receipt))

        # Restart: a fresh queue with recovery on, which is what the worker
        # binary constructs after it takes the global lock.
        recovered = ExecutionQueue(str(self.exec_root), None, recover_interrupted=True,
                                   model_reserved=reserve_nothing)
        status = recovered.status(job_id)
        self.assertEqual(status["state"], "blocked")
        final = recovered.result(job_id)
        self.assertEqual(final["error"], "interrupted_requires_reconciliation")

        # And it is not picked up again by a working worker.
        self.assertEqual(self.drain_execution(expected=1), [])

    def test_a_claim_without_a_running_receipt_is_also_uncertain(self):
        """The window between taking the claim and publishing running."""
        job_id = self.queued_job()
        (self.exec_root / job_id / "claim.lock").write_bytes(b"")
        recovered = ExecutionQueue(str(self.exec_root), None, recover_interrupted=True,
                                   model_reserved=reserve_nothing)
        self.assertEqual(recovered.status(job_id)["state"], "blocked")

    def test_a_queued_job_survives_a_restart_and_still_runs(self):
        """Recovery must not blanket-block work that was never started."""
        job_id = self.queued_job()
        ExecutionQueue(str(self.exec_root), None, recover_interrupted=True,
                                   model_reserved=reserve_nothing)
        self.assertEqual(
            json.loads((self.exec_root / job_id / "receipt.json").read_text())["state"],
            "queued")
        states = self.drain_execution()
        self.assertEqual([row["state"] for row in states], ["complete"], states)

    def test_the_routing_decision_survives_a_restart(self):
        """Receipts are files, so a new hook process reads the same decision."""
        self.install_gate()
        self.write_policy(classification="synthetic",
                          allowed_routes=["claude", "codex"])
        self.observe("codex")
        self.assertEqual(
            self.edit_attempt("claude")["hookSpecificOutput"]["permissionDecision"],
            "deny")
        first = gate.read_receipt(str(self.state), str(self.repo))
        # A completely separate process, as every tool call is.
        self.edit_attempt("claude")
        second = gate.read_receipt(str(self.state), str(self.repo))
        self.assertEqual(first["item_id"], second["item_id"])
        self.assertEqual(first["stage"], second["stage"])
        self.assertEqual(first["owner_route"], "codex")
        self.assertEqual(second["owner_route"], "codex")

    def test_a_failure_is_recorded_with_its_detail_not_just_a_class_name(self):
        """The spec's rule: a bare TaskError is not diagnostic evidence."""
        self.control = {"mode": "auth_failure"}
        self.write_control()
        job_id = self.queued_job()
        states = self.drain_execution()
        self.assertEqual([row["state"] for row in states], ["failed"], states)
        receipt = json.loads((self.exec_root / job_id / "receipt.json").read_text())
        harness = receipt["harness"]
        self.assertFalse(harness["harness_ok"])
        self.assertEqual(harness["harness_status"], "failed")
        self.assertEqual(harness["harness_verdict"], "read_failure")
        self.assertIn("error_detail", harness)
        self.assertTrue(harness["error_detail"])
        # It names the actual problem, not the exception class.
        self.assertIn("authenticated", harness["error_detail"].lower())

class LocalBackendFailureLoop(unittest.TestCase):
    """Offline queue, executor loop, and real child adapters."""

    def setUp(self):
        import copy
        from agent_bridge import drift
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config.json"
        self.config.write_text('{}', encoding="utf-8")
        self.baseline = {
            "version": 1, "at": 1.0, "config_path": str(self.config),
            "executables": {"claude": {}, "codex": {}},
            "ollama": {"path": "/synthetic/ollama", "client_version": "1",
                       "version": "1", "running": True,
                       "configured_digest": "old", "model_present": True},
            "gemma": {"delegate": {}, "validator": {}}, "paths": {},
            "hooks": {"claude": {}, "codex": {}}, "consumers": [],
            "codex_default_model": None,
        }
        self.current = copy.deepcopy(self.baseline)
        self.current["ollama"].update(running=False, version=None)
        drift._quick_cache.clear()
        self.addCleanup(drift._quick_cache.clear)

    def dependency(self):
        from agent_bridge import drift
        with mock.patch.object(drift, "inventory", return_value=self.current), \
             mock.patch.object(drift, "_read_baseline", return_value=self.baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None):
            report = drift.quick_check(str(self.config), home=str(self.root), force_refresh=True)
        return next(iter(report["local_blocking_changed"]), None)

    def run_loop(self, service):
        from agent_bridge.orchestration.server import Server
        server = Server.__new__(Server)
        server.service = service
        server._state_root = None
        server._dependency_check = self.dependency
        server.interval = 0.01
        server._stop = mock.Mock()
        server._stop.is_set.side_effect = [False, True]
        server._executor()

    def submit(self, service, classification="synthetic"):
        return service.queue.submit(task_type="summarize", input=f"Synthetic log text, {classification}.",
                                    params={}, priority="interactive", classification=classification,
                                    caller="codex", purpose="test")["job_id"]

    def assert_terminal(self, service, job_id, status):
        for view in (service.queue.status(job_id), service.queue.result(job_id)):
            self.assertEqual(view["status"], status, view)
            self.assertTrue(view.get("error"), view)
            self.assertNotIn("waiting_on_dependency:ollama", json.dumps(view))
        self.assertTrue(service.queue.result(job_id)["ready"])

    def test_private_worker_connection_refused_fails_visibly(self):
        import socket
        from agent_bridge.localq.service import Service
        # Bind without listening and retain the socket, so the port cannot be
        # reused by another process before the worker attempts its connection.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        try:
            sock.bind(("127.0.0.1", 0))
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                self.skipTest(f"loopback bind refused: {exc}")
            raise
        state = self.root / "worker-state"
        state.mkdir()
        (state / "endpoint.txt").write_text(f"http://127.0.0.1:{sock.getsockname()[1]}")
        worker = self.root / "local-worker"
        shutil.copy(FAKES / "fake_local_worker.py", worker)
        os.chmod(worker, 0o755)
        service = Service(str(self.root / "queue"), str(worker), str(state), sampler=PortableSampler())
        job_id = self.submit(service)
        self.assertEqual(service.queue.status(job_id)["status"], "queued")
        self.run_loop(service)
        self.assert_terminal(service, job_id, "failed")
        self.assertIn("private worker rejected request", service.queue.result(job_id)["error"])

    @unittest.skipUnless(os.name == "posix", "certified backend requires POSIX process groups")
    def test_certified_delegate_connection_refused_fails_visibly(self):
        import hashlib
        from types import SimpleNamespace
        from agent_bridge.localq.backend_select import build_backend_and_caps
        from agent_bridge.localq.service import Service
        delegate = self.root / "delegate.py"
        delegate.write_text('import sys\nprint("delegate: could not reach the configured Ollama endpoint", file=sys.stderr)\nsys.exit(1)\n')
        validator = self.root / "validator.py"
        shutil.copy(FAKES / "fake_receipt_validator.py", validator)
        receipts = self.root / "receipts"
        receipts.mkdir()
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        cfg = SimpleNamespace(local_backend="gemma_certified", gemma_delegate_executable=str(delegate),
                              gemma_python_executable=os.path.realpath(sys.executable),
                              gemma_receipt_root=str(receipts), gemma_receipt_validator_executable=str(validator),
                              gemma_delegate_sha256=digest(delegate), gemma_receipt_validator_sha256=digest(validator),
                              gemma_model_digest="ab" * 32)
        root = str(self.root / "queue")
        backend, caps, kinds = build_backend_and_caps(cfg, root)
        service = Service(root, "unused", "unused", sampler=PortableSampler(), backend=backend,
                          caps=caps, allowed_task_types=kinds, backend_id="gemma_certified")
        job_id = self.submit(service)
        self.run_loop(service)
        self.assert_terminal(service, job_id, "failed")
        self.assertIn("gemma_delegate_endpoint_unreachable", service.queue.result(job_id)["error"])

    def test_hung_child_reaches_execution_timeout(self):
        from agent_bridge.localq.service import Service
        from agent_bridge.localq.spool import QueueCaps, SubprocessBackend
        backend = SubprocessBackend([sys.executable, "-c", "import time; time.sleep(30)"])
        service = Service(str(self.root / "queue"), "unused", "unused", sampler=PortableSampler(),
                          backend=backend, caps=QueueCaps(timeout_seconds=0.2))
        job_id = self.submit(service)
        self.run_loop(service)
        self.assert_terminal(service, job_id, "unknown")
        self.assertEqual(service.queue.result(job_id)["error"], "execution_timeout")

    def gated_service(self, reason=None):
        from agent_bridge.localq.service import Service
        from agent_bridge.localq.spool import FakeBackend
        self.health = mock.Mock()
        self.health.check.return_value = reason
        self.sent = []

        def run(payload):
            self.sent.append(payload["input"])
            return {"draft": payload["input"]}
        return Service(str(self.root / "queue"), "unused", "unused", sampler=PortableSampler(),
                       backend=FakeBackend(run), backend_id="gemma_certified",
                       client_data_health_gate=self.health)

    def test_changed_model_holds_only_client_derived_work(self):
        self.current["ollama"]["configured_digest"] = "new"
        service = self.gated_service()
        client = self.submit(service, "client_derived")
        others = [self.submit(service, name) for name in ("synthetic", "public", "internal_nonclient")]
        for _ in range(5):
            self.run_loop(service)
        for job_id in others:
            self.assertEqual(service.queue.result(job_id)["status"], "complete")
        held = service.queue.status(client)
        self.assertEqual((held["status"], held["error"]), ("queued", "waiting_on_dependency:gemma_model"))
        self.assertFalse(any("client_derived" in text for text in self.sent))
        # A successful check records the new digest in the baseline. The
        # client-data check still runs before the job does.
        self.health.reset_mock()
        self.baseline["ollama"]["configured_digest"] = "new"
        self.run_loop(service)
        self.assertEqual(service.queue.result(client)["status"], "complete")
        self.health.check.assert_called_once()

    def test_passing_model_check_does_not_replace_the_client_data_check(self):
        self.current["ollama"]["configured_digest"] = "new"
        service = self.gated_service()
        client = self.submit(service, "client_derived")
        self.run_loop(service)
        self.health.check.return_value = "client_data_health_failed"
        self.baseline["ollama"]["configured_digest"] = "new"
        self.run_loop(service)
        result = service.queue.result(client)
        self.assertEqual((result["status"], result["error"]), ("failed", "client_data_health_failed"))
        self.assertEqual(self.sent, [])

    def test_client_job_submitted_after_the_check_is_not_claimed(self):
        service = self.gated_service()
        service.queue.hold_dependency("gemma_model")
        client = self.submit(service, "client_derived")
        self.assertIsNone(service.once("gemma_model")["last_result"])
        self.assertEqual(service.queue.status(client)["status"], "queued")
        self.assertEqual(self.sent, [])

    def test_a_mark_replaced_by_a_quality_check_does_not_release_the_job(self):
        self.current["ollama"]["configured_digest"] = "new"
        service = self.gated_service()
        client = self.submit(service, "client_derived")
        for disabled in ({"summarize"}, set(), set()):
            with mock.patch("agent_bridge.localq.quality.disabled_types", return_value=disabled):
                self.run_loop(service)
            self.assertEqual(service.queue.status(client)["status"], "queued")
        self.assertEqual(service.queue.status(client)["error"], "waiting_on_dependency:gemma_model")
        self.assertEqual(self.sent, [])

    def test_a_quality_stop_never_replaces_the_wait_for_a_model_check(self):
        self.current["ollama"]["configured_digest"] = "new"
        service = self.gated_service()
        client = self.submit(service, "client_derived")
        with mock.patch("agent_bridge.localq.quality.disabled_types", return_value={"summarize"}):
            self.run_loop(service)
        self.assertEqual(service.queue.status(client)["error"], "waiting_on_dependency:gemma_model")
        # The type is allowed again. A runner that checks nothing still cannot take the job.
        self.assertIsNone(service.once()["last_result"])
        self.assertEqual(service.queue.status(client)["error"], "waiting_on_dependency:gemma_model")
        # Once the model passes, a type that is still stopped holds the job in its own name.
        self.baseline["ollama"]["configured_digest"] = "new"
        with mock.patch("agent_bridge.localq.quality.disabled_types", return_value={"summarize"}):
            self.run_loop(service)
        self.assertEqual(service.queue.status(client)["error"], "quality_disabled:summarize")
        self.assertEqual(self.sent, [])
        self.run_loop(service)
        self.assertEqual(service.queue.result(client)["status"], "complete")

    def test_an_empty_hold_is_no_hold(self):
        service = self.gated_service()
        job_id = self.submit(service)
        self.assertIsNone(service.once("")["queue"]["dependency_hold"])
        self.assertEqual(service.queue.result(job_id)["status"], "complete")

    def test_the_heartbeat_names_the_hold_only_while_it_lasts(self):
        service = self.gated_service()
        hold = lambda: json.loads(Path(service.state_path).read_text())["queue"]["dependency_hold"]
        self.current["ollama"]["configured_digest"] = "new"
        self.run_loop(service)
        self.assertEqual(hold(), {"dependency": "gemma_model", "client_derived_only": True})
        self.current["gemma"]["delegate"] = {"path": "/synthetic/delegate.py", "pin_matches": False}
        self.run_loop(service)
        self.assertEqual(hold(), {"dependency": "gemma_delegate", "client_derived_only": False})
        self.current["gemma"]["delegate"] = {}
        self.current["ollama"]["configured_digest"] = "old"
        self.run_loop(service)
        self.assertIsNone(hold())

    def test_changed_delegate_still_holds_everything(self):
        self.current["ollama"]["configured_digest"] = "new"
        self.current["gemma"]["delegate"] = {"path": "/synthetic/delegate.py", "pin_matches": False}
        service = self.gated_service()
        jobs = [self.submit(service, name) for name in ("synthetic", "client_derived")]
        self.assertEqual(self.dependency(), "gemma_delegate")
        self.run_loop(service)
        for job_id in jobs:
            self.assertEqual(service.queue.status(job_id)["error"], "waiting_on_dependency:gemma_delegate")
        # When only the model is still changed, the other work is released.
        self.current["gemma"]["delegate"] = {}
        self.run_loop(service)
        self.assertEqual(service.queue.status(jobs[0])["status"], "complete")
        self.assertEqual(service.queue.status(jobs[1])["error"], "waiting_on_dependency:gemma_model")

    def test_each_model_change_is_logged_once(self):
        from agent_bridge import drift
        audit = Path(drift.paths(str(self.root))["audit"])
        for digest in ("new", "new", "newer"):
            self.current["ollama"]["configured_digest"] = digest
            self.assertEqual(self.dependency(), "gemma_model")
        rows = [json.loads(line) for line in audit.read_text().splitlines()]
        self.assertEqual([(row["action"], row["previous"]["configured_digest"], row["model"]["configured_digest"])
                          for row in rows],
                         [("local_model_changed", "old", "new"), ("local_model_changed", "old", "newer")])
        # Ollama stopping and starting again is the same change.
        for present in ("unknown", True):
            self.current["ollama"]["model_present"] = present
            self.dependency()
        self.assertEqual(len(audit.read_text().splitlines()), 2)
        self.current["ollama"]["model_present"] = False
        self.dependency()
        self.assertEqual(len(audit.read_text().splitlines()), 3)

    def test_a_logging_failure_never_affects_work(self):
        from agent_bridge import drift
        audit = Path(drift.paths(str(self.root))["audit"])
        audit.parent.mkdir(parents=True, exist_ok=True)
        self.current["ollama"]["configured_digest"] = "new"
        for text in (b"\xff\xfe broken\n", b"[" * 200000 + b"\n"):
            audit.write_bytes(text)
            self.assertEqual(self.dependency(), "gemma_model")
            self.assertIn(b"local_model_changed", audit.read_bytes())
        for error in (OSError, TypeError, RecursionError):
            with mock.patch.object(drift, "_audit", side_effect=error):
                self.current["ollama"]["configured_digest"] = error.__name__
                self.assertEqual(self.dependency(), "gemma_model")


if __name__ == "__main__":
    unittest.main()
