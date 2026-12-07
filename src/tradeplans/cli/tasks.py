"""Cooperative task dispatch. No worker threads or asynchronous broker calls."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import math
import time


@dataclass(frozen=True)
class Task:
    update: Callable[[], bool]
    interval: float

    def __post_init__(self):
        if not callable(self.update):
            raise TypeError("Task update must be callable")
        if type(self.interval) not in (float, int) or not math.isfinite(self.interval) or self.interval <= 0:
            raise ValueError("Task interval must be positive and finite")


class TaskGroup:
    """Run each due task once per pass; True means completed.

    Scheduling uses monotonic time and fixed delay after each update, never
    catch-up bursts. Errors propagate and stop the group. No task retries.
    """

    def __init__(self, tasks: Iterable[Task], *, clock=None, sleep=None, until: Task | None = None,
                 shutdown_requested: Callable[[], bool] | None = None):
        self._clock = clock if clock is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep
        self._pending = [(task, float("-inf")) for task in tasks]
        if not all(isinstance(task, Task) for task, _ in self._pending):
            raise TypeError("Expected Task instances")
        if len({id(task) for task, _ in self._pending}) != len(self._pending):
            raise ValueError("A task cannot be scheduled twice")
        if until is not None and not any(task is until for task, _ in self._pending):
            raise ValueError("Completion task must belong to the group")
        self._until = until
        self._failed = False
        self._shutdown_requested = shutdown_requested

    @property
    def pending(self) -> int:
        return len(self._pending)

    def tick(self) -> bool:
        """Perform at most one update per due task; never sleep."""
        if self._failed:
            raise RuntimeError("Task group already failed")
        try:
            for task, due in tuple(self._pending):
                if self._shutdown_requested is not None and self._shutdown_requested():
                    self._pending.clear()
                    return True
                if self._clock() < due:
                    continue
                done = task.update()
                if type(done) is not bool:
                    raise TypeError("Task update must return a bool")
                self._pending = [(t, d) for t, d in self._pending if t is not task]
                if done and task is self._until:
                    self._pending.clear()
                    return True
                if not done:
                    self._pending.append((task, self._clock() + task.interval))
        except BaseException:
            self._failed = True
            raise
        return not self._pending

    def run(self) -> None:
        while not self.tick():
            delay = min(due for _, due in self._pending) - self._clock()
            if delay > 0:
                self._sleep(min(delay, 0.1) if self._shutdown_requested is not None else delay)
