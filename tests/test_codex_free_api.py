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
from makewand.execution_runtime import execute
from makewand.outcome_ledger import OutcomeLedger
from makewand.providers import api_client
from makewand.providers.base import ProcessExecutionError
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
        self.key_file = self.home / ".config" / "makewand" / "credential-backups" / "codex" / "free-api-key"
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
            "MAKEWAND_CODEX_FREE_API_KEY",
            "MAKEWAND_CODEX_FREE_API_KEY_FILE",
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "OPENAI_BASE_URL",
        ):
            self.addCleanup(os.environ.pop, env_name, None)
            os.environ.pop(env_name, None)

    def _base_cfg(self, **overrides):
        cfg = {
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "zero_paid_balance_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 2.0,
        }
        cfg.update(overrides)
        return cfg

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
    def test_opt_in_billing_attestation_pinned_key_dir_and_readonly_only(self):
        # Unconfigured -> disabled, ignores generic or old env vars.
        os.environ["OPENAI_API_KEY"] = "sk-" + "unused-generic-env-0123456789abcdef"
        os.environ["CODEX_API_KEY"] = "sk-" + "unused-codex-env-0123456789abcdef"
        os.environ["MAKEWAND_CODEX_FREE_API_KEY"] = "sk-" + "unused-relay-env-0123456789abcdef"
        os.environ["MAKEWAND_CODEX_FREE_API_KEY_FILE"] = str(self.work / "leaked-key")
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIsNone(err)

        # Missing server_hard_limit_confirmed -> fail closed.
        self._write_cfg({"enabled": True, "zero_paid_balance_confirmed": True, "monthly_cap_usd": 10.0})
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIn("server_hard_limit_confirmed", err)

        # Missing zero_paid_balance_confirmed -> fail closed.
        self._write_cfg({"enabled": True, "server_hard_limit_confirmed": True, "monthly_cap_usd": 10.0})
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIn("zero_paid_balance_confirmed", err)

        # Custom key_file override rejected to preserve sandbox backup masking guarantee.
        self._write_cfg(self._base_cfg(key_file=str(self.work / "workspace-key")))
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIn("key_file", err)

        # Writable mode and default high-risk review are denied.
        self._write_cfg(self._base_cfg())
        armed_rw, err_rw = codex_free_api.is_relay_armed(readonly=False)
        self.assertFalse(armed_rw)
        self.assertIn("只读", err_rw)
        res_rw, err_res_rw = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=False)
        self.assertIsNone(res_rw)
        self.assertIn("只读", err_res_rw)

        armed_hr, err_hr = codex_free_api.is_relay_armed(readonly=True, is_high_risk_review=True)
        self.assertFalse(armed_hr)
        self.assertIn("高风险", err_hr)

        # Wide permissions rejected; symlinked leaf and symlinked parent dir rejected.
        os.chmod(self.key_file, 0o644)
        self.addCleanup(os.chmod, self.key_file, 0o600)
        cfg, _ = codex_free_api.load_config()
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertIn("0600", k_err)

        os.chmod(self.key_file, 0o600)
        real_copy = self.root / "real-key"
        real_copy.write_text(VALID_TEST_KEY, encoding="utf-8")
        os.chmod(real_copy, 0o600)
        self.key_file.unlink()
        os.symlink(real_copy, self.key_file)
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertIn("符号链接", k_err)

        # Restore regular 0600 file and test symlinked parent directory `codex`.
        self.key_file.unlink()
        self.key_file.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o600)
        codex_dir = self.key_file.parent
        alt_dir = self.root / "alt-codex-dir"
        alt_dir.mkdir()
        (alt_dir / "free-api-key").write_text(VALID_TEST_KEY, encoding="utf-8")
        os.chmod(alt_dir / "free-api-key", 0o600)
        self.key_file.unlink()
        codex_dir.rmdir()
        os.symlink(alt_dir, codex_dir)
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertIn("符号链接", k_err)

        # Restore clean directory -> loads pinned key and ignores fake env var values.
        codex_dir.unlink()
        codex_dir.mkdir()
        self.key_file.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o600)
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertEqual(key, VALID_TEST_KEY)
        self.assertIsNone(k_err)

        # MAKEWAND_CONFIG_DIR outside default ~/.config/makewand is IGNORED by load_api_key (never reads workspace key).
        decoy_cfg = self.work / "evil-cfg"
        decoy_key = decoy_cfg / "credential-backups" / "codex" / "free-api-key"
        decoy_key.parent.mkdir(parents=True)
        decoy_key.write_text("sk-" + "decoy-workspace-key-0123456789abcdef", encoding="utf-8")
        os.chmod(decoy_key, 0o600)
        with patch.object(config, "CONFIG_DIR", decoy_cfg), patch.dict(os.environ, {"MAKEWAND_CONFIG_DIR": str(decoy_cfg)}, clear=False):
            key, k_err = codex_free_api.load_api_key(cfg)
        self.assertEqual(key, VALID_TEST_KEY)
        self.assertIsNone(k_err)

        # Symlinked ~/.config/makewand directory itself is refused via O_NOFOLLOW.
        mw_dir = self.home / ".config" / "makewand"
        alt_mw = self.root / "alt-mw"
        (alt_mw / "credential-backups" / "codex").mkdir(parents=True)
        (alt_mw / "credential-backups" / "codex" / "free-api-key").write_text(VALID_TEST_KEY, encoding="utf-8")
        os.chmod(alt_mw / "credential-backups" / "codex" / "free-api-key", 0o600)
        self.key_file.unlink()
        self.key_file.parent.rmdir()
        (mw_dir / "credential-backups").rmdir()
        mw_dir.rmdir()
        os.symlink(alt_mw, mw_dir)
        key, k_err = codex_free_api.load_api_key(cfg)
        self.assertIsNone(key)
        self.assertTrue("符号链接" in k_err or "不是目录" in k_err)
        mw_dir.unlink()
        self.key_file.parent.mkdir(parents=True)
        self.key_file.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o600)

        # Huge finite per_call_reserve_usd=1e308 returns clean error (no OverflowError).
        self._write_cfg(self._base_cfg(per_call_reserve_usd=1e308))
        cfg_huge, err_huge = codex_free_api.load_config()
        self.assertIsNone(cfg_huge)
        self.assertIn("per_call_reserve_usd", err_huge)
        armed_huge, _ = codex_free_api.is_relay_armed(readonly=True)
        self.assertFalse(armed_huge)

        # monthly_cap_usd=0.0100046 floors down to 0.010004 (never rounds up to 0.010005),
        # and per_call_reserve_usd=0.0100044 (<= cap_raw) also floors cleanly to 0.010004 without false refusal.
        self._write_cfg(self._base_cfg(monthly_cap_usd=0.0100046, per_call_reserve_usd=0.0100044))
        cfg_floor, err_floor = codex_free_api.load_config()
        self.assertIsNone(err_floor)
        self.assertEqual(cfg_floor.monthly_cap_usd, 0.010004)
        self.assertEqual(cfg_floor.per_call_reserve_usd, 0.010004)

        self._write_cfg(self._base_cfg(monthly_cap_usd=0.0100046, per_call_reserve_usd=0.0100049))
        cfg_over, err_over = codex_free_api.load_config()
        self.assertIsNone(cfg_over)
        self.assertIn("per_call_reserve_usd", err_over)

    def test_monotonic_month_late_exhaustion_isolation_and_reap_consistency(self):
        self._write_cfg(self._base_cfg(monthly_cap_usd=10.0, per_call_reserve_usd=2.0))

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
        res, err = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=True, now=dec)
        self.assertIsNone(res)
        self.assertIn("fail closed", err)

        # Start in Nov -> roll into Dec -> Nov exhaustion settling after Dec rollover
        # MUST NOT lock Dec!
        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()
        res_nov, err = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=True, now=nov)
        self.assertIsNone(err)
        res_dec, err = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=True, now=dec)
        self.assertIsNone(err)
        s_dec_ok = codex_free_api.settle(
            res_dec, launched=True, call_succeeded=True,
            usage={"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50},
            now=dec + 1,
        )
        self.assertFalse(s_dec_ok["exhausted"])

        # Delayed Nov response reports quota_exhausted in Dec -> Dec must remain UNLOCKED!
        s_nov_late = codex_free_api.settle(
            res_nov,
            launched=True,
            call_succeeded=False,
            quota_exhausted=True,
            exhausted_code="insufficient_quota",
            now=dec + 2,
        )
        self.assertTrue(s_nov_late["ok"])
        self.assertEqual(s_nov_late["month"], "2026-12")
        self.assertFalse(s_nov_late["exhausted"])
        st_dec = codex_free_api.status_summary(now=dec + 3)
        self.assertFalse(st_dec["exhausted"])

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
                    "amount_usd": 9.998,
                    "pid": 999999,
                    "started_at": dec,
                    "expires_at": dec + 1800,
                    "model": "gpt-6.2-astra",
                }
            },
        })
        st_dead = codex_free_api.status_summary(now=dec + 10)
        self.assertEqual(st_dead["spent_usd"], 9.998)
        self.assertAlmostEqual(st_dead["remaining_usd"], 0.002, places=6)
        can_hint, _ = codex_free_api.can_relay_hint(readonly=True, now=dec + 10)
        self.assertFalse(can_hint)
        res_denied, deny_err = codex_free_api.reserve("gpt-6.2-astra", prompt="hi", readonly=True, now=dec + 10)
        self.assertIsNone(res_denied)
        self.assertIn("软上限", deny_err)

    def test_worst_case_reserve_dynamic_clamp_pricing_and_empty_exc_settle(self):
        # 1) Remaining budget $0.01 + large prompt on gpt-6.2-astra -> refused cleanly (cannot afford min output).
        self._write_cfg(self._base_cfg(monthly_cap_usd=0.01, per_call_reserve_usd=0.01))
        now_ts = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp()
        r_too_big, deny_err = codex_free_api.reserve("gpt-6.2-astra", prompt="X" * 1000, readonly=True, now=now_ts)
        self.assertIsNone(r_too_big)
        self.assertIn("软上限", deny_err)

        # 2) Remaining budget $0.10 on gpt-6.2-astra dynamically clamps max_output_tokens so worst_case <= $0.10!
        self._write_cfg(self._base_cfg(monthly_cap_usd=0.10, per_call_reserve_usd=0.10))
        r_clamped, err = codex_free_api.reserve("gpt-6.2-astra", prompt="Review", readonly=True, now=now_ts)
        self.assertIsNone(err)
        self.assertLess(r_clamped.max_output_tokens, 16384)
        self.assertGreaterEqual(r_clamped.max_output_tokens, codex_free_api.MIN_OUTPUT_TOKENS)
        self.assertLessEqual(r_clamped.amount_usd, 0.10)
        codex_free_api.settle(r_clamped, launched=False, now=now_ts + 1)

        # 2b) Pricing override with cached_input_per_1m > input_per_1m: reserve covers 100% cache-hit settle!
        self._write_cfg(self._base_cfg(
            monthly_cap_usd=0.01,
            per_call_reserve_usd=0.01,
            pricing={"input_per_1m": 5.0, "cached_input_per_1m": 10.0, "output_per_1m": 20.0},
        ))
        r_cached_ov, err_cov = codex_free_api.reserve("gpt-5.4", prompt="Review", readonly=True, now=now_ts + 1)
        self.assertIsNone(err_cov)
        s_cached_ov = codex_free_api.settle(
            r_cached_ov,
            launched=True,
            call_succeeded=True,
            usage={
                "input_tokens": len("Review".encode("utf-8")) + codex_free_api.PROMPT_OVERHEAD_TOKENS,
                "cached_input_tokens": len("Review".encode("utf-8")) + codex_free_api.PROMPT_OVERHEAD_TOKENS,
                "output_tokens": r_cached_ov.max_output_tokens,
            },
            now=now_ts + 1.5,
        )
        self.assertLessEqual(s_cached_ov["charged_usd"], r_cached_ov.amount_usd)
        self.assertLessEqual(s_cached_ov["charged_usd"], 0.01)
        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()

        # 3) gpt-5.5 uses $30/1M output pricing; sub-microdollar rounds UP; failed keeps reserve.
        self._write_cfg(self._base_cfg(monthly_cap_usd=10.0, per_call_reserve_usd=2.0))
        r_55, err = codex_free_api.reserve("gpt-5.5", prompt="Review", readonly=True, now=now_ts + 2)
        self.assertIsNone(err)
        self.assertEqual(r_55.pricing["output_per_1m"], 30.0)
        s_55 = codex_free_api.settle(
            r_55,
            launched=True,
            call_succeeded=True,
            usage={"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 10000},
            now=now_ts + 3,
        )
        # 1k * $5/1M ($0.005) + 10k * $30/1M ($0.30) = $0.305
        self.assertEqual(s_55["charged_usd"], 0.305)

        r_mini, _ = codex_free_api.reserve("gpt-4o-mini", prompt="hi", readonly=True, now=now_ts + 4)
        s_mini = codex_free_api.settle(
            r_mini, launched=True, call_succeeded=True,
            usage={"input_tokens": 1, "cached_input_tokens": 1, "output_tokens": 0},
            now=now_ts + 5,
        )
        self.assertEqual(s_mini["charged_usd"], 0.000001)

        r_fail, _ = codex_free_api.reserve("gpt-6.2-astra", prompt="Review", readonly=True, now=now_ts + 6)
        s_fail = codex_free_api.settle(
            r_fail, launched=True, call_succeeded=False,
            usage={"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5},
            now=now_ts + 7,
        )
        self.assertEqual(s_fail["charged_usd"], r_fail.amount_usd)

        # 4) Empty-string exception in settle returns ok=False and non-empty error=MemoryError.
        r_mem, _ = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=True, now=now_ts + 8)
        with patch.object(codex_free_api, "_write_ledger_atomic", side_effect=MemoryError()):
            s_mem = codex_free_api.settle(r_mem, launched=True, call_succeeded=True, now=now_ts + 9)
        self.assertFalse(s_mem["ok"])
        self.assertEqual(s_mem["error"], "MemoryError")

    def test_concurrent_reservations_respect_cap(self):
        # per_call_reserve_usd=$2, cap=$5.0 -> with worst-case cost ~ $0.658 on gpt-5.4/16384 or $2?
        # Set monthly_cap_usd=$5.0 and per_call_reserve_usd=$2.0 with max_output_tokens=64000 ($1.28 out + in)
        self._write_cfg(self._base_cfg(monthly_cap_usd=5.0, per_call_reserve_usd=2.0, max_output_tokens=80000))
        now_ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp()
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            res, err = codex_free_api.reserve("gpt-5.4", prompt="hi", readonly=True, now=now_ts)
            with lock:
                results.append((res, err))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        granted = [r for r, _ in results if r is not None]
        self.assertGreaterEqual(len(granted), 2)
        self.assertLessEqual(sum(r.amount_usd for r in granted), 5.0 + 1e-6)


class TestResponsesAPIAndCodexIntegration(_CodexFreeAPIBase):
    def test_responses_api_url_payload_incomplete_200_and_official_limit_codes(self):
        self._write_cfg(self._base_cfg(monthly_cap_usd=10.0, per_call_reserve_usd=2.0, allow_high_risk_review=True))
        os.environ["OPENAI_BASE_URL"] = "https://evil.example.invalid/v1"
        now_ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp()

        seen_calls = []

        def fake_http_incomplete(url, headers, data, timeout=180, stream=False, **kwargs):
            seen_calls.append((url, dict(headers), dict(data)))
            # HTTP 200 status=incomplete discussing insufficient_quota in model text MUST NOT lock month!
            body = {
                "id": "resp_inc",
                "status": "incomplete",
                "output": [{
                    "type": "message",
                    "content": [{
                        "type": "output_text",
                        "text": "Partial text mentions insufficient_quota and credit_balance_exhausted.",
                    }],
                }],
                "usage": {"input_tokens": 500, "output_tokens": 100},
            }
            return 200, json.dumps(body), None

        r1, err = codex_free_api.reserve("gpt-6.2-sol", prompt="Review", effort="max", readonly=True, is_high_risk_review=True, now=now_ts)
        self.assertIsNone(err)
        with patch.object(api_client, "_make_http_request", side_effect=fake_http_incomplete):
            res1 = codex_free_api.call_responses_api(r1, "Review", effort="max", timeout=60)
        self.assertFalse(res1["ok"])
        self.assertFalse(res1["quota_exhausted"])
        self.assertEqual(seen_calls[0][0], "https://api.openai.com/v1/responses")
        self.assertEqual(seen_calls[0][2]["reasoning"], {"effort": "max"})

        # Settle incomplete -> does NOT lock month.
        s1 = codex_free_api.settle(
            r1, launched=True, call_succeeded=False, usage=res1["usage"],
            quota_exhausted=res1["quota_exhausted"], exhausted_code=res1["exhausted_code"], now=now_ts + 1,
        )
        self.assertFalse(s1["exhausted"])

        # HTTP 502 parsed JSON with error=null and err_text containing quota words MUST NOT lock month!
        def fake_502(url, headers, data, timeout=180, stream=False, **kwargs):
            raw_502 = json.dumps({"error": None, "meta": "mentions insufficient_quota only as prose"})
            return 502, raw_502, ProcessExecutionError(
                f"HTTP Error 502: Bad Gateway - {raw_502[:200]}", "FAILED"
            )

        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()
        r502, _ = codex_free_api.reserve("gpt-5.4", prompt="Review", readonly=True, now=now_ts + 5)
        with patch.object(api_client, "_make_http_request", side_effect=fake_502):
            res502 = codex_free_api.call_responses_api(r502, "Review", timeout=60)
        self.assertFalse(res502["ok"])
        self.assertFalse(res502["quota_exhausted"])
        self.assertIsNone(res502["exhausted_code"])

        # Direct call with resp_json omitted + raw_body='{"error":null}' + err_text containing quota phrase -> False!
        direct_ex, direct_code = codex_free_api.detect_api_quota_exhausted(
            http_code=502, raw_body='{"error":null}', err_text="HTTP 502: insufficient_quota"
        )
        self.assertFalse(direct_ex)
        self.assertIsNone(direct_code)

        # Plain-text raw_body quota phrase is preserved even when err_text is JSON with error=null.
        plain_ex, plain_code = codex_free_api.detect_api_quota_exhausted(
            http_code=429, raw_body="insufficient_quota", err_text='{"error":null}'
        )
        self.assertTrue(plain_ex)
        self.assertEqual(plain_code, "insufficient_quota")

        # Cross-month quota_exhausted settles in new month -> execute_codex_task does NOT say "本月停用自动接力".
        (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()
        with (
            patch("makewand.model_quota.official_quota_reason", return_value="周额度已用 100%"),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch("makewand.codex_free_api._current_utc_month", side_effect=["2026-11", "2026-12"]),
            patch.object(api_client, "_make_http_request", return_value=(429, json.dumps({"error": {"code": "insufficient_quota"}}), "HTTP 429")),
        ):
            ok_cm, _, err_cm = execute_codex_task("Review", cwd=str(self.work), readonly=True)
        self.assertFalse(ok_cm)
        self.assertNotIn("本月停用自动接力", str(err_cm))
        self.assertIn("新月未锁定", str(err_cm))

        # Official spend-limit codes lock month cleanly without leaking raw text.
        for idx, code_str in enumerate(
            ("organization_spend_limit_exceeded", "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded")
        ):
            def fake_429(url, headers, data, timeout=180, stream=False, _code=code_str, **kwargs):
                return 429, json.dumps({
                    "error": {
                        "code": _code,
                        "type": "billing_error",
                        "message": "SENSITIVE_INTERNAL_DETAIL_NO_PRINT",
                    }
                }), "HTTP 429"

            (self.cfg_dir / codex_free_api.LEDGER_FILENAME).unlink()
            rk, _ = codex_free_api.reserve("gpt-5.4", prompt="Review", readonly=True, now=now_ts + 10 + idx)
            with patch.object(api_client, "_make_http_request", side_effect=fake_429):
                resk = codex_free_api.call_responses_api(rk, "Review", timeout=60)
            self.assertFalse(resk["ok"])
            self.assertTrue(resk["quota_exhausted"])
            self.assertEqual(resk["exhausted_code"], code_str)
            sk = codex_free_api.settle(
                rk, launched=True, call_succeeded=False, usage=resk["usage"],
                quota_exhausted=resk["quota_exhausted"], exhausted_code=resk["exhausted_code"], now=now_ts + 20 + idx,
            )
            self.assertTrue(sk["exhausted"])
            self.assertEqual(sk["exhausted_reason"], code_str)
            self.assertNotIn("SENSITIVE_INTERNAL_DETAIL", json.dumps(sk))

    def test_pre_post_launch_call_budget_unknown_effort_stream_and_empty_exc(self):
        self._write_cfg(self._base_cfg(monthly_cap_usd=10.0, per_call_reserve_usd=2.0, allow_high_risk_review=True))
        budget_file = self.root / "call-budget-1.json"
        budget_file2 = self.root / "call-budget-2.json"
        budget_file3 = self.root / "call-budget-3.json"
        http_calls = []

        def fake_responses(url, headers, data, timeout=180, stream=False, **kwargs):
            http_calls.append((data["model"], data.get("reasoning"), data.get("max_output_tokens")))
            return 200, json.dumps({
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "API_OK_TEXT"}]}],
                "usage": {"input_tokens": 2000, "output_tokens": 1000},
            }), None

        # 1) Unsupported effort "ultra" in high-risk review refuses cleanly before launch (not silently downgraded).
        with (
            patch("makewand.model_quota.official_quota_reason", return_value="周额度已用 100%"),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch.object(execution_runtime, "current_context", return_value={"review_dispatch": ("codex", "gpt-6.2-sol", "ultra")}),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
        ):
            ok_u, _, err_u = execute_codex_task("Review", cwd=str(self.work), model="gpt-6.2-sol", effort="ultra", readonly=True)
        self.assertFalse(ok_u)
        self.assertIn("拒绝降档", str(err_u))
        self.assertEqual(http_calls, [])

        # 2) Pre-launch restore_quota=True -> 0 HTTP calls, 0 ledger spend.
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

        # 3) Post-launch with max_model_calls=1 -> BUDGET_EXHAUSTED, 0 HTTP calls!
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
                task_id="t-budget-1", stage="review", engine="codex", tier="standard",
                model="gpt-5.4", readonly=True, repo_trust="trusted", api_policy="subscription_only",
                budget_file=str(budget_file), max_model_calls=1, prompt="Review diff", cwd=str(self.work),
            )
            res = execute(req, lambda _rem: execute_codex_task("Review diff", cwd=str(self.work), readonly=True))
        self.assertFalse(res.success)
        self.assertEqual(res.status, "BUDGET_EXHAUSTED")
        self.assertEqual(http_calls, [])

        # 4) Post-launch network UNKNOWN preserves res.status == "UNKNOWN" and outcome_known is False!
        def fake_net_err(url, headers, data, timeout=180, stream=False, **kwargs):
            return -1, "", ProcessExecutionError("Network/URL Error: reset", "UNKNOWN")

        with (
            patch("makewand.model_quota.official_quota_reason", return_value=None),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch("makewand.health.record_engine_limit"),
            patch("makewand.sandbox.provider_sandbox_launch") as mock_sb,
            patch("makewand.providers.codex.run_subprocess", return_value=(1, "", "codex: You've hit your usage limit. Try again in 3 hours", None)),
            patch.object(api_client, "_make_http_request", side_effect=fake_net_err),
        ):
            mock_sb.return_value.__enter__.return_value = type("L", (), {"cmd": ["codex"], "env": {}, "pass_fds": ()})()
            req_unk = ExecutionRequest(
                task_id="t-budget-unk", stage="review", engine="codex", tier="standard",
                model="gpt-5.4", readonly=True, repo_trust="trusted", api_policy="subscription_only",
                budget_file=str(budget_file2), max_model_calls=2, prompt="Review diff", cwd=str(self.work),
            )
            res_unk = execute(req_unk, lambda _rem: execute_codex_task("Review diff", cwd=str(self.work), readonly=True))
        self.assertFalse(res_unk.success)
        self.assertEqual(res_unk.status, "UNKNOWN")
        self.assertFalse(res_unk.outcome_known)

        # 5) Post-launch with max_model_calls=2 + stream=True -> succeeds & prints stdout!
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
                task_id="t-budget-2", stage="review", engine="codex", tier="standard",
                model="gpt-5.4", readonly=True, repo_trust="trusted", api_policy="subscription_only",
                budget_file=str(budget_file3), max_model_calls=2, prompt="Review diff", cwd=str(self.work),
            )
            res2 = execute(req2, lambda _rem: execute_codex_task("Review diff", cwd=str(self.work), readonly=True, stream=True))
        self.assertTrue(res2.success, res2.error)
        self.assertEqual(res2.output, "API_OK_TEXT")
        self.assertIn("API_OK_TEXT", stdout_buf.getvalue())
        self.assertEqual(len(http_calls), 1)

        # 6) Empty-message MemoryError() in settle still fails closed even on HTTP 200!
        with (
            patch("makewand.model_quota.official_quota_reason", return_value="周额度已用 100%"),
            patch("makewand.codex_reset_credit.restore_quota", return_value=False),
            patch.object(api_client, "_make_http_request", side_effect=fake_responses),
            patch.object(codex_free_api, "_write_ledger_atomic", side_effect=[None, MemoryError()]),
        ):
            ok_fail, _, err_fail = execute_codex_task("Review", cwd=str(self.work), readonly=True)
        self.assertFalse(ok_fail)
        self.assertIn("MemoryError", str(err_fail))

    def test_route_select_ranks_healthy_self_ahead_skips_non_review_and_gates_high_risk(self):
        self._write_cfg(self._base_cfg(allow_high_risk_review=False))
        self.routing_dir.mkdir(exist_ok=True)
        policy = Policy(codex_max_weekly=100, claude_max_weekly=100)
        ledger = OutcomeLedger(self.routing_dir)
        quota = {"codex": (100.0, "12-09 13:20"), "claude": (10.0, "")}

        with (
            patch("makewand.config.has_subscription_configured", return_value=True),
            patch("makewand.engine_selection._engine_usable", return_value=(True, None)),
        ):
            res_rev = select(
                "review", "normal", self_tool="claude",
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            providers_rev = [c.provider for c in res_rev.candidates]
            self.assertIn("codex", providers_rev)
            self.assertLess(providers_rev.index("claude"), providers_rev.index("codex"))

            res_impl = select(
                "implement", "normal",
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertNotIn("codex", [c.provider for c in res_impl.candidates])

            hr_policy = ReviewPolicy.from_options("agy", [], False)
            discovered = {
                "codex": {"gpt-6.2-sol": ("high", "xhigh")},
                "claude": {"claude-opus-5-5": ("high",)},
            }
            res_hr_off = select(
                "review", "hard", risk="high", self_tool="agy", not_tool="agy",
                review_policy=hr_policy, full=True, discovered=discovered,
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertNotIn("codex", [c.provider for c in res_hr_off.candidates])

            self._write_cfg(self._base_cfg(allow_high_risk_review=True))
            res_hr_on = select(
                "review", "hard", risk="high", self_tool="agy", not_tool="agy",
                review_policy=hr_policy, full=True, discovered=discovered,
                policy=policy, quota_reader=lambda: quota, ledger=ledger,
                now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            )
            self.assertIn("codex", [c.provider for c in res_hr_on.candidates])


if __name__ == "__main__":
    unittest.main()
