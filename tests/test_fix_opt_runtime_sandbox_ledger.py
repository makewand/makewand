"""Regression tests for startup refund, bwrap failure classification, zombie compaction, and read-only budget queries."""

import _isolation  # noqa: F401

import errno
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from makewand import call_budget, execution_runtime, layered_budget, ledger_compaction
from makewand.execution_contract import ExecutionRequest
from makewand.providers.base import model_process_failure
from makewand.sandbox import ProviderStartupError


class TestRuntimeSandboxLedgerOpts(unittest.TestCase):
    def test_unlaunched_startup_environment_refunds_budget_call(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "budget.json"
            env = {
                "MAKEWAND_LAYERED_BUDGET": "1",
                "MAKEWAND_CALL_BUDGET_FILE": str(ledger),
                "MAKEWAND_MAX_MODEL_CALLS": "3",
                "MAKEWAND_TASK_ID": "req-startup-refund",
            }
            with patch.dict(os.environ, env, clear=False):
                req = ExecutionRequest(
                    task_id="req-startup-refund",
                    stage="direct",
                    engine="agy",
                    timeout_ms=60000,
                    cwd=td,
                    budget_file=str(ledger),
                    max_model_calls=3,
                )

                def fail_before_launch(_remaining):
                    return ProviderStartupError("启动环境检查失败：bwrap preflight").as_result("agy", True)

                res = execution_runtime.execute(req, fail_before_launch)
                self.assertEqual(res.status, "UNVERIFIED")
                self.assertEqual(res.error_kind, "startup_environment")

                info = call_budget.request_budget("req-startup-refund", budget_file=str(ledger))
                self.assertEqual(info["used"], 0)
                self.assertEqual(info["remaining"], 3)

    def test_launched_startup_environment_does_not_refund(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "budget.json"
            env = {
                "MAKEWAND_LAYERED_BUDGET": "1",
                "MAKEWAND_CALL_BUDGET_FILE": str(ledger),
                "MAKEWAND_MAX_MODEL_CALLS": "3",
                "MAKEWAND_TASK_ID": "req-startup-launched",
            }
            with patch.dict(os.environ, env, clear=False):
                req = ExecutionRequest(
                    task_id="req-startup-launched",
                    stage="direct",
                    engine="agy",
                    timeout_ms=60000,
                    cwd=td,
                    budget_file=str(ledger),
                    max_model_calls=3,
                )

                def fail_after_launch(_remaining):
                    execution_runtime.mark_provider_invocation()
                    return ProviderStartupError("late error").as_result("agy", True)

                execution_runtime.execute(req, fail_after_launch)
                info = call_budget.request_budget("req-startup-launched", budget_file=str(ledger))
                self.assertEqual(info["used"], 1)

    def test_bwrap_bind_mount_failure_classified_as_failed_even_with_wrappers_and_combined_output(self):
        from makewand.providers.base import _bwrap_startup_error
        stderr_msg = "bwrap: Can't bind mount /tmp/x.json on /tmp/x.json: No such file or directory\n"
        for wrapped_cmd in (
            ["/usr/bin/bwrap", "--ro-bind", "/usr", "/usr", "--", "agy", "-p", "hi"],
            ["/usr/bin/systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=8G", "--", "/usr/bin/bwrap", "--ro-bind", "/usr", "/usr", "--", "agy", "-p", "hi"],
            ["/usr/bin/prlimit", "--nofile=1024", "--", "/usr/bin/bwrap", "--ro-bind", "/usr", "/usr", "--", "agy", "-p", "hi"],
            ["/usr/bin/nice", "-n", "10", "/usr/bin/systemd-run", "--user", "--scope", "--", "/usr/bin/bwrap", "--", "agy"],
        ):
            ex = _bwrap_startup_error(wrapped_cmd, 1, False, b"", stderr_msg.encode("utf-8"))
            self.assertIsNotNone(ex, wrapped_cmd)
            self.assertTrue(getattr(ex, "sandbox_startup", False))

        # Provider adapters pass combined = f"{out}\n{err}" to model_process_failure
        with patch("makewand.cli_failure_log.record") as rec:
            res = model_process_failure("agy", 1, f"\n{stderr_msg}", stderr_msg, ex, readonly=True)
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(res.error_kind, "sandbox_startup")
        self.assertTrue(res.outcome_known)
        rec.assert_not_called()

        # Non-bwrap command, merged stderr, or any non-empty stdout (even a single newline) must NOT trigger sandbox_startup
        bwrap_cmd = ["/usr/bin/bwrap", "--ro-bind", "/usr", "/usr", "--", "agy", "-p", "hi"]
        self.assertIsNone(_bwrap_startup_error(["agy", "-p", "bwrap"], 1, False, b"", stderr_msg.encode("utf-8")))
        self.assertIsNone(_bwrap_startup_error(bwrap_cmd, 1, False, b"\n", stderr_msg.encode("utf-8")))
        self.assertIsNone(_bwrap_startup_error(bwrap_cmd, 1, False, b"partial output", stderr_msg.encode("utf-8")))
        self.assertIsNone(_bwrap_startup_error(bwrap_cmd, 1, True, b"", stderr_msg.encode("utf-8")))

    def test_bwrap_startup_failure_is_recognized_for_the_command_makewand_builds(self):
        # The recognizer wanted a "--" after bwrap; wrap_bwrap puts none, so no real
        # sandbox start failure was classified and each one ended UNKNOWN.
        from makewand import sandbox
        from makewand.providers.base import _bwrap_startup_error, _is_bwrap_command
        stderr_msg = b"bwrap: Can't bind mount /tmp/x.json on /tmp/x.json: No such file or directory\n"
        # Only the arguments are looked at: no bubblewrap has to be installed.
        with tempfile.TemporaryDirectory() as workspace, \
                patch("makewand.sandbox.resolve_trusted_bwrap", return_value="/usr/bin/bwrap"):
            built = sandbox.wrap_bwrap(["agy", "-p", "hi"], workspace=workspace, readonly=True)
        self.assertEqual(os.path.basename(built[0]), "bwrap")
        limited = ["/usr/bin/systemd-run", "--user", "--scope", "-p", "MemoryMax=8G", "--", *built]
        for cmd in (built, limited):
            self.assertTrue(_is_bwrap_command(cmd))
            error = _bwrap_startup_error(cmd, 1, False, b"", stderr_msg)
            self.assertTrue(getattr(error, "sandbox_startup", False))
        # The provider's own failure inside a sandbox that did start stays what it was.
        self.assertIsNone(_bwrap_startup_error(built, 1, False, b"", b"agy: not logged in\n"))
        self.assertIsNone(_bwrap_startup_error(built, 2, False, b"", stderr_msg))

    def test_ledger_compaction_archives_reaped_zombies_after_retention_without_refund(self):
        now = time.time()
        data = {
            "schema": 1,
            "maximum": 100,
            "archived_used": 0,
            "leases": {
                "live-1": {"keys": ["agy:provider"], "owner": {"pid": os.getpid()}, "expires_at": now + 60},
            },
            "attempts": [
                {"id": "reaped-expired", "status": "started", "started_at": now - 5 * 86400, "finished_at": now - 3 * 86400, "lease_reaped": True},
                {"id": "reaped-first-seen", "status": "started", "started_at": now - 5 * 86400, "lease_reaped": True},
                {"id": "unleased-lifetime", "status": "started", "started_at": now - 10 * 86400},
                {"id": "live-1", "status": "started", "started_at": now - 10 * 86400},
            ],
        }
        with patch("makewand.shared_capacity.referenced_attempts", return_value=set()):
            ledger_compaction.compact(data)
        remaining = {a["id"]: a for a in data["attempts"]}
        self.assertEqual(set(remaining), {"reaped-first-seen", "unleased-lifetime", "live-1"})
        self.assertIsNotNone(remaining["reaped-first-seen"].get("finished_at"))
        self.assertEqual(data["archived_used"], 1)

    def test_request_budget_read_fallback_on_erofs_avoids_fchmod_and_compacts_consistently(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            ledger = cfg / "call-budget.json"
            now = time.time()
            data = {"schema": 1, "maximum": 1000, "attempts": [
                {"id": "old-attempt", "status": "completed", "started_at": now - 5 * 86400,
                 "finished_at": now - 4 * 86400,
                 "scopes": [["tasks", "req-expired"], ["projects", "p:2026-11-26"], ["machine", "2026-11-26"]]},
            ]}
            layered_budget.initialize(data)
            data["scopes"]["tasks"]["req-ro"] = {"used": 1, "maximum": 3, "last_used": now}
            data["scopes"]["tasks"]["req-expired"] = {"used": 1, "maximum": 3, "last_used": now - 4 * 86400}
            data["scopes"]["projects"]["p:2026-11-26"] = {"used": 1, "maximum": 100, "last_used": now - 4 * 86400}
            data["scopes"]["machine"]["2026-11-26"] = {"used": 1, "maximum": 1000, "last_used": now - 4 * 86400}
            ledger.write_text(json.dumps(data), encoding="utf-8")
            (cfg / "shared-capacity.json").write_text(json.dumps({"schema": 1, "active": {}, "queue": []}), encoding="utf-8")

            with patch.dict(os.environ, {"MAKEWAND_CONFIG_DIR": str(cfg)}, clear=False), \
                 patch.object(call_budget, "_ledger", side_effect=OSError(errno.EROFS, "Read-only file system")), \
                 patch("os.fchmod", side_effect=OSError(errno.EROFS, "Read-only file system")):
                info = call_budget.request_budget("req-ro", budget_file=str(ledger))
                self.assertEqual(info["used"], 1)
                self.assertEqual(info["maximum"], 3)
                self.assertEqual(info["remaining"], 2)
                self.assertFalse(info["applied"])

                # Expired request must be compacted consistently even under EROFS/fchmod failure
                with self.assertRaises(call_budget.BudgetError):
                    call_budget.request_budget("req-expired", budget_file=str(ledger))

                with self.assertRaises(call_budget.BudgetError):
                    call_budget.request_budget("req-ro", maximum=4, budget_file=str(ledger))

            # FIFO must fail immediately without blocking
            fifo = cfg / "ledger.fifo"
            os.mkfifo(str(fifo))
            with patch.object(call_budget, "_ledger", side_effect=OSError(errno.EROFS, "Read-only file system")):
                with self.assertRaises(call_budget.BudgetError):
                    call_budget.request_budget("req-ro", budget_file=str(fifo))
