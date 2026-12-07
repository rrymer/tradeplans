"""Deterministic cooperative dispatcher tests."""
import unittest
from unittest.mock import Mock, patch

from tradeplans.cli.tasks import Task, TaskGroup
from tradeplans.cli.main import main


class TaskGroupTests(unittest.TestCase):
    def test_interleaves_and_removes_finished_tasks(self):
        now = [0.0]
        calls = []

        def update_a():
            calls.append(("a", now[0]))
            return now[0] >= 4

        def update_b():
            calls.append(("b", now[0]))
            return now[0] >= 3

        def sleep(delay):
            now[0] += delay

        group = TaskGroup([Task(update_a, 2), Task(update_b, 3)],
                          clock=lambda: now[0], sleep=sleep)
        group.run()
        self.assertEqual(calls, [("a", 0), ("b", 0), ("a", 2), ("b", 3), ("a", 4)])
        self.assertEqual(group.pending, 0)

    def test_tick_does_not_sleep_or_repeat_early(self):
        now = [0]
        update = Mock(return_value=False)
        sleep = Mock()
        group = TaskGroup([Task(update, 5)], clock=lambda: now[0], sleep=sleep)
        self.assertFalse(group.tick())
        self.assertFalse(group.tick())
        update.assert_called_once()
        sleep.assert_not_called()
        now[0] = 100
        self.assertFalse(group.tick())
        self.assertEqual(update.call_count, 2)

    def test_error_stops_group_without_retry(self):
        failure = Mock(side_effect=RuntimeError("uncertain"))
        next_task = Mock(return_value=True)
        group = TaskGroup([Task(failure, 1), Task(next_task, 1)])
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            group.tick()
        with self.assertRaisesRegex(RuntimeError, "already failed"):
            group.tick()
        failure.assert_called_once()
        next_task.assert_not_called()

    def test_companion_stops_when_primary_finishes(self):
        now = [0.0]
        companion = Mock(return_value=False)
        primary = Mock(side_effect=[False, True])
        task = Task(primary, 5)
        group = TaskGroup([Task(companion, 15), task], until=task,
                          clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay))
        group.run()
        self.assertEqual(primary.call_count, 2)
        companion.assert_called_once()
        self.assertEqual(group.pending, 0)
        self.assertEqual(now[0], 5)

    def test_group_is_not_public_command(self):
        with self.assertRaises(SystemExit):
            main(["group", "positions", "monitor"])

    def test_shutdown_stops_scheduling_without_another_update(self):
        now = [0.0]
        requested = [False]
        update = Mock(return_value=False)

        def sleep(delay):
            self.assertLessEqual(delay, 0.1)
            now[0] += delay
            requested[0] = True

        group = TaskGroup([Task(update, 60)], clock=lambda: now[0], sleep=sleep,
                          shutdown_requested=lambda: requested[0])
        group.run()
        update.assert_called_once()
        self.assertEqual(group.pending, 0)

    def test_invalid_intervals(self):
        for interval in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                Task(lambda: True, interval)
