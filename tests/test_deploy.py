"""Runner-management tests: no GitHub registration, job execution or broker I/O."""

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from tradeplans_deploy import cli, process
from tradeplans_deploy.runner import config, service_host


class RunnerConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "runner with spaces"
        self.root.mkdir()
        (self.root / "run.cmd").touch()
        (self.root / ".runner").touch()
        self.enterContext(patch.dict(os.environ, {config.RUNNER_ENV: str(self.root)}))

    def test_path_is_pinned_and_not_interpolated_into_shell(self):
        self.assertEqual(config.runner_directory(), self.root)
        payload = config.encode("S-1-5-21-100", self.root)
        with patch.dict(os.environ, {config.RUNNER_ENV: "different"}):
            self.assertEqual(config.decode(payload), ("S-1-5-21-100", self.root))
        image = config.image(payload)
        self.assertIn("-I -S", image)
        self.assertIn("tradeplans_deploy.runner.service_host", image)
        self.assertTrue(image.endswith(payload))

    def test_requires_configured_foreground_runner(self):
        (self.root / ".runner").unlink()
        with self.assertRaisesRegex(ValueError, "Configure"):
            config.runner_directory()
        (self.root / ".runner").touch()
        (self.root / ".service").touch()
        with self.assertRaisesRegex(ValueError, "GitHub-native"):
            config.runner_directory()
        with self.assertRaisesRegex(ValueError, "absolute"):
            config.runner_directory("relative")

    def test_cli_has_only_service_management_commands(self):
        parser = cli.build_parser()
        args = parser.parse_args(["runner", "provision", "--account", "Runner", "--operator", "Manager"])
        self.assertEqual((args.account, args.operator, args.manual_start), ("Runner", "Manager", False))
        with redirect_stdout(StringIO()):
            fake = MagicMock()
            fake.manage.return_value = {"state": "RUNNING"}
            with (patch.object(cli.sys, "platform", "win32"),
                  patch.dict(sys.modules, {"tradeplans_deploy.runner.windows": fake})):
                self.assertEqual(cli.main(["runner", "status"]), 0)
            fake.manage.assert_called_once_with("status", account=None, operator=None, manual_start=False)
        for action in ("start", "stop", "restart", "deprovision"):
            self.assertEqual(parser.parse_args(["runner", action]).command, action)


class RunnerProcessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "run.cmd").touch()
        (self.root / ".runner").touch()
        self.api, self.con, self.event, self.job, self.process = [MagicMock() for _ in range(5)]
        self.api.GetSystemDirectory.return_value = str(self.root)
        self.con.CREATE_SUSPENDED = 4
        self.con.CREATE_NEW_PROCESS_GROUP = 512
        self.event.WAIT_OBJECT_0 = 0
        self.event.WaitForSingleObject.return_value = 258
        self.job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 8192
        self.job.JobObjectExtendedLimitInformation = 9
        self.job.JobObjectBasicAccountingInformation = 1
        self.handle, self.thread, self.job_handle = MagicMock(), MagicMock(), MagicMock()
        self.job.CreateJobObject.return_value = self.job_handle
        self.process.CreateProcess.return_value = (self.handle, self.thread, 1234, 5678)
        self.accounting = [1, 0]

        def query(handle, category):
            if category == 9:
                return {"BasicLimitInformation": {"LimitFlags": 0}}
            return {"ActiveProcesses": self.accounting.pop(0)}

        self.job.QueryInformationJobObject.side_effect = query
        self.stop = Event()
        self.enterContext(patch.dict(sys.modules, {
            "win32api": self.api, "win32con": self.con, "win32event": self.event,
            "win32job": self.job, "win32process": self.process,
        }))
        self.console = MagicMock()
        self.console.GenerateConsoleCtrlEvent.return_value = 1
        self.enterContext(patch.object(process, "_console", return_value=MagicMock(
            **{"__enter__.return_value": self.console}
        )))

    def test_contained_run_cmd_and_graceful_stop(self):
        ordered = MagicMock()
        ordered.attach_mock(self.job.AssignProcessToJobObject, "assign")
        ordered.attach_mock(self.process.ResumeThread, "resume")
        ready = MagicMock(side_effect=self.stop.set)
        service_host.run_runner(self.root, self.stop, ready)
        args = self.process.CreateProcess.call_args.args
        self.assertIn("cmd.exe", args[0])
        self.assertTrue(args[1].endswith("/d /s /c run.cmd"))
        self.assertEqual(args[5], 516)
        self.assertEqual(args[7], str(self.root))
        self.assertEqual(ordered.mock_calls[0].args, (self.job_handle, self.handle))
        self.assertEqual(ordered.mock_calls[1].args, (self.thread,))
        self.assertEqual(self.job.SetInformationJobObject.call_args.args[2]["BasicLimitInformation"]["LimitFlags"], 8192)
        self.console.GenerateConsoleCtrlEvent.assert_called_once_with(1, 1234)
        self.job_handle.Close.assert_called_once()
        self.handle.Close.assert_called_once()
        self.thread.Close.assert_called_once()
        ready.assert_called_once()

    def test_unexpected_exit_is_failure_and_closes_job(self):
        self.event.WaitForSingleObject.return_value = self.event.WAIT_OBJECT_0
        self.process.GetExitCodeProcess.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "exited unexpectedly"):
            service_host.run_runner(self.root, self.stop, MagicMock())
        self.job_handle.Close.assert_called_once()
        self.console.GenerateConsoleCtrlEvent.assert_not_called()

    def test_shutdown_timeout_closes_the_owned_job(self):
        self.accounting = [1, 1]
        with patch.object(process.time, "monotonic", side_effect=[0, 46]):
            with self.assertRaises(TimeoutError):
                service_host.run_runner(self.root, self.stop, MagicMock(side_effect=self.stop.set))
        self.console.GenerateConsoleCtrlEvent.assert_called_once_with(1, 1234)
        self.job_handle.Close.assert_called_once()

    def test_child_readiness_gates_announcement(self):
        ready = MagicMock(side_effect=self.stop.set)
        probe = MagicMock(side_effect=[False, True])
        order = MagicMock()
        order.attach_mock(probe, "probe")
        order.attach_mock(ready, "ready")
        process.run_process(self.root / "child.exe", [], self.root, self.stop, ready,
                            probe=probe, environment={"SYSTEMROOT": "example"})
        self.assertEqual([call[0] for call in order.mock_calls], ["probe", "probe", "ready"])
        self.assertEqual(self.process.CreateProcess.call_args.args[6], {"SYSTEMROOT": "example"})

    def test_child_readiness_timeout_cleans_up(self):
        ready = MagicMock()
        with patch.object(process.time, "monotonic", side_effect=[0, 36]):
            with self.assertRaisesRegex(TimeoutError, "readiness"):
                process.run_process(self.root / "child.exe", [], self.root, self.stop, ready,
                                    probe=lambda: False)
        ready.assert_not_called()
        self.job_handle.Close.assert_called_once()

    def test_failed_assignment_never_resumes_suspended_process(self):
        self.job.AssignProcessToJobObject.side_effect = OSError("assignment failed")
        with self.assertRaises(OSError):
            service_host.run_runner(self.root, self.stop, MagicMock())
        self.process.ResumeThread.assert_not_called()
        self.process.TerminateProcess.assert_called_once_with(self.handle, 1)
        self.job_handle.Close.assert_called_once()


@unittest.skipUnless(sys.platform == "win32", "Windows SCM adapter")
class RunnerSCMTests(unittest.TestCase):
    def test_real_windows_process_host_with_harmless_batch_file(self):
        # Exercise the actual Win32 creation/containment API without starting
        # or registering a GitHub runner, installing a service or using secrets.
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / ".runner").touch()
            (root / "run.cmd").write_text("@echo off\nexit /b 0\n", encoding="ascii")
            ready = MagicMock()
            with self.assertRaisesRegex(RuntimeError, "exited unexpectedly"):
                service_host.run_runner(root, Event(), ready)
            ready.assert_called_once()

    def test_runner_provision_requires_account_separation_and_nonadmin(self):
        from tradeplans import windows_service as w
        account = "S-1-5-21-100"
        manager = "S-1-5-21-200"
        with (patch.object(w, "_require_admin"), patch.object(w, "_account", return_value=(account, "HOST\\Runner")),
              patch.object(w, "getpass") as password):
            with self.assertRaisesRegex(ValueError, "different users"):
                w.provision("test", "test", lambda owner: "test", account="Runner",
                            operator="Runner", restricted=True)
            password.assert_not_called()
        with (patch.object(w, "_require_admin"), patch.object(w, "_account", side_effect=[
                    (account, "HOST\\Runner"), (manager, "HOST\\Manager")]),
              patch.object(w, "getpass", return_value="not-a-real-password"),
              patch.object(w.sys, "stdin", MagicMock()), patch.object(w.security, "LogonUser") as logon,
              patch.object(w.security, "GetTokenInformation", return_value=[("admin", 0)]),
              patch.object(w.security, "ConvertSidToStringSid", side_effect=[account, "S-1-5-32-544"]),
              patch.object(w.scm, "CreateService") as create):
            with self.assertRaisesRegex(ValueError, "Administrators"):
                w.provision("test", "test", lambda owner: "test", account="Runner",
                            operator="Manager", restricted=True)
            logon.return_value.Close.assert_called_once()
            create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
