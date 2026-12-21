"""Exercise the SCM stop loop without requiring a running Windows service."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch


class ServiceError(Exception):
    def __init__(self, code):
        self.winerror = code


def status(state, error=0, specific=0):
    return {"state": state, "win32_exit_code": error, "service_exit_code": specific}


class StopTransitionTests(unittest.TestCase):
    def setUp(self):
        # Load the actual helper with fake SCM bindings on all CI platforms.
        import tradeplans
        path = Path(tradeplans.__file__).with_name("windows_service.py")
        spec = importlib.util.spec_from_file_location("stop_transition_host", path)
        self.host = importlib.util.module_from_spec(spec)
        scm = Mock()
        with patch.dict(sys.modules, {"pywintypes": Mock(error=ServiceError),
                                      "win32api": Mock(), "win32con": Mock(),
                                      "win32security": Mock(), "win32service": scm}):
            spec.loader.exec_module(self.host)
        self.control = scm.ControlService
        self.query = self.enterContext(patch.object(self.host, "_status"))
        self.clock = Mock()
        self.clock.monotonic.return_value = 0
        self.enterContext(patch.object(self.host, "time", self.clock))

    def test_1061_then_pending_then_stopped(self):
        self.control.side_effect = ServiceError(1061)
        self.query.side_effect = [status("RUNNING"), status("STOP_PENDING"), status("STOPPED")]
        self.assertEqual(self.host._stop("tunnel", 1)["state"], "STOPPED")
        self.control.assert_called_once()

    def test_1062_then_stopped(self):
        self.control.side_effect = ServiceError(1062)
        self.query.side_effect = [status("RUNNING"), status("STOPPED")]
        self.assertEqual(self.host._stop("tunnel", 1)["state"], "STOPPED")
        self.control.assert_called_once()

    def test_retry_when_still_running(self):
        self.control.side_effect = [ServiceError(1061), None]
        self.query.side_effect = [status("RUNNING"), status("RUNNING"), status("STOP_PENDING"),
                                  status("STOPPED")]
        self.assertEqual(self.host._stop("tunnel", 1)["state"], "STOPPED")
        self.assertEqual(self.control.call_count, 2)

    def test_successful_request_not_repeated(self):
        self.query.side_effect = [status("START_PENDING"), status("RUNNING"), status("RUNNING"),
                                  status("STOP_PENDING"), status("STOPPED")]
        self.assertEqual(self.host._stop("tunnel", 1)["state"], "STOPPED")
        self.control.assert_called_once()

    def test_pending_and_terminal_error(self):
        self.query.side_effect = [status("STOP_PENDING"), status("STOPPED", error=1064)]
        with self.assertRaisesRegex(ValueError, "1064"):
            self.host._stop("tunnel", 1)
        self.control.assert_not_called()

    def test_deadline_on_repeated_refusal(self):
        self.control.side_effect = ServiceError(1061)
        self.query.return_value = status("RUNNING")
        self.clock.monotonic.side_effect = [0, 0, 30, 60]
        with self.assertRaises(TimeoutError):
            self.host._stop("tunnel", 1)
        self.assertEqual(self.control.call_count, 2)

    def test_other_error_propagates(self):
        self.control.side_effect = ServiceError(5)
        self.query.return_value = status("RUNNING")
        with self.assertRaises(ServiceError) as caught:
            self.host._stop("tunnel", 1)
        self.assertEqual(caught.exception.winerror, 5)

    def test_already_stopped(self):
        self.query.return_value = status("STOPPED")
        self.assertEqual(self.host._stop("tunnel", 1)["state"], "STOPPED")
        self.control.assert_not_called()
