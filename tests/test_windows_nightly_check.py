"""The Windows nightly check with a fake scheduler and desktop."""
from __future__ import annotations

import base64
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_bridge import config, drift, easy_setup, onboard, store
from agent_bridge.platform import base


SID = "S-1-5-21-111-222-333-1001"
TASK = rf"\Agent Bridge Nightly Check ({SID})"
NS = {"": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class WindowsNightlyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = str(self.root / "home")
        self.repo = self.root / "old café & bridge"
        self.repo.mkdir()
        self.python = self.root / "Python & café" / "python.exe"
        self.python.parent.mkdir()
        self.python.with_name("pythonw.exe").touch()
        self.system = self.root / "Windows" / "System32"
        self.task = None
        self.state = 3
        self.commands = []
        self.alert_scripts = []
        self.query_code = None
        self.failure = None
        for module in (drift, easy_setup, onboard):
            self.enterContext(mock.patch.object(module, "sys", mock.Mock(
                wraps=sys, platform="win32", executable=str(self.python))))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": self.home, "USERPROFILE": self.home, "APPDATA": str(self.root / "Roaming"),
            "CODEX_HOME": str(self.root / "codex"), "CODEX_JOB_RUNNER_STATE": str(self.root / "state"),
        }))
        self.enterContext(mock.patch.object(config, "REPO_ROOT", str(self.repo)))
        self.enterContext(mock.patch.object(config, "local_config_path", return_value=str(self.root / "local.json")))
        self.enterContext(mock.patch.object(drift, "_windows_schedule_user", return_value=SID))
        self.enterContext(mock.patch.object(drift, "_windows_system_dir", return_value=self.system))
        self.enterContext(mock.patch.object(drift, "subprocess", SimpleNamespace(
            **{**vars(subprocess), "run": self.run_windows, "CREATE_NO_WINDOW": 0x08000000})))

    def run_windows(self, command, **kwargs):
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertTrue(kwargs["capture_output"])
        self.assertLessEqual(kwargs["timeout"], 15)
        exe = Path(command[0])
        if exe.name == "powershell.exe":
            self.assertEqual(exe, self.system / "WindowsPowerShell" / "v1.0" / "powershell.exe")
            script = base64.b64decode(command[-1]).decode("utf-16-le")
            if "Schedule.Service" not in script:
                self.alert_scripts.append(script)
                if isinstance(self.failure, Exception):
                    raise self.failure
                return subprocess.CompletedProcess(command, 1, b"")
            self.assertIn(TASK, script)
            if self.query_code is not None:
                return subprocess.CompletedProcess(command, self.query_code, b"")
            if self.task is None:
                return subprocess.CompletedProcess(command, 3, b"")
            xml = self.task.decode("utf-16").encode("utf-16-le")
            stdout = str(self.state).encode("ascii") + b"\r\n" + base64.b64encode(xml)
            return subprocess.CompletedProcess(command, 0, stdout)

        self.assertEqual(exe, self.system / "schtasks.exe")
        self.assertEqual(command[2:4], ["/tn", TASK])
        self.commands.append(command[1:])
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return subprocess.CompletedProcess(command, self.failure, b"")
        if command[1] == "/create":
            self.assertEqual(command[4], "/xml")
            self.assertEqual(command[6:], [] if self.task is None else ["/f"])
            self.task = Path(command[5]).read_bytes()
        else:
            self.assertEqual(command[1:], ["/delete", "/tn", TASK, "/f"])
            self.assertIsNotNone(self.task)
            self.task = None
        return subprocess.CompletedProcess(command, 0, b"")

    def offer(self, answer, *, moved=None):
        question = mock.Mock(return_value=answer)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            ok = easy_setup.offer_daily_check(self.home, question, easy_setup.load_record(self.home), moved)
        question.assert_called_once()
        self.assertTrue(question.call_args.args[0].startswith(easy_setup.DAILY_QUESTION))
        return ok, shown.getvalue(), question.call_args.args[0]

    def task_xml(self):
        return ET.fromstring(self.task)

    def replace_field(self, path, value):
        task = self.task_xml()
        task.find(path, NS).text = value
        self.task = ET.tostring(task, encoding="utf-16", xml_declaration=True)

    def test_xml_fields_per_user_and_hard_paths(self):
        settings = self.root / "préférences & options.json"
        settings.touch()
        self.assertEqual(drift.install_schedule(str(settings), home=self.home), TASK)
        task = self.task_xml()
        values = {
            "RegistrationInfo/URI": TASK,
            "Principals/Principal/UserId": SID,
            "Principals/Principal/LogonType": "InteractiveToken",
            "Principals/Principal/RunLevel": "LeastPrivilege",
            "Triggers/CalendarTrigger/StartBoundary": "2020-01-01T03:30:00",
            "Triggers/CalendarTrigger/EndBoundary": "9999-01-01T00:00:00",
            "Triggers/CalendarTrigger/ScheduleByDay/DaysInterval": "1",
            "Settings/MultipleInstancesPolicy": "IgnoreNew",
            "Settings/DisallowStartIfOnBatteries": "false",
            "Settings/StopIfGoingOnBatteries": "false",
            "Settings/StartWhenAvailable": "true",
            "Settings/WakeToRun": "false",
            "Settings/ExecutionTimeLimit": "PT1H",
            "Actions/Exec/Command": str(self.python.with_name("pythonw.exe")),
            "Actions/Exec/WorkingDirectory": str(self.repo),
            "Actions/Exec/Arguments": f'"{self.repo / "setup_bridge.py"}" doctor --requalify-only '
                                      f'--scheduled --quiet --config "{settings}"',
        }
        for path, value in values.items():
            with self.subTest(path=path):
                self.assertEqual(task.findtext(path, namespaces=NS), value)
        for section in ("Principals", "Triggers", "Actions"):
            self.assertEqual(len(task.find(section, NS)), 1)
        self.assertNotIn("/rp", self.commands[0])
        self.assertNotEqual(drift._windows_task_name(SID + "2"), TASK)
        self.assertEqual(drift.existing_schedule(drift.read_schedule(self.home)), str(settings))
        # A literal quote cannot be in a Windows filename. Exercise the argv
        # serializer with a synthetic value, without asking either OS to open it.
        quoted = r'C:\café & tests\he said "hello".json'
        xml = drift._windows_task(str(self.python), str(self.repo), quoted, SID)
        args = ET.fromstring(ET.tostring(xml)).findtext("Actions/Exec/Arguments", namespaces=NS)
        self.assertTrue(args.endswith(r'--config "C:\café & tests\he said \"hello\".json"'), args)

    def test_yes_again_after_a_move_then_no(self):
        ok, shown, question = self.offer("")
        self.assertTrue(ok, shown)
        self.assertIn("[Y/n]", question)
        old = self.repo
        self.repo = old.rename(self.root / "new café & bridge")
        with mock.patch.object(config, "REPO_ROOT", str(self.repo)):
            self.assertTrue(self.offer("yes", moved=str(old))[0])
        self.assertFalse(old.exists())
        self.assertEqual(self.task_xml().findtext("Actions/Exec/WorkingDirectory", namespaces=NS), str(self.repo))
        self.assertTrue(self.offer("no")[0])
        self.assertIsNone(self.task)
        ok, shown, question = self.offer("")
        self.assertTrue(ok, shown)
        self.assertIn("[y/N]", question)
        self.assertEqual([args[0] for args in self.commands], ["/create", "/create", "/delete"])

    def test_xml_round_trip_accepts_scheduler_metadata_and_defaults(self):
        self.assertTrue(self.offer("yes")[0])
        task = self.task_xml()
        task.set("version", "1.4")
        options = task.find("Settings", NS)
        options.remove(options.find("WakeToRun", NS))
        idle = ET.SubElement(options, f"{{{NS['']}}}IdleSettings")
        ET.SubElement(idle, f"{{{NS['']}}}StopOnIdleEnd").text = "true"
        ET.indent(task)
        self.task = ET.tostring(task, encoding="utf-16", xml_declaration=True)
        self.assertTrue(self.offer("no")[0])
        self.assertIsNone(self.task)

    def test_edited_trigger_command_arguments_or_settings_are_left_alone(self):
        self.assertTrue(self.offer("yes")[0])
        original = self.task
        for path, edit in (("Triggers/CalendarTrigger/StartBoundary", "2020-01-01T01:30:00"),
                           ("Actions/Exec/Command", str(self.python)),
                           ("Actions/Exec/Arguments", "--made-up"),
                           ("Settings/WakeToRun", "true")):
            with self.subTest(path=path):
                self.task = original
                self.replace_field(path, edit)
                edited = self.task
                for reply in ("yes", "no"):
                    ok, shown, _ = self.offer(reply)
                    self.assertFalse(ok)
                    self.assertIn("The nightly check schedule was left alone because it was edited.", shown)
                    self.assertEqual(self.task, edited)
        self.assertEqual(len(self.commands), 1)

    def test_policy_refusal_missing_or_slow_schtasks_is_reported(self):
        self.assertTrue(self.offer("yes")[0])
        original = self.task
        for failure in (1, FileNotFoundError("schtasks.exe"),
                        subprocess.TimeoutExpired("schtasks.exe", 10)):
            with self.subTest(failure=failure):
                self.failure = failure
                for reply in ("yes", "no"):
                    ok, shown, _ = self.offer(reply)
                    self.assertFalse(ok)
                    self.assertEqual(shown.strip(), "Setup couldn't change the nightly check.")
                    self.assertEqual(self.task, original)
        self.query_code = 1
        ok, shown, _ = self.offer("yes")
        self.assertFalse(ok)
        self.assertEqual(shown.strip(), "Setup couldn't change the nightly check.")
        self.assertEqual(self.task, original)

    def test_missing_pythonw_leaves_existing_task_untouched(self):
        self.assertTrue(self.offer("yes")[0])
        original = self.task
        self.python.with_name("pythonw.exe").unlink()
        ok, shown, _ = self.offer("yes")
        self.assertFalse(ok)
        self.assertIn("The nightly check can't be set up because pythonw.exe is missing.", shown)
        self.assertEqual(self.task, original)
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(self.offer("no")[0])

    def test_uninstall_previews_preserves_edits_and_removes_ours(self):
        answers = onboard.validate_answers({
            "version": 1, "directions": "both",
            "targets": {"codex": True, "claude_code": True, "claude_desktop": False},
            "privacy": {"mode": "baseline", "peers": {}}, "local_ollama": {"enabled": False},
        })
        self.assertTrue(self.offer("yes")[0])
        original = self.task
        preview = onboard.uninstall(answers, str(self.repo), home=self.home)
        self.assertIn(TASK, preview["would_change"])
        self.assertEqual(self.task, original)
        self.replace_field("Settings/StartWhenAvailable", "false")
        edited = self.task
        report = onboard.uninstall(answers, str(self.repo), home=self.home, apply_changes=True)
        self.assertTrue(any(TASK in conflict for conflict in report["preserved_conflicts"]))
        self.assertEqual(self.task, edited)
        self.task = original
        report = onboard.uninstall(answers, str(self.repo), home=self.home, apply_changes=True)
        self.assertIn(TASK, report["would_change"])
        self.assertIsNone(self.task)

    def test_doctor_cli_and_busy_task(self):
        with contextlib.redirect_stdout(io.StringIO()) as installed:
            self.assertEqual(drift.main(["--install-schedule"]), 0)
        self.assertEqual(installed.getvalue().strip(), TASK)
        self.state = 4
        ok, shown, _ = self.offer("no")
        self.assertFalse(ok)
        self.assertIn("The nightly check is busy", shown)
        self.assertIsNotNone(self.task)
        self.state = 3
        self.assertEqual(drift.main(["--remove-schedule"]), 0)
        self.assertIsNone(self.task)

    def test_doctor_probe_child_of_pythonw_has_no_console(self):
        pythonw = self.python.with_name("pythonw.exe")
        with mock.patch.object(base, "sys", SimpleNamespace(platform="win32", executable=str(pythonw))), \
             mock.patch.object(base.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
             mock.patch.object(drift.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            result, error = drift._run_with_cause([str(self.root / "invented.exe")], cwd=self.home, text="")
        self.assertIsNone(error)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_notification_uses_existing_words_once_per_problem_and_fails_quietly(self):
        os.environ.pop(drift.NO_DESKTOP_ALERTS_ENV, None)
        self.failure = subprocess.TimeoutExpired("powershell.exe", 15)
        for _ in range(2):
            drift.report_attention(self.home, {"ok": False, "needs_you": ["Sign in."]})
        self.failure = None  # A blocked notification may also just exit nonzero.
        drift.report_attention(self.home, {"ok": False, "needs_you": ["Update."]})
        self.assertEqual(len(self.alert_scripts), 2)
        for script in self.alert_scripts:
            self.assertIn("ShowBalloonTip", script)
            self.assertIn("Agent Bridge needs attention", script)
            self.assertIn("Ask Claude or Codex to check Agent Bridge.", script)
        self.assertEqual(store.read_json(drift.paths(self.home)["attention"])["needs_you"], ["Update."])


if __name__ == "__main__":
    unittest.main()
