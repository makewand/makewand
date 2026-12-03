"""Tests for Codex monthly free-API relay with hard-limit confirmation, local soft cap, detached sandbox auth, and failover."""

try:
    import _isolation  # noqa: F401
except ImportError:
    from tests import _isolation  # noqa: F401

import contextlib
from contextlib import contextmanager
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from makewand import codex_free_api, config, execution_runtime, health, model_quota
from makewand.execution_runtime import execution_context
from makewand.outcome_ledger import OutcomeLedger
from makewand.providers.codex import execute_codex_task
from makewand.route_select import Policy, select
from makewand.sandbox import ProviderHome, SandboxUnavailableError, provider_sandbox_launch, wrap_bwrap

FAKE_BWRAP = "/usr/bin/bwrap"
VALID_TEST_KEY = "sk-proj-test-free-api-key-0123456789abcdef"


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
        self.home_patch = patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        for p in (self.cfg_patch, self.cfg_file_patch, self.status_patch, self.home_patch):
            p.start()
            self.addCleanup(p.stop)

    def write_cfg(self, free_api_cfg=None, *, api_policy="subscription_only"):
        doc = {"api_policy": api_policy}
        if free_api_cfg is not None:
            doc["codex_free_api"] = free_api_cfg
        (self.cfg_dir / "config.json").write_text(json.dumps(doc), encoding="utf-8")


class TestCodexFreeAPIConfigAndKeys(_CodexFreeAPIBase):
    def test_disabled_by_default_and_requires_hard_limit_confirmation(self):
        self.write_cfg(None)
        cfg, err = codex_free_api.load_config()
        self.assertIsNone(cfg)
        self.assertIsNone(err)

        # enabled=True without server_hard_limit_confirmed=True must fail closed
        self.write_cfg({"enabled": True, "monthly_cap_usd": 45.0})
        cfg2, err2 = codex_free_api.load_config()
        self.assertIsNone(cfg2)
        self.assertIn("server_hard_limit_confirmed", err2)

        # Invalid / bool cap fails closed
        for bad_cap in (0, -5, True, "45", 5000.0):
            self.write_cfg({"enabled": True, "server_hard_limit_confirmed": True, "monthly_cap_usd": bad_cap})
            cfg3, err3 = codex_free_api.load_config()
            self.assertIsNone(cfg3)
            self.assertIsNotNone(err3)

    def test_ignores_generic_openai_api_key_and_enforces_key_file_security(self):
        self.write_cfg({"enabled": True, "server_hard_limit_confirmed": True, "monthly_cap_usd": 45.0})
        # Even if generic OPENAI_API_KEY / CODEX_API_KEY exist, only dedicated key_file / env is read
        self.key_file.unlink()
        with patch.dict(os.environ, {"OPENAI_API_KEY": VALID_TEST_KEY, "CODEX_API_KEY": VALID_TEST_KEY}):
            armed, reason = codex_free_api.is_relay_armed()
            self.assertFalse(armed)
            self.assertIn("未找到", reason)

        # Symlink key file is rejected
        target = self.root / "real-key"
        target.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(target, 0o600)
        os.symlink(target, self.key_file)
        armed_sym, reason_sym = codex_free_api.is_relay_armed()
        self.assertFalse(armed_sym)
        self.assertIn("符号链接", reason_sym)
        self.key_file.unlink()

        # World/group-readable 0644 key file is rejected
        self.key_file.write_text(VALID_TEST_KEY + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o644)
        armed_perm, reason_perm = codex_free_api.is_relay_armed()
        self.assertFalse(armed_perm)
        self.assertIn("0600", reason_perm)

        # Proper 0600 key file works and reservation repr redacts secret
        os.chmod(self.key_file, 0o600)
        res, deny = codex_free_api.reserve("gpt-6.2-sol")
        self.assertIsNotNone(res, deny)
        self.assertNotIn(VALID_TEST_KEY, repr(res))
        codex_free_api.settle(res, launched=False)


class TestCodexFreeAPILedgerConcurrency(_CodexFreeAPIBase):
    def setUp(self):
        super().setUp()
        self.write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 6.0,
        })

    def test_concurrent_reservations_never_exceed_monthly_cap(self):
        # With cap=10.0 and reserve=6.0, only ONE concurrent thread may win.
        results = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            res, deny = codex_free_api.reserve("gpt-6.2-sol", now=1_800_000_000.0)
            results.append((res, deny))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [r for r, _ in results if r is not None]
        losers = [d for r, d in results if r is None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)
        self.assertTrue(all("软上限不足" in msg for msg in losers))

        # Refund unlaunched winner -> full budget available again
        s = codex_free_api.settle(winners[0], launched=False, now=1_800_000_001.0)
        self.assertEqual(s["spent_usd"], 0.0)
        res2, deny2 = codex_free_api.reserve("gpt-6.2-sol", now=1_800_000_002.0)
        self.assertIsNotNone(res2, deny2)

    def test_dead_pid_and_expired_reservations_conservatively_charge_and_corrupt_fails_closed(self):
        ledger_path = self.cfg_dir / codex_free_api.LEDGER_FILENAME
        month = datetime.fromtimestamp(1_800_000_000.0, tz=timezone.utc).strftime("%Y-%m")
        ledger_path.write_text(json.dumps({
            "version": 1,
            "month": month,
            "spent_usd": 5.0,
            "calls": 1,
            "exhausted_month": None,
            "exhausted_reason": None,
            "reservations": {
                "dead-1": {
                    "amount_usd": 6.0,
                    "pid": 99999999,
                    "started_at": 1_799_999_000.0,
                    "expires_at": 1_800_010_000.0,
                    "model": "gpt-6.2-sol",
                }
            },
        }), encoding="utf-8")

        with patch.object(codex_free_api, "_pid_dead", return_value=True):
            res, deny = codex_free_api.reserve("gpt-6.2-sol", now=1_800_000_000.0)
        self.assertIsNone(res)
        self.assertIn("11.00", deny)

        # Corrupt ledger must fail closed instead of resetting spend to $0
        ledger_path.write_text("{corrupt", encoding="utf-8")
        res_bad, deny_bad = codex_free_api.reserve("gpt-6.2-sol", now=1_800_000_000.0)
        self.assertIsNone(res_bad)
        self.assertIn("账本异常", deny_bad)

    def test_usage_extraction_pricing_exhaustion_lock_and_utc_month_rollover(self):
        self.write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 10.0,
            "per_call_reserve_usd": 2.0,
        })
        t_nov = datetime(2026, 11, 30, 23, 50, tzinfo=timezone.utc).timestamp()
        t_dec = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc).timestamp()

        res, deny = codex_free_api.reserve("gpt-6.2-sol", now=t_nov)
        self.assertIsNotNone(res, deny)
        # Multi-turn codex JSON output: 200_000 in (100_000 cached), 50_000 out ->
        # (100k*5 + 100k*1.25 + 50k*20)/1e6 = 0.5 + 0.125 + 1.0 = $1.625
        stdout = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 120_000, "cached_input_tokens": 80_000, "output_tokens": 30_000}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 80_000, "cached_input_tokens": 20_000, "output_tokens": 20_000}}),
        ])
        settled = codex_free_api.settle(res, launched=True, stdout_text=stdout, now=t_nov + 10)
        self.assertAlmostEqual(settled["charged_usd"], 1.625, places=6)
        self.assertAlmostEqual(settled["spent_usd"], 1.625, places=6)
        self.assertFalse(settled["exhausted"])

        # Launched call with missing JSON usage conservatively charges reservation.amount_usd
        res2, _ = codex_free_api.reserve("gpt-6.2-sol", now=t_nov + 20)
        settled2 = codex_free_api.settle(
            res2, launched=True, stdout_text="", stderr_text="ERROR: insufficient_quota", now=t_nov + 25
        )
        self.assertAlmostEqual(settled2["charged_usd"], 2.0, places=6)
        self.assertTrue(settled2["exhausted"])

        # Same UTC month refuses immediately
        res_blk, deny_blk = codex_free_api.reserve("gpt-6.2-sol", now=t_nov + 30)
        self.assertIsNone(res_blk)
        self.assertIn("已耗尽", deny_blk)

        # Next UTC month rolls over cleanly
        res_dec, deny_dec = codex_free_api.reserve("gpt-6.2-sol", now=t_dec)
        self.assertIsNotNone(res_dec, deny_dec)
        self.assertEqual(res_dec.month, "2026-12")
        codex_free_api.settle(res_dec, launched=False, now=t_dec + 1)


class TestCodexFreeAPISandboxIsolation(_CodexFreeAPIBase):
    def test_detached_codex_api_key_home_and_unsetenv_and_fail_closed_without_bwrap(self):
        host_before = (self.home / ".codex" / "auth.json").read_text(encoding="utf-8")
        ph = ProviderHome("codex", str(self.home), codex_api_key=VALID_TEST_KEY)
        try:
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-host-leak", "CODEX_API_KEY": "sk-host-leak"}):
                with patch("makewand.sandbox.resolve_trusted_bwrap", return_value=FAKE_BWRAP):
                    cmd = wrap_bwrap(
                        ["codex", "exec", "hi"],
                        workspace=str(self.work),
                        readonly=True,
                        is_provider=True,
                        provider_name="codex",
                        provider_home=ph,
                    )
            priv_auth = Path(next(iter(ph._private_roots.values()))) / "auth.json"
            self.assertEqual(stat.S_IMODE(priv_auth.stat().st_mode), 0o600)
            auth_doc = json.loads(priv_auth.read_text(encoding="utf-8"))
            self.assertEqual(auth_doc, {"auth_mode": "apikey", "OPENAI_API_KEY": VALID_TEST_KEY})
            # Host auth.json was never copied into identity_file or written back
            self.assertIsNone(ph.identity_file)
            # Host OPENAI_API_KEY / CODEX_API_KEY are explicitly unset in bwrap
            unset_pairs = [(cmd[i], cmd[i + 1]) for i in range(len(cmd) - 1) if cmd[i] == "--unsetenv"]
            self.assertIn(("--unsetenv", "OPENAI_API_KEY"), unset_pairs)
            self.assertIn(("--unsetenv", "CODEX_API_KEY"), unset_pairs)
        finally:
            ph.finalize(write_back=True)
        self.assertEqual((self.home / ".codex" / "auth.json").read_text(encoding="utf-8"), host_before)

        # Without bwrap, provider_sandbox_launch(..., codex_api_key=...) fails closed even when host exec is acked
        with patch("makewand.sandbox.is_bwrap_available", return_value=False):
            with self.assertRaises(SandboxUnavailableError):
                with provider_sandbox_launch(
                    "codex", ["codex", "exec", "hi"], str(self.work), readonly=True, codex_api_key=VALID_TEST_KEY
                ):
                    pass


class TestCodexFreeAPIEndToEndAndRouting(_CodexFreeAPIBase):
    def setUp(self):
        super().setUp()
        self.write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 45.0,
            "per_call_reserve_usd": 2.0,
            "allow_high_risk_review": True,
        })

    def test_prelaunch_and_postlaunch_failover_while_subscription_only(self):
        captured_keys = []

        @contextmanager
        def recording_sandbox(*args, **kwargs):
            captured_keys.append(kwargs.get("codex_api_key"))
            yield SimpleNamespace(sandboxed=True, home=None, cmd=["codex"], pass_fds=(), env={})

        relay_stdout = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT pass"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10_000, "cached_input_tokens": 0, "output_tokens": 1_000}}),
        ])

        # 1. Pre-launch official quota block triggers Codex free-API relay even with api_policy=subscription_only & high-risk review
        with execution_context(review_dispatch=("codex", "gpt-6.2-sol", "high")), \
                patch("makewand.config.has_subscription_configured", return_value=True), \
                patch("makewand.sandbox.is_bwrap_available", return_value=True), \
                patch("makewand.codex_reset_credit.restore_quota", return_value=False), \
                patch("makewand.model_quota.official_quota_reason", return_value="整个 codex 账号的10080分钟额度窗口已达保护阈值（已用 100%）"), \
                patch("makewand.sandbox.provider_sandbox_launch", side_effect=recording_sandbox), \
                patch("makewand.providers.codex.run_subprocess", return_value=(0, relay_stdout, "", None)), \
                contextlib.redirect_stderr(io.StringIO()):
            ok, out, err = execute_codex_task(
                "review diff", cwd=str(self.work), model="gpt-6.2-sol", effort="high", readonly=True
            )
        self.assertTrue(ok, err)
        self.assertEqual(out, "VERDICT pass")
        self.assertEqual(captured_keys, [VALID_TEST_KEY])
        summary = codex_free_api.status_summary()
        self.assertIsNotNone(summary)
        # (10k * 5 + 1k * 20) / 1e6 = $0.07
        self.assertAlmostEqual(summary["spent_usd"], 0.07, places=6)

        # 2. Post-launch CLI refusal triggers free-API relay fallback
        captured_keys.clear()
        calls = [
            (1, "", "ERROR: You've hit your usage limit. Try again at Dec 8th.", None),
            (0, relay_stdout, "", None),
        ]
        with patch("makewand.config.has_subscription_configured", return_value=True), \
                patch("makewand.sandbox.is_bwrap_available", return_value=True), \
                patch("makewand.codex_reset_credit.restore_quota", return_value=False), \
                patch("makewand.model_quota.official_quota_reason", return_value=None), \
                patch("makewand.sandbox.provider_sandbox_launch", side_effect=recording_sandbox), \
                patch("makewand.providers.codex.run_subprocess", side_effect=calls), \
                contextlib.redirect_stderr(io.StringIO()):
            ok2, out2, err2 = execute_codex_task(
                "review diff", cwd=str(self.work), model="gpt-6.2-sol", effort="high", readonly=True
            )
        self.assertTrue(ok2, err2)
        self.assertEqual(out2, "VERDICT pass")
        self.assertEqual(captured_keys, [None, VALID_TEST_KEY])

        # 3. Exhausted free-API cap triggers preflight_refused=True instead of charging/running
        self.write_cfg({
            "enabled": True,
            "server_hard_limit_confirmed": True,
            "monthly_cap_usd": 0.05,
            "per_call_reserve_usd": 0.04,
            "allow_high_risk_review": True,
        })
        inv = SimpleNamespace(used=False, preflight_refused=False)
        with execution_context(), \
                patch.dict(execution_runtime._context.get(), {"_provider_invocation": inv}), \
                patch("makewand.config.has_subscription_configured", return_value=True), \
                patch("makewand.sandbox.is_bwrap_available", return_value=True), \
                patch("makewand.codex_reset_credit.restore_quota", return_value=False), \
                patch("makewand.model_quota.official_quota_reason", return_value="整个 codex 账号的10080分钟额度窗口已达保护阈值（已用 100%）"):
            ok3, out3, err3 = execute_codex_task(
                "review diff", cwd=str(self.work), model="gpt-6.2-sol", effort="high", readonly=True
            )
        self.assertFalse(ok3)
        self.assertIsNone(out3)
        self.assertIn("软上限不足", err3)
        self.assertTrue(inv.preflight_refused)

    def test_route_select_ranks_codex_behind_clean_subscriptions_with_reminder_and_skips_when_exhausted(self):
        ledger = OutcomeLedger(self.routing_dir)
        discovered = {
            "codex": {"gpt-6.2-sol": ["high"]},
            "agy": {"gemini-4-hydrogen-high": ["high"]},
        }
        quota = {"codex": 100.0, "agy": {}}
        with patch("makewand.sandbox.is_bwrap_available", return_value=True):
            res = select(
                "review", "hard", "low",
                policy=Policy(), quota_reader=lambda: quota,
                ledger=ledger, full=True, discovered=discovered,
                status_reader=lambda: {},
            )
        providers_order = [c.provider for c in res.candidates]
        self.assertIn("codex", providers_order)
        self.assertIn("agy", providers_order)
        # Clean AGY must rank ahead of free-API-relayed Codex
        self.assertLess(providers_order.index("agy"), providers_order.index("codex"))
        codex_reminders = [msg for prov, msg in res.reminders if prov == "codex"]
        self.assertTrue(codex_reminders)
        self.assertIn("Codex 免费 API 额度接力", codex_reminders[0])

        # Mark month exhausted -> Codex is skipped instead of offered
        r_res, _ = codex_free_api.reserve("gpt-6.2-sol")
        codex_free_api.settle(r_res, launched=True, stderr_text="ERROR: insufficient_quota")
        with patch("makewand.sandbox.is_bwrap_available", return_value=True):
            res2 = select(
                "review", "hard", "low",
                policy=Policy(), quota_reader=lambda: quota,
                ledger=ledger, full=True, discovered=discovered,
                status_reader=lambda: {},
            )
        self.assertNotIn("codex", [c.provider for c in res2.candidates])
        self.assertIn("codex", dict(res2.skipped))


if __name__ == "__main__":
    unittest.main()
