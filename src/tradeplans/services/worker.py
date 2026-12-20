"""One service invocation consumes exactly one explicit start request."""
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import time

from tradeplans.execution.live import running_live, _load
from tradeplans.execution.simulation import SimulatedRunner
from tradeplans.execution.startup import RecoveredInstance
from tradeplans.execution.state import StdoutJournal
from . import native, registry


@contextmanager
def _session(row, stopping):
    instance = row["instance_id"]
    digest = row["definition_hash"]
    if row["passive"] and (row["submit"] or row["resuming"]):
        raise ValueError("Passive monitoring cannot submit or resume")
    if row["submit"]:
        resume = bool(row["resuming"])
        with running_live(row["file_path"], submit=True, resume=instance if resume else None,
                          new_instance_id=None if resume else instance, expected_hash=digest,
                          shutdown_requested=stopping) as session:
            yield session.update
            if stopping():
                session.record_shutdown()
    else:
        source = Path(row["file_path"]).read_bytes()
        if sha256(source).hexdigest() != digest:
            raise ValueError("Installed definition changed")
        if row["passive"]:
            from tradeplans.brokers.schwab.contracts import resolve_option
            from tradeplans.monitoring.strategy import observe_step, schwab_snapshot
            from tradeplans.strategy.loader import YamlDocumentLoader
            from tradeplans.strategy.resolver import ContractResolver

            plan = YamlDocumentLoader(resolver=ContractResolver(resolve_option)).load(
                source.decode("utf-8-sig")
            )

            def preview():
                context = schwab_snapshot(plan, read_account_positions=True)
                observation = observe_step(plan, context)
                registry.observe(instance, asdict(observation))
                return False

            yield preview
            return
        plan = _load(source)
        with open(os.devnull, "w") as sink:
            runner = SimulatedRunner(plan, poll_seconds=5, journal=StdoutJournal(stream=sink, pretty=False),
                                     rule_recovery=RecoveredInstance(instance, digest, plan.entry.key, 0))

            def update():
                done = runner.update()
                if runner.suspended:
                    raise RuntimeError(runner.suspend_reason)
                return done or runner.get_step().is_terminal

            yield update


def execute(name, stop, *, operator_sid=None):
    rows = registry.rows("current=1 AND service_name=? AND state='STARTING'", (name,))
    if len(rows) != 1:
        return
    row = rows[0]
    pid = os.getpid()
    if operator_sid is not None:
        try:
            from .windows import grant_process_query
            grant_process_query(operator_sid)
        except Exception as exc:
            detail = f"Worker process query grant failed for PID {pid}: {native.error_label(exc)}"
            registry.transition(row, "FAILED", pid=pid, exit_detail=detail)
            raise
    try:
        started = native.process_start(pid)
    except Exception as exc:
        detail = f"Worker creation time query failed for PID {pid}: {native.error_label(exc)}"
        registry.transition(row, "FAILED", pid=pid, exit_detail=detail)
        raise
    if not registry.transition(row, "BOOTING", pid=pid, process_started_at=started):
        return

    def latest():
        return registry.instance(row["instance_id"])

    def stopping():
        return stop.is_set() or latest()["state"] not in {"BOOTING", "READY", "RUNNING"}

    state, detail = "STOPPED", None
    try:
        with _session(row, stopping) as update:
            boot = latest()
            if boot["state"] != "BOOTING" or stopping() or not registry.transition(boot, "READY"):
                return
            deadline = time.monotonic() + 60
            while latest()["state"] == "READY" and not stop.wait(.05):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Controller did not confirm startup")
            while not stopping():
                if update():
                    state = "COMPLETED"
                    break
                due = time.monotonic() + 5
                while time.monotonic() < due and not stopping():
                    stop.wait(.2)
    except BaseException as exc:
        state, detail = "FAILED", type(exc).__name__
        raise
    finally:
        last = latest()
        if last["state"] in {"BOOTING", "READY", "RUNNING", "STOPPING"}:
            registry.transition(last, state, exit_detail=detail)
