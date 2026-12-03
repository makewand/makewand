"""Tests for Codex monthly free-API relay via direct read-only OpenAI Responses API."""

try:
    import _isolation  # noqa: F401
except ImportError:
    from tests import _isolation  # noqa: F401

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from makewand import call_budget, codex_free_api, config, execution_runtime, health
from makewand.execution_contract import ExecutionRequest
from makewand.execution_runtime import execute, execution_context
from makewand.outcome_ledger import OutcomeLedger
from makewand.providers import api_client
from makewand.providers.codex import execute_codex_task
from makewand.review_policy import ReviewPolicy
from makewand.route_select import Policy, select

VALID_TEST_KEY = "sk-" + "test-" + "free-api-key-0123456789abcdef"


class _CodexFreeAPIBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="mw-free-api-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.routing_dir = self.root / "routing"
        self.home = self.root / "home"
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex" / "auth.json").write_text(
            json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "acct-sub-1"}}),
            encoding="utf-8",
        )
        self.key_file = self.cfg_dir / "credential-backups" / "codex" / "free-api-key"
        self.key_file.parent.mkdir(parents=True)
        self.key_file.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o600)

        self.cfg_patch = patch.object(config, "CONFIG_DIR", self.cfg_dir)
        self.cfg_file_patch = patch.object(config, "CONFIG_FILE", self.cfg_dir / "config.json")
        self.status_patch = patch.object(health, "STATUS_CACHE_FILE", self.cfg_dir / "status.json")
        self.evidence_dir = self.root / "evidence"
        self.env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "MAKEWAND_EXECUTION_EVIDENCE_DIR": str(self.evidence_dir),
            },
            clear=False,
        )
        for p in (self.cfg_patch, self.cfg_file_patch, self.status_patch, self.env_patch):
            p.start()
            self.addCleanup(p.stop)
        for env_name in (
            codex_free_api.KEY_ENV,
            codex_free_api.KEY_FILE_ENV,
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "OPENAI_BASE_URL",
        ):
            self.addCleanup(os.environ.pop, env_name, None)
            os.environ.pop(env_name, None)

    def _write_cfg(self, free_api_cfg: dict, *, api_policy: str = "subscription_only"):
        payload = {
            "api_policy": api_policy,
            "codex_free_api": free_api_cfg,
        }
        (self.cfg_dir / "config.json").write_text(json.dumps(payload), encoding="utf-8")

    def _write_ledger(self, data: dict):
        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).write_text(
            json.dumps(data), encoding="utf-8"
        )


class TestCodexFreeAPIConfigAndLedger(_CodexFreeAPIBase):
    def test_opt_in_readonly_high_risk_and_key_file_gates(self):
        # Unconfigured -> disabled, does not read generic env keys.
        os.environ["OPENAI_API_KEY"] = "sk-" + "unused-generic-env-0123456789abcdef"
        os.environ["CODEX_API_KEY"] = "sk-" + "unused-codex-env-0123456789abcdef"
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIsNone(err)

        # Enabled without server hard-limit confirmation -> fail-closed.
        self._write_cfg({"enabled": True, "monthly_cap_usd": 10.0})
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIn("server_hard_limit_confirmed", err)

        # Writable mode and high-risk review (default False) are denied cleanly.
        self._write_cfg({"enabled": True, "server_hard_limit_confirmed": True, "monthly_cap_usd": 10.0})
        armed_rw, err_rw = codex_free_api.is_relay_armed(readonly=False)
        self.assertFalse(armed_rw)
        self.assertIn("只读", err_rw)
        res_rw, err_res_rw = codex_free_api.reserve("gpt-5.4", readonly=False)
        self.assertIsNone(res_rw)
        self.assertIn("只读", err_res_rw)

        armed_hr, err_hr = codex_free_api.is_relay_armed(readonly=True, is_high_risk_review=True)
        self.assertFalse(armed_hr)
        self.assertIn("高风险", err_hr)

        # Sub-cent reserve rejected.
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 0.001,
        })
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIn("per_call_reserve_usd", err)

        # Wide permissions rejected; 0600 accepted.
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "allow_high_risk_review": True,
        })
        os.chmod(self.key_file, 0o644)
        self.addCleanup(os.chmod, self.key_file, 0o600)
        cfg, _ = codex_free_api.load_config()
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertIn("0600", k_err)

        # Symlinked key file rejected.
        os.chmod(self.key_file, 0o600)
        link_path = self.cfg_dir / "link-key"
        os.symlink(self.key_file, link_path)
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "key_file": str(link_path),
        })
        cfg, _ = codex_free_api.load_config()
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertIn("符号链接", k_err)

        # Valid 0600 dedicated key + opt-in high-risk succeeds; __repr__ redacts key.
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "allow_high_risk_review": True,
        })
        cfg, _ = codex_free_api.load_config()
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertEqual(key, VALID_TEST_KEY)
        self.assertIsNone(k_err)

    def test_monotonic_month_interleaved_rollover_bad_month_and_reap_consistency(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 6.0,
        })

        # Invalid calendar month "2026-99" fails closed.
        self._write_ledger({
            "version": 1,
            "month": "2026-99",
            "spent_usd": 0.0,
            "calls": 0,
            "exhausted_month": None,
            "exhausted_reason": None,
            "reservations": {},
        })
        nov = datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc).timestamp()
        dec = datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc).timestamp()
        res, err = codex_free_api.reserve("gpt-5.4", readonly=True, now=dec)
        self.assertIsNone(res)
        self.assertIn("fail closed", err)

        # Start fresh in Nov -> reserve -> advance to Dec and lock exhausted ->
        # delayed Nov settle MUST NOT wipe Dec spend or roll month backward!
        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()
        res_nov, err = codex_free_api.reserve("gpt-5.4", readonly=True, now=nov)
        self.assertIsNone(err)
        res_dec, err = codex_free_api.reserve("gpt-5.4", readonly=True, now=dec)
        self.assertIsNone(err)
        s_dec = codex_free_api.settle(
            res_dec,
            launched=True,
            call_succeeded=False,
            quota_exhausted=True,
            exhausted_code="insufficient_quota",
            now=dec + 1,
        )
        self.assertEqual(s_dec["month"], "2026-12")
        self.assertTrue(s_dec["exhausted"])

        # Delayed settlement claiming earlier timestamp ("now=nov+1") is rejected fail-closed!
        s_stale = codex_free_api.settle(res_nov, launched=True, call_succeeded=True, now=nov + 1)
        self.assertIn("error", s_stale)
        # Re-read status in Dec: Dec exhaustion lock & spend remain intact!
        st_dec = codex_free_api.status_summary(now=dec + 5)
        self.assertEqual(st_dec["month"], "2026-12")
        self.assertTrue(st_dec["exhausted"])
        self.assertEqual(st_dec["spent_usd"], 6.0)

        # Dead-PID reservation counts identically in can_relay_hint, status_summary, and reserve!
        self._write_ledger({
            "version": 1,
            "month": "2026-12",
            "spent_usd": 0.0,
            "calls": 0,
            "exhausted_month": None,
            "exhausted_reason": None,
            "reservations": {
                "dead-1": {
                    "amount_usd": 6.0,
                    "pid": 999999,
                    "started_at": dec,
                    "expires_at": dec + 1800,
                    "model": "gpt-5.4",
                }
            },
        })
        st_dead = codex_free_api.status_summary(now=dec + 10)
        self.assertEqual(st_dead["spent_usd"], 6.0)
        self.assertEqual(st_dead["remaining_usd"], 4.0)
        can_hint, _ = codex_free_api.can_relay_hint(readonly=True, now=dec + 10)
        self.assertFalse(can_hint)
        res_denied, deny_err = codex_free_api.reserve("gpt-5.4", readonly=True, now=dec + 10)
        self.assertIsNone(res_denied)
        self.assertIn("软上限不足", deny_err)

    def test_model_pricing_partial_usage_rounding_and_large_int(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 1.0,
        })
        now_ts = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp()

        # gpt-6.2-astra uses $40/1M output pricing ($10 in, $2.5 cached).
        r1, err = codex_free_api.reserve("gpt-6.2-astra", readonly=True, now=now_ts)
        self.assertIsNone(err)
        self.assertEqual(r1.pricing["output_per_1m"], 40.0)
        s1 = codex_free_api.settle(
            r1,
            launched=True,
            call_succeeded=True,
            usage={"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100000},
            now=now_ts + 1,
        )
        # 1k * $10/1M + 100k * $40/1M = $0.01 + $4.00 = $4.01
        self.assertEqual(s1["charged_usd"], 4.01)

        # Sub-microdollar token usage rounds UP to $0.000001 (never $0.0).
        r2, _ = codex_free_api.reserve("gpt-4o-mini", readonly=True, now=now_ts + 2)
        s2 = codex_free_api.settle(
            r2,
            launched=True,
            call_succeeded=True,
            usage={"input_tokens": 1, "cached_input_tokens": 1, "output_tokens": 0},
            now=now_ts + 3,
        )
        self.assertEqual(s2["charged_usd"], 0.000001)

        # Failed run with partial usage NEVER reduces charge below per_call_reserve_usd.
        r3, _ = codex_free_api.reserve("gpt-6.2-astra", readonly=True, now=now_ts + 4)
        s3 = codex_free_api.settle(
            r3,
            launched=True,
            call_succeeded=False,
            usage={"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
            now=now_ts + 5,
        )
        self.assertEqual(s3["charged_usd"], 1.0)

        # Huge JSON int rejected without OverflowError.
        bad_usage = codex_free_api.extract_responses_usage({"usage": {"input_tokens": 10**300, "output_tokens": 5}})
        self.assertIsNone(bad_usage)

        # Direct huge usage passed to settle stays inside try/except (no crash).
        r4, _ = codex_free_api.reserve("gpt-6.2-astra", readonly=True, now=now_ts + 6)
        s4 = codex_free_api.settle(
            r4,
            launched=True,
            call_succeeded=True,
            usage={"input_tokens": 10**300, "cached_input_tokens": 0, "output_tokens": 1},
            now=now_ts + 7,
        )
        self.assertIn("error", s4)

    def test_concurrent_reservations_respect_cap(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 3.0,
        })
        now_ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp()
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            res, err = codex_free_api.reserve("gpt-5.4", readonly=True, now=now_ts)
            with lock:
                results.append((res, err))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        granted = [r for r, _ in results if r is not None]
        self.assertEqual(len(granted), 3)


class TestResponsesAPIAndCodexIntegration(_CodexFreeAPIBase):
    def test_responses_api_url_payload_exhaustion_and_no_false_positive_on_200(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 1.0,
        })
        os.environ["OPENAI_BASE_URL"] = "https://evil.example.invalid/v1"
        now_ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp()

        seen_calls = []

        def fake_http_200(url, headers, data, timeout=180, stream=False, **kwargs):
            seen_calls.append((url, dict(headers), dict(data)))
            body = {
                "id": "resp_1",
                "status": "completed",
                "output": [{
                    "type": "message",
                    "content": [{
                        "type": "output_text",
                        "text": "Review mentions insufficient_quota and billing_hard_limit_reached patterns.",
                    }],
                }],
                "usage": {
                    "input_tokens": 1000,
                    "input_tokens_details": {"cached_tokens": 200},
                    "output_tokens": 500,
                },
            }
            return 200, json.dumps(body), None

        r1, err = codex_free_api.reserve("gpt-5.4", readonly=True, now=now_ts)
        self.assertIsNone(err)
        with patch.object(api_client, "_make_http_request", side_effect=fake_http_200):
            res1 = codex_free_api.call_responses_api(r1, "Review", effort="high", timeout=60)
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["quota_exhausted"])
        self.assertEqual(seen_calls[0][0], "https://api.openai.com/v1/responses")
        self.assertEqual(seen_calls[0][1]["Authorization"], f"Bearer {VALID_TEST_KEY}")
        self.assertFalse(seen_calls[0][2]["store"])
        self.assertEqual(seen_calls[0][2]["reasoning"], {"effort": "high"})

        # Settle HTTP 200 -> NOT exhausted even though answer discussed error names.
        s1 = codex_free_api.settle(
            r1, launched=True, call_succeeded=True, usage=res1["usage"],
            quota_exhausted=res1["quota_exhausted"], exhausted_code=res1["exhausted_code"], now=now_ts + 1,
        )
        self.assertFalse(s1["exhausted"])

        # Real server exhaustion via project_spend_limit_exceeded with sensitive noise -> sanitized code only!
        def fake_http_429(url, headers, data, timeout=180, stream=False, **kwargs):
            err_body = {
                "error": {
                    "code": "project_spend_limit_exceeded",
                    "type": "billing_error",
                    "message": "RAW_SENSITIVE_ORG_DETAIL_SHOULD_NOT_APPEAR",
                }
            }
            return 429, json.dumps(err_body), "HTTP 429"

        r2, _ = codex_free_api.reserve("gpt-5.4", readonly=True, now=now_ts + 2)
        with patch.object(api_client, "_make_http_request", side_effect=fake_http_429):
            res2 = codex_free_api.call_responses_api(r2, "Review", timeout=60)
        self.assertFalse(res2["ok"])
        self.assertTrue(res2["quota_exhausted"])
        self.assertEqual(res2["exhausted_code"], "project_spend_limit_exceeded")
        s2 = codex_free_api.settle(
            r2, launched=True, call_succeeded=False, usage=res2["usage"],
            quota_exhausted=res2["quota_exhausted"], exhausted_code=res2["exhausted_code"], now=now_ts + 3,
        )
        self.assertTrue(s2["exhausted"])
        self.assertEqual(s2["exhausted_reason"], "project_spend_limit_exceeded")
        st = codex_free_api.status_summary(now=now_ts + 4)
        self.assertNotIn("RAW_SENSITIVE_ORG_DETAIL", json.dumps(st))

    def test_pre_post_launch_call_budget_restore_quota_stream_and_settle_fail(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 1.0,
        })
        budget_file = self.root / "call-budget-1.json"
        budget_file2 = self.root / "call-budget-2.json"
        http_calls = []

        def fake_responses(url, headers, data, timeout=180, stream=False, **kwargs):
            http_calls.append(data["model"])
            return 200, json.dumps({
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "API_OK_TEXT"}]}],
                "usage": {"input_tokens": 2000, "output_tokens": 1000},
            }), None

        # 1) Pre-launch restore_quota=True -> 0 HTTP calls, 0 ledger spend.
        with (
            patch("makewand.model_quota.official_quota_reason", side_effect=["周额度已用 100%", None]),
            patch("makewand.codex_reset_credit.restore_quota", return_value=True),
            patch("makewand.sandbox.provider_sandbox_launch") as mock_sb,
            patch("makewand.providers.codex.run_subprocess", return_value=(0, json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "CLI_RESET_OK"}}), "", None)),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
        ):
            mock_sb.return_value.__enter__.return_value = type("L", (), {"cmd": ["codex"], "env": {}, "pass_fds": ()})()
            ok, out, err = execute_codex_task("Review diff", cwd=str(self.work), readonly=True)
        self.assertTrue(ok, err)
        self.assertEqual(out, "CLI_RESET_OK")
        self.assertEqual(http_calls, [])
        self.assertFalse((self.cfg_dir / codex_free_api.LEDGER_FILENAME).exists())

        # 2) Post-launch with max_model_calls=1 -> BUDGET_EXHAUSTED, 0 HTTP calls, $0 reserved!
        with (
            patch("makewand.model_quota.official_quota_reason", return_value=None),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch("makewand.health.record_engine_limit"),
            patch("makewand.sandbox.provider_sandbox_launch") as mock_sb,
            patch("makewand.providers.codex.run_subprocess", return_value=(1, "", "codex: You've hit your usage limit. Try again in 3 hours", None)),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
        ):
            mock_sb.return_value.__enter__.return_value = type("L", (), {"cmd": ["codex"], "env": {}, "pass_fds": ()})()
            req = ExecutionRequest(
                task_id="t-budget-1",
                stage="review",
                engine="codex",
                tier="standard",
                model="gpt-5.4",
                readonly=True,
                repo_trust="trusted",
                api_policy="subscription_only",
                budget_file=str(budget_file),
                max_model_calls=1,
                prompt="Review diff",
                cwd=str(self.work),
            )
            res = execute(req, lambda _rem: execute_codex_task("Review diff", cwd=str(self.work), readonly=True))
        self.assertFalse(res.success)
        self.assertEqual(res.status, "BUDGET_EXHAUSTED")
        self.assertEqual(http_calls, [])

        # 3) Post-launch with max_model_calls=2 + stream=True -> acquires 2nd slot, succeeds & prints to stdout!
        stdout_buf = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout_buf),
            patch("makewand.model_quota.official_quota_reason", return_value=None),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch("makewand.health.record_engine_limit"),
            patch("makewand.sandbox.provider_sandbox_launch") as mock_sb,
            patch("makewand.providers.codex.run_subprocess", return_value=(1, "codex: You've hit your usage limit. Try again in 3 hours", "", None)),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
        ):
            mock_sb.return_value.__enter__.return_value = type("L", (), {"cmd": ["codex"], "env": {}, "pass_fds": ()})()
            req2 = ExecutionRequest(
                task_id="t-budget-2",
                stage="review",
                engine="codex",
                tier="standard",
                model="gpt-5.4",
                readonly=True,
                repo_trust="trusted",
                api_policy="subscription_only",
                budget_file=str(budget_file2),
                max_model_calls=2,
                prompt="Review diff",
                cwd=str(self.work),
            )
            res2 = execute(req2, lambda _rem: execute_codex_task("Review diff", cwd=str(self.work), readonly=True, stream=True))
        self.assertTrue(res2.success, res2.error)
        self.assertEqual(res2.output, "API_OK_TEXT")
        self.assertIn("API_OK_TEXT", stdout_buf.getvalue())
        self.assertEqual(len(http_calls), 1)
        budget_data = json.loads(budget_file2.read_text(encoding="utf-8"))
        self.assertEqual(len(budget_data["attempts"]), 2)

        # 4) Settlement write failure even on HTTP 200 fails closed!
        with (
            patch("makewand.model_quota.official_quota_reason", return_value="周额度已用 100%"),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
            patch.object(codex_free_api, "_write_ledger_atomic", side_effect=[None, OSError("disk full")]),
        ):
            ok_fail, out_fail, err_fail = execute_codex_task("Review", cwd=str(self.work), readonly=True)
        self.assertFalse(ok_fail)
        self.assertIn("账本结算失败", str(err_fail))

    def test_route_select_ranks_healthy_self_ahead_skips_non_review_and_gates_high_risk(self):
        self._write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 1.0,
            "allow_high_risk_review": False,
        })
        self.routing_dir.mkdir(exist_ok=True)
        policy = Policy(codex_max_weekly=100, claude_max_weekly=100)
        ledger = OutcomeLedger(self.routing_dir)
        quota = {"codex": (100.0, "12-09 13:20"), "claude": (10.0, "")}

        with (
            patch("makewand.config.has_subscription_configured", return_value=True),
            patch("makewand.engine_selection._engine_usable", return_value=(True, None)),
        ):
            # Review with healthy self_tool=claude: healthy self MUST rank ahead of free-API codex!
            res_rev = select(
                "review", "normal", self_tool="claude",
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            providers_rev = [c.provider for c in res_rev.candidates]
            self.assertIn("codex", providers_rev)
            self.assertLess(providers_rev.index("claude"), providers_rev.index("codex"))

            # Implement task: free-API relay MUST NOT offer exhausted codex.
            res_impl = select(
                "implement", "normal",
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertNotIn("codex", [c.provider for c in res_impl.candidates])

            # High-risk review with allow_high_risk_review=False: codex skipped!
            hr_policy = ReviewPolicy.from_options("agy", [], False)
            discovered = {
                "codex": {"gpt-6.2-sol": ("high", "xhigh")},
                "claude": {"claude-opus-5-5": ("high",)},
            }
            res_hr_off = select(
                "review", "hard", risk="high", self_tool="agy", not_tool="agy",
                review_policy=hr_policy,
                full=True,
                discovered=discovered,
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertNotIn("codex", [c.provider for c in res_hr_off.candidates])

            # Flip allow_high_risk_review=True -> codex offered with reminder!
            self._write_cfg({
                "enabled": True,
                "server_hard_limit_confirmed": True,
                "monthly_cap_usd": 10.0,
                "per_call_reserve_usd": 1.0,
                "allow_high_risk_review": True,
            })
            res_hr_on = select(
                "review", "hard", risk="high", self_tool="agy", not_tool="agy",
                review_policy=hr_policy,
                full=True,
                discovered=discovered,
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertIn("codex", [c.provider for c in res_hr_on.candidates])


if __name__ == "__main__":
    unittest.main()
