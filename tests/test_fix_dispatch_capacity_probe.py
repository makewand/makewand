"""Regression tests for shared_capacity phantom row reaping and default layered ledger under capacity policy."""

import _isolation  # noqa: F401

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from makewand import call_budget, layered_budget, shared_capacity
from makewand.execution_contract import ExecutionRequest
from makewand import execution_runtime


class TestDispatchCapacityAndLedger(unittest.TestCase):
    def _write_policy(self, tmp: Path, global_max: int = 2) -> None:
        cfg = tmp / ".config" / "makewand"
        cfg.mkdir(parents=True, exist_ok=True)
        policy_path = cfg / "capacity-policy.json"
        import json
        policy_path.write_text(
            json.dumps({
                "schema": 1,
                "global_max": global_max,
                "project_max": 1,
                "tool_max": 2,
                "wait_seconds": 300,
                "providers": {"codex": 2, "agy": 2, "claude": 2, "grok": 1, "muse": 1},
            }),
            encoding="utf-8",
        )

    def test_deleted_private_ledger_reaped_once_lease_dead_or_expired(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_policy(home, global_max=1)
            proj = home / "proj"
            proj.mkdir()
            scratch = Path(tempfile.mkdtemp(prefix="priv-", dir=str(home)))
            private_ledger = scratch / "ledger.json"

            env = {
                "HOME": str(home),
                "MAKEWAND_CONFIG_DIR": str(home / ".config" / "makewand"),
                "MAKEWAND_PROJECT_ROOT": str(proj),
                "MAKEWAND_LAYERED_BUDGET": "1",
                "MAKEWAND_MAX_MODEL_CALLS": "3",
                "MAKEWAND_LEASE_WAIT_SECONDS": "0",
            }
            with patch.dict(os.environ, env, clear=False):
                attempt = call_budget.reserve("codex", "fast", task_id="req-a", budget_file=str(private_ledger))
                call_budget.complete(attempt, True, 1.0, budget_file=str(private_ledger))
                shutil.rmtree(scratch)

                # Expire the cached lease in shared-capacity.json (simulating owner exit/expiry after ledger deletion).
                cap_state_path = home / ".config" / "makewand" / shared_capacity.STATE_NAME
                import json
                state = json.loads(cap_state_path.read_text(encoding="utf-8"))
                for row in state["active"].values():
                    row["lease"]["expires_at"] = 1.0
                cap_state_path.write_text(json.dumps(state), encoding="utf-8")

                with patch("makewand.account_leases.alive", return_value=False):
                    attempt_b = call_budget.reserve("agy", "fast", task_id="req-b")
                call_budget.complete(attempt_b, True, 0.5)

    def test_capacity_policy_without_ledger_env_uses_default_layered_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_policy(home, global_max=2)
            proj = home / "proj"
            proj.mkdir()

            env = {
                "HOME": str(home),
                "MAKEWAND_CONFIG_DIR": str(home / ".config" / "makewand"),
                "MAKEWAND_PROJECT_ROOT": str(proj),
            }
            with patch.dict(os.environ, env, clear=False):
                for k in ("MAKEWAND_TASK_ID", "MAKEWAND_MAX_MODEL_CALLS", "MAKEWAND_CALL_BUDGET_FILE", "MAKEWAND_LAYERED_BUDGET"):
                    os.environ.pop(k, None)

                calls = []

                def cb(remaining):
                    calls.append(remaining)
                    execution_runtime.mark_provider_invocation()
                    return True, "ok", None

                req = ExecutionRequest(task_id="t1", stage="direct", engine="codex", timeout_ms=60000, cwd=str(proj))
                res = execution_runtime.execute(req, cb)
                self.assertEqual(res.status, "PASSED", res.error)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(len(calls), 1)
                self.assertTrue(Path(layered_budget.default_path()).exists())

    def test_adhoc_execute_without_task_id_assigns_distinct_ids_and_preserves_env_task_id(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_policy(home, global_max=2)
            proj = home / "proj"
            proj.mkdir()
            env = {
                "HOME": str(home),
                "MAKEWAND_CONFIG_DIR": str(home / ".config" / "makewand"),
                "MAKEWAND_PROJECT_ROOT": str(proj),
                "MAKEWAND_LEASE_WAIT_SECONDS": "0",
            }
            with patch.dict(os.environ, env, clear=False):
                for k in ("MAKEWAND_TASK_ID", "MAKEWAND_MAX_MODEL_CALLS", "MAKEWAND_CALL_BUDGET_FILE", "MAKEWAND_LAYERED_BUDGET"):
                    os.environ.pop(k, None)

                def cb(remaining):
                    execution_runtime.mark_provider_invocation()
                    return True, "ok", None

                r1 = execution_runtime.execute(ExecutionRequest(task_id="legacy-task", stage="direct", engine="codex", timeout_ms=60000, cwd=str(proj)), cb)
                r2 = execution_runtime.execute(ExecutionRequest(task_id="legacy-task", stage="direct", engine="agy", timeout_ms=60000, cwd=str(proj)), cb)
                self.assertEqual(r1.status, "PASSED", r1.error)
                self.assertEqual(r2.status, "PASSED", r2.error)

                import json
                data = json.loads(Path(layered_budget.default_path()).read_text(encoding="utf-8"))
                task_ids = [a["task_id"] for a in data["attempts"]]
                self.assertEqual(len(task_ids), 2)
                self.assertNotEqual(task_ids[0], task_ids[1])
                self.assertTrue(all(tid.startswith("adhoc-") for tid in task_ids))

                # Inherited MAKEWAND_TASK_ID must not be overridden when task_id is None
                with patch.dict(os.environ, {"MAKEWAND_TASK_ID": "inherited-req"}, clear=False):
                    a_inh = call_budget.reserve("codex", "fast", task_id=None, budget_file=layered_budget.default_path(), _auto_layered=True)
                    call_budget.complete(a_inh, True, 0.1, budget_file=layered_budget.default_path())
                data2 = json.loads(Path(layered_budget.default_path()).read_text(encoding="utf-8"))
                self.assertEqual(data2["attempts"][-1]["scopes"][0], ["tasks", "inherited-req"])

    def test_corrupted_policy_returns_internal_error_not_exception(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / ".config" / "makewand"
            cfg.mkdir(parents=True, exist_ok=True)
            (cfg / "capacity-policy.json").write_text("{broken", encoding="utf-8")
            proj = home / "proj"
            proj.mkdir()
            env = {
                "HOME": str(home),
                "MAKEWAND_CONFIG_DIR": str(cfg),
                "MAKEWAND_PROJECT_ROOT": str(proj),
            }
            with patch.dict(os.environ, env, clear=False):
                for k in ("MAKEWAND_TASK_ID", "MAKEWAND_MAX_MODEL_CALLS", "MAKEWAND_CALL_BUDGET_FILE", "MAKEWAND_LAYERED_BUDGET"):
                    os.environ.pop(k, None)
                res = execution_runtime.execute(
                    ExecutionRequest(task_id="t1", stage="direct", engine="codex", timeout_ms=60000, cwd=str(proj)),
                    lambda remaining: (True, "ok", None),
                )
                self.assertEqual(res.status, "INTERNAL_ERROR")
                self.assertEqual(res.error_kind, "budget_configuration")
