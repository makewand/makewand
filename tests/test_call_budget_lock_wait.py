"""Ledger lock waits, mirrored from Go's withLockedFile.

A deadline bounds waiting for another holder, never the transaction's own
I/O, and admission without a deadline waits for the ledger like Go's Reserve.
A fake monotonic clock that only moves while the code under test sleeps or
opens files keeps these deterministic on slow hosts.
"""
try:
    import _isolation  # noqa: F401
except ImportError:
    from tests import _isolation  # noqa: F401

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from makewand import accounting_files, call_budget, filelock


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.guard = threading.Lock()
        self.passed = threading.Event()
        self.target = float("inf")

    def monotonic(self):
        with self.guard:
            return self.now

    def advance(self, seconds):
        with self.guard:
            self.now += seconds
            if self.now >= self.target:
                self.passed.set()

    def sleep(self, _seconds):
        self.advance(1)
        time.sleep(.001)

    def module(self):
        return types.SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep, time=time.time)


class LedgerLockWaitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ledger = Path(temporary.name) / "calls.json"
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for key in ("MAKEWAND_CALL_BUDGET_FILE", "MAKEWAND_MAX_MODEL_CALLS", "MAKEWAND_LAYERED_BUDGET",
                    "MAKEWAND_MACHINE_DAILY_CALLS", "MAKEWAND_PROJECT_DAILY_CALLS", "MAKEWAND_LEASE_WAIT_SECONDS"):
            os.environ.pop(key, None)

    def reserve(self, **kwargs):
        return call_budget.reserve("synthetic", "fast", budget_file=str(self.ledger), max_model_calls=4, **kwargs)

    @contextmanager
    def held_ledger_lock(self):
        with accounting_files.pin(self.ledger) as files:
            fd = files.open(files.lock_name, create=True, writable=True)
            try:
                filelock.flock(fd, filelock.LOCK_EX | filelock.LOCK_NB)
                try:
                    yield
                finally:
                    filelock.flock(fd, filelock.LOCK_UN)
            finally:
                os.close(fd)

    def test_admission_without_a_deadline_waits_for_the_ledger(self):
        # Native Windows flake (TestMixedGoPythonProcessesCompeteForLastAccountSlot):
        # eight Go and Python processes contended for the ledger and a Python
        # child gave up after a hidden five-second budget, reporting "execution
        # deadline expired" although no deadline was set. Go's Reserve waits.
        clock = FakeClock()
        clock.target = clock.now + 60
        outcome = {}

        def admit():
            try:
                outcome["attempt"] = self.reserve()
            except call_budget.BudgetError as error:
                outcome["error"] = error
            finally:
                clock.passed.set()

        with patch.object(call_budget, "time", clock.module()):
            with self.held_ledger_lock():
                worker = threading.Thread(target=admit)
                worker.start()
                self.assertTrue(clock.passed.wait(30))
            worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", outcome)
        self.assertIsInstance(outcome.get("attempt"), str)

    def test_a_deadline_spent_opening_files_still_takes_a_free_lock(self):
        clock = FakeClock()
        real_pin = accounting_files.pin

        @contextmanager
        def slow_pin(value):
            with real_pin(value) as files:
                clock.advance(10)  # Windows ACL or scanner I/O used up the budget
                yield files

        with patch.object(call_budget, "time", clock.module()), patch.object(accounting_files, "pin", slow_pin):
            attempt = self.reserve(deadline_monotonic=clock.now + 5)
        self.assertIsInstance(attempt, str)

    def test_contended_lock_still_honors_the_deadline(self):
        clock = FakeClock()
        with patch.object(call_budget, "time", clock.module()), self.held_ledger_lock():
            with self.assertRaises(call_budget.BudgetDeadlineError):
                self.reserve(deadline_monotonic=clock.now + 5)


    def test_settlement_outlasts_a_lock_held_longer_than_five_seconds(self):
        # A ledger lock held for seven seconds while the provider finished turned a
        # completed call into UNKNOWN and its answer was not printed.
        attempt = self.reserve()
        call_budget.start(attempt, budget_file=str(self.ledger), max_model_calls=4)
        clock = FakeClock()
        clock.target = clock.now + 20
        outcome = {}

        def settle():
            try:
                call_budget.release_unstarted(attempt, budget_file=str(self.ledger), max_model_calls=4)
                outcome["released"] = call_budget.complete(
                    attempt, True, 1.0, result_status="PASSED", budget_file=str(self.ledger), max_model_calls=4)
            except call_budget.BudgetError as error:
                outcome["error"] = error
                clock.passed.set()

        with patch.object(call_budget, "time", clock.module()):
            with self.held_ledger_lock():
                worker = threading.Thread(target=settle)
                worker.start()
                self.assertTrue(clock.passed.wait(30))
            worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", outcome)
        self.assertIn("released", outcome)

    def outlast(self, transaction):
        """Run one transaction against a lock that is held until 20 seconds have passed."""
        clock = FakeClock()
        clock.target = clock.now + 20
        outcome = {}

        def run():
            try:
                transaction(clock)
            except call_budget.BudgetError as error:
                outcome["error"] = error
                clock.passed.set()

        with patch.object(call_budget, "time", clock.module()):
            with self.held_ledger_lock():
                worker = threading.Thread(target=run)
                worker.start()
                self.assertTrue(clock.passed.wait(30))
            worker.join(30)
        self.assertFalse(worker.is_alive())
        return outcome

    def test_each_transaction_after_launch_outlasts_the_lock_on_its_own(self):
        arguments = dict(budget_file=str(self.ledger), max_model_calls=4)
        for name, transaction in (
            ("complete", lambda attempt, clock: call_budget.complete(attempt, True, 1.0, result_status="PASSED", **arguments)),
            ("worker", lambda attempt, clock: call_budget.lease_update(attempt, "worker", os.getpid(), **arguments)),
            ("job_worker", lambda attempt, clock: call_budget.lease_update(attempt, "job_worker", os.getpid(), **arguments)),
            ("stopped", lambda attempt, clock: call_budget.lease_update(attempt, "stopped", **arguments)),
        ):
            with self.subTest(name):
                attempt = self.reserve()
                call_budget.start(attempt, **arguments)
                self.assertNotIn("error", self.outlast(lambda clock: transaction(attempt, clock)))

    def test_registering_a_running_process_waits_for_the_lock_within_its_deadline(self):
        arguments = dict(budget_file=str(self.ledger), max_model_calls=4)
        attempt = self.reserve()
        call_budget.start(attempt, **arguments)
        self.assertNotIn("error", self.outlast(lambda clock: call_budget.lease_update(
            attempt, "worker", os.getpid(), deadline=clock.now + 600, **arguments)))

    def test_registering_a_running_process_stops_waiting_at_its_deadline(self):
        # The deadline of a running command is not checked while its registration waits for
        # the lock: with 10 seconds to run it was allowed 60.
        arguments = dict(budget_file=str(self.ledger), max_model_calls=4)
        for action in ("worker", "job_worker"):
            for remaining, low, high in ((10, 9, 12), (1, 4, 6)):  # never less than the usual five
                with self.subTest(action=action, remaining=remaining):
                    attempt = self.reserve()
                    call_budget.start(attempt, **arguments)
                    clock = FakeClock()
                    with patch.object(call_budget, "time", clock.module()), self.held_ledger_lock():
                        with self.assertRaises(call_budget.BudgetDeadlineError):
                            call_budget.lease_update(attempt, action, os.getpid(), deadline=clock.now + remaining, **arguments)
                    self.assertTrue(low <= clock.now - 1000.0 <= high, clock.now - 1000.0)

    def test_recording_a_stopped_process_gives_up_after_one_lock_wait(self):
        # provider_process_lease retries "stopped". Every round began a 60-second wait of its
        # own, so a ledger held that long kept a finished call for three minutes.
        from makewand import execution_runtime
        arguments = dict(budget_file=str(self.ledger), max_model_calls=4)
        attempt = self.reserve()
        call_budget.start(attempt, **arguments)
        context = {"_attempt": attempt, "_budget_file": str(self.ledger), "_max_model_calls": 4}
        clock = FakeClock()
        with patch.object(call_budget, "time", clock.module()), \
                patch.object(execution_runtime, "current_context", lambda: context), \
                patch("makewand.shared_capacity.tool_update", lambda *args, **kwargs: None), \
                self.held_ledger_lock():
            execution_runtime.provider_process_lease("stopped")  # nothing raised: the process has ended
        self.assertTrue(59 <= clock.now - 1000.0 <= 62, clock.now - 1000.0)

    def test_a_finished_answer_survives_a_ledger_locked_past_that_wait(self):
        # The lock is held for 90 seconds from the moment the process has ended. Recording the
        # end gives up after 60; raising there replaced the finished answer with UNKNOWN.
        from makewand import execution_runtime
        from makewand.execution_contract import ExecutionRequest
        from makewand.providers import base
        clock = FakeClock()
        held, real_update, actions = threading.Event(), call_budget.lease_update, []

        def hold():
            with self.held_ledger_lock():
                held.set()
                clock.passed.wait(30)

        def update(attempt, action="heartbeat", *args, **kwargs):
            if action == "stopped" and "stopped" not in actions:
                clock.target = clock.now + 90
                holder.start()
                held.wait(30)
            actions.append(action)
            return real_update(attempt, action, *args, **kwargs)

        holder = threading.Thread(target=hold)
        request = ExecutionRequest(task_id="locked", stage="provider", engine="synthetic", repo_trust="trusted",
                                   budget_file=str(self.ledger), max_model_calls=4)
        with patch.object(call_budget, "time", clock.module()), patch.object(call_budget, "lease_update", update), \
                patch.dict(os.environ, MAKEWAND_LAYERED_BUDGET="1"):  # the layered ledger records the process
            result = execution_runtime.execute(request, lambda _remaining: (lambda run: (run[0] == 0, run[1], run[3]))(
                base.run_subprocess([sys.executable, "-I", "-c", "print('ANSWER')"], timeout=30)))
        holder.join(30)
        self.assertEqual(actions.count("stopped"), 1)
        self.assertEqual((result.status, (result.output or "").strip()), ("PASSED", "ANSWER"), result.error)
        data = json.loads(self.ledger.read_text())
        self.assertEqual(([entry["status"] for entry in data["attempts"]], data["leases"]), (["completed"], {}))

    def test_recording_a_stopped_process_still_retries_another_failure(self):
        from makewand import execution_runtime
        calls = []

        def flaky(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                raise OSError("interrupted")

        with patch.object(call_budget, "lease_update", flaky), \
                patch.object(execution_runtime, "current_context", lambda: {"_attempt": "a"}), \
                patch("makewand.shared_capacity.tool_update", lambda *args, **kwargs: None), \
                patch.object(execution_runtime.time, "sleep", lambda _seconds: None):
            execution_runtime.provider_process_lease("stopped")
        self.assertEqual(calls, ["stopped", "stopped"])

    def test_other_transactions_without_a_deadline_still_give_up_after_five_seconds(self):
        attempt = self.reserve()
        clock = FakeClock()
        with patch.object(call_budget, "time", clock.module()), self.held_ledger_lock():
            with self.assertRaises(call_budget.BudgetDeadlineError):
                call_budget.start(attempt, budget_file=str(self.ledger), max_model_calls=4)
        self.assertLessEqual(clock.now - 1000.0, 6)

    def test_an_expired_deadline_starts_no_io(self):
        with self.assertRaises(call_budget.BudgetDeadlineError):
            self.reserve(deadline_monotonic=time.monotonic() - 1)
        self.assertFalse(Path(str(self.ledger) + ".lock").exists())


if __name__ == "__main__":
    unittest.main()
