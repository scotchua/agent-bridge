"""Nightly close publisher and its canonical gate admission.

Synthetic, temporary fixtures only, shaped like the real close: absolute refs
with metadata, extra fields everywhere, string dates, numeric clocks, a
reservation keyed by shift id, the entire shift on activation/reservation,
proof.shift as a string, an integer restoration count with the list in the
proof, the final frozen tail as the cleanup with one dispatched batch ref.
No real task data, no system grant store, no git, no model calls.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import shlex
import sqlite3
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
from agent_bridge.orchestration import close_publish as cp, gate  # noqa: E402
from agent_bridge.orchestration import release_install as ri  # noqa: E402

PYTHON = os.path.realpath(sys.executable)
PUBLISHER = os.path.realpath(cp.__file__)
TASK = cp.TASK
STAGE = "nightly-close"
OWNER = "codex-session"
D1 = "2026-12-01"
D2 = "2026-12-04"           # Dec 2 and Dec 3 had no runs: no shifts, no events
SID = "nightly-" + D1
PAUSE, RESUME = cp.PAUSE_KIND, cp.RESUME_KIND
# The isolated CLI with a synthetic grant; the override exists only in the test child.
FIXTURE = ("import runpy, sys\n"
           "m = runpy.run_path(sys.argv.pop(1))\n"
           "m['main'].__globals__['_verify_grant'] = lambda *args: None\n"
           "raise SystemExit(m['main']())\n")
ALLOWED = {cp.ASSIGNMENT, cp.NEXT_FIELD, cp.BACKUP_FIELD, cp.REPORT_FIELD, cp.FORECAST_FIELD}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compact(date: str) -> str:
    return date.replace("-", "")


def copy(value):
    return json.loads(json.dumps(value))


def canonical_line(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


@unittest.skipUnless(os.name == "posix", "the close publisher is POSIX-only")
class CloseCase(unittest.TestCase):
    def setUp(self):
        lookup = mock.patch.object(gate, "_process_parent", side_effect=OSError("test"))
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
        self.task = self.tasks / TASK
        self.base = str(self.task)
        (self.task / "nightly/state").mkdir(parents=True)
        for lock in ri.LOCKS:
            (self.task / lock).write_bytes(b"")
        now = time.time()
        router = StageRouter(str(self.db))
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=now, fresh_until=now + 3600, available=True,
            source="test-operator"), trusted=True)
        router.register(TASK, STAGE, allowed_routes=["codex"])
        router.assign(TASK, STAGE, owner_id=OWNER, lease_seconds=600, expected_revision=0)
        native = sqlite3.connect(self.task / cp.NATIVE_STATE)
        native.executescript("CREATE TABLE shifts (id TEXT PRIMARY KEY, data TEXT);"
                             "CREATE TABLE events (seq INTEGER PRIMARY KEY, shift TEXT, "
                             "key TEXT, kind TEXT, data TEXT);")
        native.commit()
        native.close()
        # Frozen earlier history, deliberately untidy: an open key and an unresolved
        # pause on an older shift. Only the target shift's events may be processed.
        old = {"id": "nightly-2026-11-30", "date": "2026-11-30", "zone": "America/Los_Angeles"}
        self.native([("nightly-2026-11-30", old)],
                    [("nightly-2026-11-30", "k-old", "started", {}),
                     ("nightly-2026-11-30", "backup", PAUSE,
                      {"path": self.base + "/nightly/backup/gone.json", "sha256": "0" * 64})])
        self.grant = mock.patch.object(cp, "_verify_grant", return_value=None)
        self.grant.start()
        self.addCleanup(self.grant.stop)
        self.lease = now + 600
        self.write_record(self.initial_record(D1))
        self.refs = self.night(D1)

    # ------------------------------------------------------------ fixture

    def abs(self, rel: str) -> str:
        return self.base + "/" + rel

    def put(self, rel: str, value, **meta) -> dict:
        data = value if isinstance(value, bytes) else (json.dumps(value, indent=2) + "\n").encode()
        target = self.task / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"path": self.abs(rel), "sha256": sha(data), **meta}

    def native(self, shifts, events):
        db = sqlite3.connect(self.task / cp.NATIVE_STATE)
        db.executemany("INSERT INTO shifts (id, data) VALUES (?, ?)",
                       [(sid, json.dumps(data)) for sid, data in shifts])
        db.executemany("INSERT INTO events (shift, key, kind, data) VALUES (?, ?, ?, ?)",
                       [(sid, key, kind, json.dumps(data)) for sid, key, kind, data in events])
        db.commit()
        db.close()

    def assignment(self, date: str) -> dict:
        plan = self.put(f"nightly/plans/plan-{compact(date)}.json",
                        {"date": date, "steps": ["prepare", "run", "close"]}, kind="plan")
        return {"status": "SCHEDULED_AWAITING_NATIVE_ADMISSION", "unstarted": True,
                "approved_command_status": "STAGED_FOR_CURRENT_WINDOW",
                "local_launch_date": date, "current_plan": plan,
                "snapshot": {"path": self.abs("nightly/state/snapshot.json"), "sha256": "5" * 64},
                "model": "gemma-3-27b-it", "transport": "local-mlx",
                "model_digest": "sha256:" + "a" * 64, "profile_sha256": "b" * 64,
                "zone": "America/Los_Angeles",
                "launch_command": "/usr/bin/env -i LANG=en_US.UTF-8 /opt/py -I launch.py",
                "window": {"opens": "22:00", "closes": "06:00"}}

    def initial_record(self, date: str) -> dict:
        mondd = cp.names(date)["mondd"]
        prior = self.put(f"nightly/coordination/{mondd}-preparation/pacific-coordinator.json",
                         {"coordinator": "pacific"}, staged_at=date + "T09:00:00-08:00")
        old = self.base + "/nightly/backup/"
        return {"title": "gemma packet product baseline",
                "workload": {"revision": 7, "claim": {
                    "owner": OWNER, "stage": STAGE, "lease_expires_at": self.lease,
                    "claimed_at": self.lease - 600}},
                cp.ASSIGNMENT: self.assignment(date),
                cp.NEXT_FIELD: prior,
                cp.BACKUP_FIELD: {
                    "status": "RESUMED", "all_owned_pause_intents_resolved": True,
                    "outstanding_owned_pause": False,
                    "actual_resume": {"path": old + "resume-20261130.json", "sha256": "1" * 64},
                    "last_owned_intent": {"path": old + "intent-20261130.json", "sha256": "2" * 64},
                    "night_final_proof": {"path": self.abs("nightly/proofs/final-20261130.json"),
                                          "sha256": "3" * 64},
                    "cleanup": {"path": self.abs("nightly/cleanup/tail-20261130.json"),
                                "sha256": "4" * 64},
                    "operator_note": "keep"},
                cp.REPORT_FIELD: {"path": self.abs("nightly/reports/report-20261130.json"),
                                  "sha256": "6" * 64},
                cp.FORECAST_FIELD: {"path": self.abs("nightly/forecast/forecast-20261130.json"),
                                    "sha256": "7" * 64},
                "current_production_forecast_baseline": {
                    "path": self.abs("nightly/forecast/baseline.json"), "sha256": "8" * 64},
                "current_nov30_runtime_outcome": {
                    "path": self.abs("nightly/nov30-overnight-outcome-20261130.json"),
                    "sha256": "9" * 64},
                "unrelated": {"nested": [1, 2.5, "x"], "flag": None}}

    def night(self, date: str, tweak: dict | None = None, count: int = 3) -> dict:
        """One complete verified close for ``date``; ``tweak`` edits objects first."""
        tweak = tweak or {}

        def t(name, value):
            if name in tweak:
                tweak[name](value)
            return value

        c = compact(date)
        sid = "nightly-" + date
        a = self.record()[cp.ASSIGNMENT]
        wall = datetime.datetime.fromisoformat(date + "T22:00:00-08:00").timestamp()
        shift = t("shift", {
            "id": sid, "date": date, "zone": a["zone"], "snapshot": a["snapshot"],
            "model_binding": {"model": a["model"], "model_digest": a["model_digest"],
                              "profile_sha256": a["profile_sha256"],
                              "transport": a["transport"], "quantization": "q4"},
            "deadlines": {"handoff": wall + 27000.0, "hard_stop": wall + 28800.0},
            "wall_start": wall, "tick_start": 100, "allocated_seconds": 28800,
            "wall_end": wall + 28800.0, "tick_end": 28900})
        stored = t("stored", copy(shift))
        res = self.put(f"nightly/reservations/reservation-{c}.json", t("reservation", {
            "id": sid, "original_shift": copy(shift), "holder": "nightly-runner",
            "reserved_wall": wall - 60.0}))
        act = self.put(f"nightly/handoff/activation-{c}.json", t("activation", {
            "shift": copy(shift), "reservation": res, "plan": a["current_plan"],
            "activated_wall": wall + 1.0}))
        req = self.put(f"nightly/handoff/request-{c}.json", t("request", {
            "shift": sid, "reservation_sha256": res["sha256"],
            "plan_sha256": a["current_plan"]["sha256"],
            "operation": "handoff_at_clean_boundary", "requested_wall": wall + 27000.0}))
        ack = self.put(f"nightly/handoff/ack-{c}-final.json", t("ack", {
            "activation": act, "request": req, "status": "clean_exit_requested",
            "acked_wall": wall + 27001.5}))
        events = [(sid, "k1", "started", {"attempt": 1}), (sid, "k1", "completed", {"exit": 0}),
                  (sid, "k2", "started", {}), (sid, "k2", "uncertain", {}),
                  (sid, "k3", "not_dispatched", {}), (sid, "k1", "heartbeat", {})]
        restorations = []
        for i in range(count):
            intent = self.put(f"nightly/backup/intents/intent-{c}-{i:02d}.json",
                              {"intent": "pause-testing-backup", "n": i, "night": date})
            pause = self.put(f"nightly/backup/pauses/pause-{c}-{i:02d}.json",
                             {"intent": intent, "wall": wall + 10.0 * i})
            body = {"intents": [intent], "verified_resumed": True, "worker_observed": True,
                    "exit": 0, "worker": {"pid": 4000 + i}, "observed_wall": wall + 10.0 * i + 5}
            resume = self.put(f"nightly/backup/resumes/resume-{c}-{i:02d}.json",
                              t("resume", body) if i == 0 else body)
            restorations.append({"intent": intent, "resume": resume, "n": i})
            events += [(sid, f"backup-{i}", PAUSE, pause), (sid, f"backup-{i}", RESUME, resume)]
        last = {"intent": restorations[-1]["intent"], "resume": restorations[-1]["resume"]}
        batch = {**self.put(f"nightly/batches/batch-{c}-final.json",
                            {"keys": [f"k-{c}-1", f"k-{c}-2"], "dispositions": ["done", "frozen"]}),
                 "dispatch": True, "batch_id": f"final-{c}"}
        tail = self.put(f"nightly/cleanup/final-frozen-tail-{c}.json", t("cleanup", {
            "shift": sid, "reservation": res, "batch": batch, "stop_present": False,
            "backup_resume": last["resume"], "cleaned_wall": wall + 28900.0}))
        (self.task / cp.QUEUE).write_bytes(t("queue", canonical_line(batch)))
        report = self.put(f"nightly/reports/nightly-report-{c}.json", {"night": date}, date=date)
        forecast = self.put(f"nightly/forecast/production-forecast-{c}.json", {"night": date},
                            date=date)
        accounting = self.put(f"nightly/accounting/staged-and-frozen-{c}.json", {"keys": 2})
        observation = {"idle": {"api_models": [], "no_runners": True, "no_connections": True,
                                "runner_count": 0},
                       "inkling_file_holder_absence": {"model": True, "server": True,
                                                       "checked": ["model", "server"]}}
        proof = self.put(f"nightly/proofs/night-final-{c}.json", t("proof", {
            "shift": sid, "original_shift": copy(shift), "reservation": res,
            "checked_wall": wall + 28861.5, "remaining_open_attempts": 0, "stop_files": [],
            "shared_lease_idle": True, "observations": [copy(observation), copy(observation)],
            "activation": act, "handoff_ack": ack, "restorations": restorations,
            "prover": "native"}))
        names = cp.names(date)
        outcome = self.put(names["outcome"], t("outcome", {
            "status": "CLOSED_AT_ORIGINAL_DEADLINE", "date": date, "shift": shift,
            "report": report, "forecast": forecast, "accounting": accounting,
            "reservation": res, "global_proof": proof, "final_frozen_tail": tail,
            "last_restore": last, "backup_restorations": count, "summary": "closed"}))
        nxt = self.put(names["next"], t("next", {
            "closed_outcome": outcome, "closed_shift": sid,
            "all_staged_and_frozen_keys_and_dispositions": accounting,
            "final_frozen_tail": tail, "next_window": "following night"}))
        self.native([(sid, stored)], t("events", events))
        return {"outcome": outcome, "next": nxt, "report": report, "forecast": forecast,
                "proof": proof, "tail": tail, "batch": batch, "last": last, "res": res,
                "restorations": restorations, "shift": shift}

    def write_record(self, record: dict) -> None:
        (self.task / "task.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    def record(self) -> dict:
        return json.loads((self.task / "task.json").read_bytes())

    def run_cp(self, subcommand="publish", **change):
        values = dict(tasks_root=str(self.tasks), capacity_db=str(self.db), task=TASK,
                      revision=7, date=D1)
        values.update(change)
        return cp.run(subcommand, **values)

    def tree(self) -> dict:
        return {str(p): p.read_bytes() for p in sorted(self.task.rglob("*"))
                if p.is_file() and not p.is_symlink() and p.name != "task.json"}

    def assertRefused(self, code: str, **change):
        before = (self.task / "task.json").read_bytes()
        for subcommand in ("inspect", "publish"):          # identical derivation
            with self.assertRaises(ri.InstallError) as caught:
                self.run_cp(subcommand, **change)
            self.assertEqual(caught.exception.code, code, caught.exception.detail)
        self.assertEqual((self.task / "task.json").read_bytes(), before)

    def words(self, **change) -> list:
        values = dict(python=PYTHON, publisher=PUBLISHER, subcommand="publish",
                      tasks_root=str(self.tasks), capacity_db=str(self.db), task=TASK,
                      revision=7, date=D1)
        values.update(change)
        return cp.command_words(**values)

    def judge(self, command: str, client: str = "codex"):
        with mock.patch.object(gate.literal_records, "_interpreter_path_is_clean",
                               lambda path: path == PYTHON):
            return gate.judge(client, "Bash", {"command": command}, str(self.home),
                              state_root=str(self.state), capacity_db=str(self.db),
                              protected=gate.protected_paths(str(self.state), None,
                                                             str(self.home), str(self.db)))


class PublishTests(CloseCase):
    def test_full_accepted_transition_then_idempotent_replay(self):
        before = self.record()
        before_tree = self.tree()
        inspected = self.run_cp("inspect")
        self.assertEqual((inspected["status"], inspected["written"]), ("ready", 0))
        self.assertEqual(self.record(), before)                   # inspect writes nothing
        published = self.run_cp()
        self.assertEqual((published["status"], published["written"]), ("published", 1))
        self.assertEqual(published["backup_restorations"], 3)
        after = self.record()
        a = after[cp.ASSIGNMENT]
        self.assertEqual((a["status"], a["unstarted"], a["approved_command_status"]),
                         ("CLOSED_AT_ORIGINAL_DEADLINE", False, "CONSUMED"))
        for key in ("launch_command", "window", "current_plan", "local_launch_date", "snapshot"):
            self.assertEqual(a[key], before[cp.ASSIGNMENT][key])
        outcome = self.task / cp.names(D1)["outcome"]
        nxt = self.task / cp.names(D1)["next"]
        self.assertEqual(after["current_dec01_runtime_outcome"],
                         {"path": str(outcome), "sha256": sha(outcome.read_bytes())})
        self.assertEqual(after[cp.NEXT_FIELD], {"path": str(nxt), "sha256": sha(nxt.read_bytes())})
        self.assertTrue(os.path.isabs(after[cp.NEXT_FIELD]["path"]))
        self.assertEqual(after[cp.REPORT_FIELD], self.refs["report"])      # metadata kept
        self.assertEqual(after[cp.FORECAST_FIELD], self.refs["forecast"])
        backup = after[cp.BACKUP_FIELD]
        self.assertEqual(backup["operator_note"], "keep")
        self.assertEqual((backup["status"], backup["all_owned_pause_intents_resolved"],
                          backup["outstanding_owned_pause"]), ("RESUMED", True, False))
        self.assertEqual(backup["actual_resume"], self.refs["last"]["resume"])
        self.assertEqual(backup["last_owned_intent"], self.refs["last"]["intent"])
        self.assertEqual(backup["night_final_proof"], self.refs["proof"])
        self.assertEqual(backup["cleanup"], self.refs["tail"])           # final frozen tail
        changed = {k for k in set(after) | set(before) if after.get(k) != before.get(k)}
        self.assertEqual(changed, ALLOWED | {"current_dec01_runtime_outcome"})
        for key in ("workload", "title", "unrelated", "current_production_forecast_baseline",
                    "current_nov30_runtime_outcome"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(self.tree(), before_tree)                # queue, state, evidence
        self.assertFalse([p for p in self.task.rglob("*") if p.name.endswith(cp.TEMP_SUFFIX)])
        written = (self.task / "task.json").read_bytes()
        again = self.run_cp()
        self.assertEqual((again["status"], again["written"]), ("already_published", 0))
        self.assertEqual((self.task / "task.json").read_bytes(), written)

    def test_ordinary_repetition_on_a_later_date_after_quiet_days(self):
        self.run_cp()
        first = self.record()
        staged = dict(first)
        staged[cp.ASSIGNMENT] = self.assignment(D2)              # routine staging, separate
        self.write_record(staged)
        refs = self.night(D2)
        self.assertEqual(self.run_cp(date=D2)["status"], "published")
        after = self.record()
        self.assertEqual(after["current_dec01_runtime_outcome"],
                         first["current_dec01_runtime_outcome"])  # frozen history
        self.assertEqual(after["current_dec04_runtime_outcome"]["path"],
                         self.abs("nightly/dec04-overnight-outcome-20261204.json"))
        self.assertEqual(after[cp.NEXT_FIELD]["path"], self.abs(
            "nightly/coordination/dec04-preparation/next-preparation-after-close.json"))
        self.assertEqual(after[cp.BACKUP_FIELD]["actual_resume"], refs["last"]["resume"])
        self.assertEqual(after[cp.FORECAST_FIELD], refs["forecast"])
        self.assertRefused("assignment_mismatch")                # D1 no longer current

    def test_names_follow_the_date_never_a_fixed_month(self):
        n = cp.names("2027-01-03")
        self.assertEqual(n["field"], "current_jan03_runtime_outcome")
        self.assertEqual(n["outcome"], "nightly/jan03-overnight-outcome-20270103.json")
        self.assertEqual(n["next"], "nightly/coordination/jan03-preparation/"
                                    "next-preparation-after-close.json")
        for bad in ("2026-13-01", "2026-1-01", "20261201", 20261201):
            with self.assertRaises(ri.InstallError):
                cp.names(bad)

    def test_newer_dated_report_and_forecast_are_not_rewound(self):
        record = self.record()
        newer = {"path": self.abs("nightly/forecast/forecast-20261210.json"), "sha256": "9" * 64}
        report = {"path": self.abs("nightly/reports/r.json"), "sha256": "8" * 64,
                  "date": "2026-12-10"}
        record[cp.FORECAST_FIELD], record[cp.REPORT_FIELD] = newer, report
        self.write_record(record)
        self.run_cp()
        self.assertEqual(self.record()[cp.FORECAST_FIELD], newer)
        self.assertEqual(self.record()[cp.REPORT_FIELD], report)

    def test_outstanding_obligation_resolved_by_this_night(self):
        record = self.record()
        record[cp.BACKUP_FIELD].update(status="PAUSED", outstanding_owned_pause=True,
                                       last_owned_intent=self.refs["restorations"][1]["intent"])
        self.write_record(record)
        self.assertEqual(self.run_cp()["status"], "published")
        self.assertFalse(self.record()[cp.BACKUP_FIELD]["outstanding_owned_pause"])

    def test_exact_command_through_real_gate_then_isolated_launch(self):
        command = shlex.join(self.words())
        decision = self.judge(command)
        self.assertEqual((decision.permission, decision.code), ("allow", "close_publish"))
        done = subprocess.run([PYTHON, "-I", "-S", "-B", "-c", FIXTURE, PUBLISHER,
                               *shlex.split(command)[8:]], env={"LANG": "en_US.UTF-8"},
                              capture_output=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], "published")
        self.assertEqual(self.record()[cp.ASSIGNMENT]["status"], "CLOSED_AT_ORIGINAL_DEADLINE")
        again = subprocess.run([PYTHON, "-I", "-S", "-B", "-c", FIXTURE, PUBLISHER,
                                *shlex.split(command)[8:]], env={"LANG": "en_US.UTF-8"},
                               capture_output=True, timeout=60, check=False)
        self.assertEqual(json.loads(again.stdout)["status"], "already_published")
        loose = subprocess.run([PYTHON, "-c", FIXTURE, PUBLISHER, *shlex.split(command)[8:]],
                               env={"LANG": "en_US.UTF-8"}, capture_output=True, timeout=60,
                               check=False)
        self.assertEqual(loose.returncode, 2)
        self.assertEqual(json.loads(loose.stdout)["code"], "interpreter_not_isolated")


class RefusalTests(CloseCase):
    def test_absent_authorization(self):
        self.grant.stop()
        self.addCleanup(self.grant.start)
        before = (self.task / "task.json").read_bytes()
        with self.assertRaises(ri.InstallError) as caught:
            self.run_cp()
        self.assertIn(caught.exception.code, {"operator_approval_unavailable",
                                              "operator_approval_untrusted"})
        self.assertEqual((self.task / "task.json").read_bytes(), before)

    def test_grant_is_its_own_scoped_record(self):
        name, evidence = cp.grant_evidence(str(self.tasks))
        value = json.loads(evidence)
        self.assertEqual((value["task"], value["tasks_root"], value["publisher_version"]),
                         (TASK, str(self.tasks), cp.VERSION))
        self.assertEqual(value["publisher_sha256"], sha(Path(PUBLISHER).read_bytes()))
        self.assertEqual(value["release_install_sha256"], sha(Path(ri.__file__).read_bytes()))
        self.assertNotEqual(cp.GRANT_ROOT, ri.AUTHORIZATION_ROOT)  # never a model-install approval
        if os.geteuid() != 0:
            with self.assertRaises(ri.InstallError) as caught:
                cp.grant(str(self.tasks))
            self.assertEqual(caught.exception.code, "operator_privilege_required")

    def test_other_task_wrong_revision_and_different_owner(self):
        self.assertRefused("task_not_authorized", task="other-task")
        self.assertRefused("revision_mismatch", revision=8)
        record = self.record()
        record["workload"]["claim"]["owner"] = "claude-session"
        self.write_record(record)
        self.assertRefused("ledger_not_owned")

    def test_stale_hash_file_link_and_folder_link(self):
        report = self.task / "nightly/reports/nightly-report-20261201.json"
        original = report.read_bytes()
        report.write_bytes(original + b" ")
        self.assertRefused("evidence_hash_mismatch")
        report.unlink()
        elsewhere = self.home / "report.json"
        elsewhere.write_bytes(original)
        report.symlink_to(elsewhere)
        self.assertRefused("link_refused")
        report.unlink()
        folder = self.task / "nightly/reports"
        folder.rename(self.home / "reports")
        folder.symlink_to(self.home / "reports")
        self.assertRefused("link_refused")

    def test_stop_file(self):
        (self.task / "nightly/SAFETY_STOP.json").write_bytes(b"{}\n")
        self.assertRefused("stop_present")
        (self.task / "nightly/SAFETY_STOP.json").unlink()
        (self.task / "nightly/STOP").write_bytes(b"")
        self.assertRefused("stop_present")

    def test_queue_and_batch_file(self):
        queue = self.task / cp.QUEUE
        good = queue.read_bytes()
        queue.write_bytes(good + good)
        self.assertRefused("cleanup_queue_mismatch")
        queue.write_bytes(good)
        batch = self.task / "nightly/batches/batch-20261201-final.json"
        batch.write_bytes(batch.read_bytes() + b"\n")
        self.assertRefused("evidence_hash_mismatch")

    def test_newer_shift_refuses(self):
        self.native([("nightly-2026-12-02", {"id": "nightly-2026-12-02", "date": "2026-12-02"})],
                    [])
        self.assertRefused("shift_not_latest")

    def test_existing_outstanding_obligation_is_never_cleared(self):
        record = self.record()
        record[cp.BACKUP_FIELD].update(status="PAUSED", outstanding_owned_pause=True)
        self.write_record(record)
        self.assertRefused("backup_outstanding")

    def test_blank_pointers_and_previous_evidence(self):
        record = self.record()
        record["current_dec01_runtime_outcome"] = self.refs["proof"]
        self.write_record(record)
        self.assertRefused("previous_evidence_present")
        record.pop("current_dec01_runtime_outcome")
        record[cp.NEXT_FIELD] = {}
        self.write_record(record)
        self.assertRefused("next_assignment_blank")

    def test_different_closed_evidence_after_publication(self):
        self.run_cp()
        nxt = self.task / cp.names(D1)["next"]
        value = json.loads(nxt.read_bytes())
        value["revised"] = True
        nxt.write_text(json.dumps(value), encoding="utf-8")
        self.assertRefused("closed_evidence_differs")

    def test_stale_record_between_passes(self):
        real = cp.derive
        calls = []

        def derive(*args):
            calls.append(1)
            if len(calls) == 2:                       # a writer slipped in after pass one
                path = self.task / "task.json"
                path.write_bytes(path.read_bytes() + b"\n")
            return real(*args)

        with mock.patch.object(cp, "derive", derive):
            with self.assertRaises(ri.InstallError) as caught:
                self.run_cp()
        self.assertEqual(caught.exception.code, "stale_state")
        self.assertEqual(self.record()[cp.ASSIGNMENT]["status"],
                         "SCHEDULED_AWAITING_NATIVE_ADMISSION")


class EvidenceTests(CloseCase):
    """Each case writes a fresh night whose evidence differs in exactly one way."""

    def setUp(self):
        super().setUp()
        db = sqlite3.connect(self.task / cp.NATIVE_STATE)
        db.execute("DELETE FROM events WHERE shift = ?", (SID,))
        db.execute("DELETE FROM shifts WHERE id = ?", (SID,))
        db.commit()
        db.close()

    def refused(self, code: str, tweak: dict):
        self.night(D1, tweak)
        self.assertRefused(code)

    def test_actual_count_of_thirty_seven_restorations(self):
        self.night(D1, count=37)
        result = self.run_cp()
        self.assertEqual((result["status"], result["backup_restorations"]), ("published", 37))

    def test_named_observations_shape_is_accepted(self):
        def named(v):
            v["observations"] = {"before_cleanup": v["observations"][0],
                                 "after_cleanup": v["observations"][1]}
        self.night(D1, {"proof": named})
        self.assertEqual(self.run_cp()["status"], "published")

    # restorations and journal
    def test_bad_restoration_exit(self):
        self.refused("restoration_invalid", {"resume": lambda v: v.update(exit=1)})

    def test_unobserved_worker(self):
        self.refused("restoration_invalid", {"resume": lambda v: v.update(worker_observed=False)})

    def test_count_must_match(self):
        self.refused("restoration_invalid", {"outcome": lambda v: v.update(backup_restorations=4)})

    def test_count_must_be_an_integer(self):
        self.refused("outcome_mismatch", {"outcome": lambda v: v.update(
            backup_restorations=[v["last_restore"]])})

    def test_unproven_pause_is_outstanding(self):
        intent = self.put("nightly/backup/intents/intent-extra.json", {"intent": "second"})
        pause = self.put("nightly/backup/pauses/pause-extra.json", {"intent": intent})
        self.refused("backup_outstanding", {"events": lambda v: v.append(
            (SID, "backup-x", PAUSE, pause))})

    def test_pause_again_after_resume_is_outstanding(self):
        self.refused("backup_outstanding", {"events": lambda v: v.append(
            next(e for e in v if e[2] == PAUSE))})

    def test_resume_absent_from_journal(self):
        self.refused("restoration_invalid", {"events": lambda v: v.pop()})

    def test_duplicate_journal_resume(self):
        self.refused("restoration_invalid", {"events": lambda v: v.append(v[-1])})

    def test_journal_resume_is_never_resolved_by_hash_alone(self):
        def swap(events):
            ref = events[-1][3]
            twin = self.put("nightly/backup/resumes/twin.json",
                            Path(ref["path"]).read_bytes())
            events[-1] = (SID, events[-1][1], RESUME, twin)
        self.refused("restoration_invalid", {"events": swap})

    def test_last_restore_must_be_the_final_resume(self):
        self.refused("restoration_invalid", {"outcome": lambda v: v.update(
            last_restore=self._first)})

    # request status and native shift
    def test_open_started_key(self):
        self.refused("open_attempt", {"events": lambda v: v.append((SID, "k-open", "started", {}))})

    def test_unrelated_kinds_never_mask_an_open_request(self):
        self.refused("open_attempt", {"events": lambda v: v.extend([
            (SID, "k-mask", "started", {}), (SID, "k-mask", "heartbeat", {}),
            (SID, "k-mask", "note", {})])})

    def test_stored_shift_must_equal_outcome_shift(self):
        self.refused("shift_mismatch", {"stored": lambda v: v["deadlines"].update(
            hard_stop=v["deadlines"]["hard_stop"] + 60)})

    def test_integer_report_cutoff_matches_native_float_cutoff(self):
        def native_float_cutoff(shift):
            self.assertIsInstance(shift["wall_end"], float)

        def integer_cutoff(outcome):
            shift = outcome["shift"]
            outcome["shift"] = dict(shift, wall_end=int(shift["wall_end"]))

        self.night(D1, {"stored": native_float_cutoff, "outcome": integer_cutoff})
        self.assertEqual(self.run_cp()["status"], "published")

    def test_report_cutoff_must_match_native_to_the_second(self):
        def earlier_cutoff(outcome):
            shift = outcome["shift"]
            outcome["shift"] = dict(shift, wall_end=int(shift["wall_end"]) - 1)

        self.refused("shift_mismatch", {"outcome": earlier_cutoff})

    def test_string_native_cutoff_is_rejected(self):
        self.refused("shift_mismatch", {"stored": lambda v: v.update(
            wall_end=str(v["wall_end"]))})

    def test_other_shift_numbers_keep_canonical_type_matching(self):
        self.refused("shift_mismatch", {"stored": lambda v: v.update(
            wall_start=int(v["wall_start"]))})

    def test_model_binding_must_match_assignment(self):
        self.refused("outcome_mismatch", {"shift": lambda v: v["model_binding"].update(
            model_digest="sha256:" + "c" * 64)})

    def test_unsupported_outcome_status(self):
        self.refused("outcome_mismatch", {"outcome": lambda v: v.update(status="OPEN")})

    # reservation, activation, handoff
    def test_reservation_id_and_original_shift(self):
        self.refused("reservation_mismatch", {"reservation": lambda v: v.update(id="other")})

    def test_reservation_original_shift_is_the_entire_shift(self):
        self.refused("reservation_mismatch",
                     {"reservation": lambda v: v.update(original_shift=SID)})

    def test_activation_shift_is_the_entire_shift(self):
        self.refused("activation_mismatch", {"activation": lambda v: v.update(shift=SID)})

    def test_ack_status_is_clean_exit_requested(self):
        self.refused("handoff_mismatch", {"ack": lambda v: v.update(status="ACKNOWLEDGED")})

    def test_handoff_request_operation_and_plan(self):
        self.refused("handoff_mismatch", {"request": lambda v: v.update(operation="abort")})

    def test_handoff_request_plan_hash(self):
        self.refused("handoff_mismatch", {"request": lambda v: v.update(plan_sha256="f" * 64)})

    # proof
    def test_proof_shift_is_the_id_string(self):
        self.refused("proof_invalid", {"proof": lambda v: v.update(shift=v["original_shift"])})

    def test_checked_wall_must_follow_wall_end(self):
        self.refused("proof_invalid", {"proof": lambda v: v.update(
            checked_wall=v["original_shift"]["wall_end"])})

    def test_proof_stop_files(self):
        self.refused("proof_invalid", {"proof": lambda v: v.update(stop_files=["STOP"])})

    def test_proof_reservation_must_equal_outcome_reservation(self):
        other = self.put("nightly/reservations/other.json", {"id": SID})
        self.refused("proof_invalid", {"proof": lambda v: v.update(reservation=other)})

    def test_idle_api_models_must_be_empty(self):
        self.refused("proof_invalid", {"proof": lambda v: v["observations"][1]["idle"].update(
            api_models=["gemma"])})

    def test_holder_absence_server(self):
        self.refused("proof_invalid", {"proof": lambda v: v["observations"][0][
            "inkling_file_holder_absence"].update(server=False)})

    def test_observations_required(self):
        self.refused("proof_invalid", {"proof": lambda v: v.pop("observations")})

    # cleanup = final frozen tail
    def test_cleanup_stop_present(self):
        self.refused("cleanup_mismatch", {"cleanup": lambda v: v.update(stop_present=True)})

    def test_cleanup_batch_must_be_dispatched_single_ref(self):
        self.refused("cleanup_mismatch", {"cleanup": lambda v: v["batch"].update(dispatch=False)})

    def test_cleanup_batch_list_shape_refuses(self):
        self.refused("cleanup_mismatch", {"cleanup": lambda v: v.update(batch=[v["batch"]])})

    def test_next_instruction_must_close_this_outcome(self):
        self.refused("next_instruction_mismatch",
                     {"next": lambda v: v.update(closed_shift="nightly-2026-11-30")})

    def test_next_instruction_tail(self):
        self.refused("next_instruction_mismatch",
                     {"next": lambda v: v.update(final_frozen_tail=v["closed_outcome"])})

    # ref confinement
    def test_refs_outside_the_task_nightly_folder(self):
        foreign = os.path.join(str(self.tasks), "other-task", "nightly", "r.json")
        cases = {"ref_outside_task": [foreign, self.base + "/nightly/../task.json",
                                      "nightly/reports/r.json", self.base + "/nightly//r.json"],
                 "ref_invalid": [self.base + "/nightly/queue.lock",
                                 self.base + "/nightly/state/state.sqlite3"]}
        for code, paths in cases.items():
            for path in paths:
                with self.subTest(path=path):
                    self.setUp_native_reset()
                    self.refused(code, {"outcome": lambda v, p=path: v.update(
                        report={"path": p, "sha256": "0" * 64})})

    def setUp_native_reset(self):
        db = sqlite3.connect(self.task / cp.NATIVE_STATE)
        db.execute("DELETE FROM events WHERE shift = ?", (SID,))
        db.execute("DELETE FROM shifts WHERE id = ?", (SID,))
        db.commit()
        db.close()

    @property
    def _first(self):
        c = compact(D1)
        intent = self.task / f"nightly/backup/intents/intent-{c}-00.json"
        resume = self.task / f"nightly/backup/resumes/resume-{c}-00.json"
        return {"intent": {"path": str(intent), "sha256": sha(intent.read_bytes())},
                "resume": {"path": str(resume), "sha256": sha(resume.read_bytes())}}


class GateTests(CloseCase):
    def test_canonical_publish_is_admitted_only_on_the_owning_route(self):
        before = (self.task / "task.json").read_bytes()
        decision = self.judge(shlex.join(self.words()))
        self.assertEqual((decision.permission, decision.code), ("allow", "close_publish"))
        self.assertEqual(self.judge(shlex.join(self.words(subcommand="inspect"))).code,
                         "close_publish_inspect")
        self.assertFalse(self.judge(shlex.join(self.words()), "claude").allowed)
        self.assertEqual((self.task / "task.json").read_bytes(), before)

    def test_gate_planner_matches_publisher_destinations(self):
        self.assertEqual(cp.plan(str(self.tasks), TASK, D1),
                         [str(self.task / ".task.json.20261201.close-publish-tmp"),
                          str(self.task / "task.json")])

    def test_gate_refusals(self):
        cases = [
            (self.words(task="other-task"), "close_publish_not_authorized"),
            (self.words(revision=8), "close_publish_claim"),
            (self.words(publisher=str(self.home / "close_publish.py")), "close_publish_unresolved"),
            (self.words(tasks_root=str(self.home)), "close_publish_unresolved"),
        ]
        for words, code in cases:
            with self.subTest(code=code, words=words):
                decision = self.judge(shlex.join(words))
                self.assertEqual((decision.permission, decision.code), ("deny", code))
        for command in ("python3 close_publish.py publish",
                        "python3 -m agent_bridge.orchestration.close_publish publish"):
            self.assertEqual(self.judge(command).code, "close_publish_unresolved")
        self.grant.stop()
        self.addCleanup(self.grant.start)
        self.assertEqual(self.judge(shlex.join(self.words())).code, "close_publish_not_authorized")

    def test_prose_mentions_keep_ordinary_routing(self):
        self.assertIsNone(gate._judge_close_publish(
            "codex", "grep -n 'close_publish publish' docs/CLOSE-PUBLISH.md",
            protected=(), capacity_db=None))


if __name__ == "__main__":
    unittest.main()
