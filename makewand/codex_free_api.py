"""Codex monthly free-API credit relay with strict local spend cap and sandboxed auth.

Only activates when Codex subscription quota is exhausted (and no reset credit
restored it). Never touches global ``api_policy`` (which stays ``subscription_only``)
and never reads generic ``OPENAI_API_KEY`` or ``CODEX_API_KEY`` environment variables.

The operator must still configure a hard monthly budget limit and disable
auto-recharge on OpenAI Platform as the server-side backstop; Makewand's local
monthly ledger acts as a fail-closed soft cap and per-call reservation guard.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from makewand import config as _config
from makewand import filelock

KEY_ENV = "MAKEWAND_CODEX_FREE_API_KEY"
KEY_FILE_ENV = "MAKEWAND_CODEX_FREE_API_KEY_FILE"
DEFAULT_KEY_REL = Path("credential-backups") / "codex" / "free-api-key"
LEDGER_FILENAME = "codex-free-api-ledger.json"
LOCK_FILENAME = "codex-free-api-ledger.json.lock"
MAX_LEDGER_BYTES = 1024 * 1024
MAX_KEY_BYTES = 4096
MAX_CAP_USD = 1000.0

DEFAULT_PRICING = {
    "input_per_1m": 5.0,
    "cached_input_per_1m": 1.25,
    "output_per_1m": 20.0,
}

_API_EXHAUSTION_PATTERNS = (
    re.compile(r"\binsufficient_quota\b", re.IGNORECASE),
    re.compile(r"\bbilling_hard_limit_reached\b", re.IGNORECASE),
    re.compile(r"exceeded\s+your\s+current\s+quota", re.IGNORECASE),
    re.compile(r"hard\s+limit\s+has\s+been\s+reached", re.IGNORECASE),
    re.compile(r"credit\s+balance\s+is\s+too\s+low", re.IGNORECASE),
)

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


@dataclass(frozen=True)
class FreeAPIConfig:
    enabled: bool
    server_hard_limit_confirmed: bool
    monthly_cap_usd: float
    per_call_reserve_usd: float
    allow_high_risk_review: bool
    key_file: Path
    pricing: Dict[str, float]


@dataclass(frozen=True)
class FreeAPIReservation:
    id: str
    api_key: str
    amount_usd: float
    month: str
    cap_usd: float
    model: str
    pricing: Dict[str, float]

    def __repr__(self) -> str:
        return (
            f"FreeAPIReservation(id={self.id!r}, month={self.month!r}, "
            f"amount_usd={self.amount_usd!r}, cap_usd={self.cap_usd!r}, "
            f"model={self.model!r}, api_key='[REDACTED]')"
        )


def _current_utc_month(now: Optional[float] = None) -> str:
    dt = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.strftime("%Y-%m")


def _positive_finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _nonnegative_finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def load_config() -> Tuple[Optional[FreeAPIConfig], Optional[str]]:
    """Loads and validates `codex_free_api` settings from user config (fail-closed)."""
    try:
        user_cfg = _config.load_user_config()
    except Exception as exc:
        return None, f"配置读取失败：{exc}"
    raw = user_cfg.get("codex_free_api")
    if not isinstance(raw, dict):
        return None, None
    if raw.get("enabled") is not True:
        return None, None
    if raw.get("server_hard_limit_confirmed") is not True:
        return None, "codex_free_api 未确认服务端硬上限（需设置 server_hard_limit_confirmed=true）"
    cap = _positive_finite(raw.get("monthly_cap_usd"))
    if cap is None or cap > MAX_CAP_USD:
        return None, f"codex_free_api.monthly_cap_usd 无效（须在 (0, {MAX_CAP_USD:g}] 美元范围内）"
    reserve_raw = raw.get("per_call_reserve_usd")
    if reserve_raw is None:
        per_call = min(2.0, max(0.01, round(cap * 0.25, 4)))
    else:
        per_call = _positive_finite(reserve_raw)
        if per_call is None or per_call > cap:
            return None, "codex_free_api.per_call_reserve_usd 须在 (0, monthly_cap_usd] 范围内"
    allow_hr_raw = raw.get("allow_high_risk_review", True)
    if type(allow_hr_raw) is not bool:
        return None, "codex_free_api.allow_high_risk_review 必须为布尔值"

    key_override = os.environ.get(KEY_FILE_ENV) or raw.get("key_file")
    if key_override is not None:
        if not isinstance(key_override, str) or not key_override.strip():
            return None, "codex_free_api.key_file 无效"
        key_file = Path(key_override.strip()).expanduser()
    else:
        key_file = _config.CONFIG_DIR / DEFAULT_KEY_REL

    pricing = dict(DEFAULT_PRICING)
    pricing_raw = raw.get("pricing")
    if pricing_raw is not None:
        if not isinstance(pricing_raw, dict):
            return None, "codex_free_api.pricing 必须为对象"
        for field in ("input_per_1m", "cached_input_per_1m", "output_per_1m"):
            if field in pricing_raw:
                val = _positive_finite(pricing_raw[field])
                if val is None or val > 1000.0:
                    return None, f"codex_free_api.pricing.{field} 无效"
                pricing[field] = val

    return (
        FreeAPIConfig(
            enabled=True,
            server_hard_limit_confirmed=True,
            monthly_cap_usd=cap,
            per_call_reserve_usd=per_call,
            allow_high_risk_review=allow_hr_raw,
            key_file=key_file,
            pricing=pricing,
        ),
        None,
    )


def _validate_api_key(raw: str) -> Optional[str]:
    text = raw.strip()
    if len(text) < 20 or not text.startswith("sk-"):
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def load_api_key(cfg: FreeAPIConfig) -> Tuple[Optional[str], Optional[str]]:
    """Loads the dedicated Codex free-API key cleanly without ever leaking its value."""
    env_key = os.environ.get(KEY_ENV)
    if env_key is not None and env_key.strip():
        validated = _validate_api_key(env_key)
        if validated is None:
            return None, f"环境变量 {KEY_ENV} 中的 API Key 格式无效"
        return validated, None

    path = cfg.key_file
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    fd = -1
    try:
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"Codex 免费 API Key 文件 {path} 不是普通文件（拒绝读取）"
        if st.st_size > MAX_KEY_BYTES:
            return None, f"Codex 免费 API Key 文件 {path} 过大（拒绝读取）"
        if os.name != "nt":
            if st.st_uid != os.getuid():
                return None, f"Codex 免费 API Key 文件 {path} 属主不匹配（拒绝读取）"
            if (st.st_mode & 0o077) != 0:
                return None, f"Codex 免费 API Key 文件 {path} 权限过宽，须设为 0600（chmod 600）"
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            content = stream.read(MAX_KEY_BYTES + 1)
    except FileNotFoundError:
        return None, f"未找到 Codex 免费 API Key 文件 {path}（且未设置 {KEY_ENV}）"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"Codex 免费 API Key 文件 {path} 不允许为符号链接（拒绝读取）"
        return None, f"无法读取 Codex 免费 API Key 文件 {path}: {exc.strerror or exc}"
    except UnicodeDecodeError:
        return None, f"Codex 免费 API Key 文件 {path} 编码无效"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    validated = _validate_api_key(content)
    if validated is None:
        return None, f"Codex 免费 API Key 文件 {path} 中的密钥格式无效（须为 sk- 开头且无空白字符）"
    return validated, None


def _pid_dead(pid: Any) -> bool:
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    return False


def _default_ledger(month: str) -> Dict[str, Any]:
    return {
        "version": 1,
        "month": month,
        "spent_usd": 0.0,
        "calls": 0,
        "exhausted_month": None,
        "exhausted_reason": None,
        "reservations": {},
    }


def _validate_ledger_data(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("invalid codex free API ledger format")
    month = data.get("month")
    if not isinstance(month, str) or not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("invalid codex free API ledger month")
    spent = _nonnegative_finite(data.get("spent_usd"))
    if spent is None:
        raise ValueError("invalid codex free API ledger spent_usd")
    calls = data.get("calls")
    if type(calls) is not int or calls < 0:
        raise ValueError("invalid codex free API ledger calls")
    reservations = data.get("reservations")
    if not isinstance(reservations, dict):
        raise ValueError("invalid codex free API ledger reservations")
    clean_res: Dict[str, Dict[str, Any]] = {}
    for rid, item in reservations.items():
        if not isinstance(rid, str) or not rid or not isinstance(item, dict):
            raise ValueError("invalid codex free API ledger reservation entry")
        amt = _positive_finite(item.get("amount_usd"))
        exp = _nonnegative_finite(item.get("expires_at"))
        if amt is None or exp is None or type(item.get("pid")) is not int:
            raise ValueError("invalid codex free API ledger reservation fields")
        clean_res[rid] = dict(item)
    ex_m = data.get("exhausted_month")
    ex_r = data.get("exhausted_reason")
    if ex_m is not None and (not isinstance(ex_m, str) or not re.fullmatch(r"\d{4}-\d{2}", ex_m)):
        raise ValueError("invalid codex free API ledger exhausted_month")
    if ex_r is not None and not isinstance(ex_r, str):
        raise ValueError("invalid codex free API ledger exhausted_reason")
    return {
        "version": 1,
        "month": month,
        "spent_usd": round(float(spent), 6),
        "calls": int(calls),
        "exhausted_month": ex_m,
        "exhausted_reason": ex_r,
        "reservations": clean_res,
    }


def _read_ledger_unlocked(path: Path, now_month: str) -> Dict[str, Any]:
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    fd = -1
    try:
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("codex free API ledger must be a regular file")
        if st.st_size > MAX_LEDGER_BYTES:
            raise ValueError("codex free API ledger exceeds size limit")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(MAX_LEDGER_BYTES + 1)
    except FileNotFoundError:
        return _default_ledger(now_month)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_LEDGER_BYTES:
        raise ValueError("codex free API ledger exceeds size limit")
    parsed = json.loads(raw.decode("utf-8"))
    return _validate_ledger_data(parsed)


def _write_ledger_atomic(path: Path, data: Dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix=".codex-free-api-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if os.name != "nt":
                try:
                    os.fchmod(stream.fileno(), 0o600)
                except OSError:
                    pass
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def _roll_and_reap(data: Dict[str, Any], now: float, now_month: str) -> None:
    """Reaps dead/expired reservations, then rolls UTC month counters if changed."""
    reservations = data["reservations"]
    for rid in list(reservations.keys()):
        entry = reservations[rid]
        if now >= float(entry["expires_at"]) or _pid_dead(entry.get("pid")):
            reservations.pop(rid)
            data["spent_usd"] = round(float(data["spent_usd"]) + float(entry["amount_usd"]), 6)
            data["calls"] = int(data["calls"]) + 1
    if data["month"] != now_month:
        data["month"] = now_month
        data["spent_usd"] = 0.0
        data["calls"] = 0
        data["exhausted_month"] = None
        data["exhausted_reason"] = None


def _locked_ledger_op(fn):
    _config.ensure_config_dir()
    cfg_dir = _config.CONFIG_DIR
    ledger_path = cfg_dir / LEDGER_FILENAME
    lock_path = cfg_dir / LOCK_FILENAME
    if not _O_NOFOLLOW and os.path.islink(lock_path):
        raise PermissionError(f"refusing symlinked ledger lock file: {lock_path}")
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
    try:
        if os.name != "nt":
            try:
                os.fchmod(lock_fd, 0o600)
            except OSError:
                pass
        filelock.flock(lock_fd, filelock.LOCK_EX)
        try:
            return fn(ledger_path)
        finally:
            filelock.flock(lock_fd, filelock.LOCK_UN)
    finally:
        os.close(lock_fd)


def is_relay_armed(*, is_high_risk_review: bool = False) -> Tuple[bool, Optional[str]]:
    """Checks whether Codex free-API relay is configured, confirmed, and has a valid key."""
    cfg, cfg_err = load_config()
    if cfg is None:
        return False, cfg_err
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, "高风险审查未允许使用 Codex 免费 API 接力"
    key, key_err = load_api_key(cfg)
    if key is None:
        return False, key_err
    return True, None


def reserve(
    model: str,
    timeout_seconds: int = 1800,
    *,
    is_high_risk_review: bool = False,
    now: Optional[float] = None,
) -> Tuple[Optional[FreeAPIReservation], Optional[str]]:
    """Atomically checks monthly cap + reserves per_call_reserve_usd before launching."""
    cfg, cfg_err = load_config()
    if cfg is None:
        return None, cfg_err or "未开启 codex_free_api 自动接力"
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return None, "当前配置禁止高风险审查使用 Codex 免费 API 接力"
    key, key_err = load_api_key(cfg)
    if key is None:
        return None, key_err

    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    month = _current_utc_month(moment)
    ttl = max(int(timeout_seconds or 1800) + 120, 600)

    def _op(ledger_path: Path):
        data = _read_ledger_unlocked(ledger_path, month)
        _roll_and_reap(data, moment, month)
        if data.get("exhausted_month") == month:
            _write_ledger_atomic(ledger_path, data)
            why = data.get("exhausted_reason") or "服务端已返回额度耗尽"
            return None, f"本月 Codex 免费 API 额度已耗尽（{month} 锁定停用，次月 UTC 1 日重置）：{why}"
        reserved = sum(float(item["amount_usd"]) for item in data["reservations"].values())
        projected = float(data["spent_usd"]) + reserved + cfg.per_call_reserve_usd
        if projected > cfg.monthly_cap_usd + 1e-9:
            _write_ledger_atomic(ledger_path, data)
            return None, (
                f"本月 Codex 免费 API 软上限不足（已用 ${data['spent_usd']:.2f} + 在途保留 ${reserved:.2f} "
                f"+ 本次预留 ${cfg.per_call_reserve_usd:.2f} > 上限 ${cfg.monthly_cap_usd:.2f}）"
            )
        rid = uuid.uuid4().hex
        data["reservations"][rid] = {
            "amount_usd": cfg.per_call_reserve_usd,
            "pid": os.getpid(),
            "started_at": moment,
            "expires_at": moment + ttl,
            "model": str(model or ""),
        }
        _write_ledger_atomic(ledger_path, data)
        return (
            FreeAPIReservation(
                id=rid,
                api_key=key,
                amount_usd=cfg.per_call_reserve_usd,
                month=month,
                cap_usd=cfg.monthly_cap_usd,
                model=str(model or ""),
                pricing=cfg.pricing,
            ),
            None,
        )

    try:
        return _locked_ledger_op(_op)
    except Exception as exc:
        return None, f"Codex 免费 API 账本异常（fail closed，拒绝消费）：{exc}"


def extract_codex_json_usage(stdout_text: str) -> Optional[Dict[str, int]]:
    """Sums token usage across all `turn.completed` JSON lines emitted by `codex exec --json`."""
    if not isinstance(stdout_text, str) or not stdout_text.strip():
        return None
    total_in = 0
    total_cached = 0
    total_out = 0
    found = False
    for line in stdout_text.splitlines():
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        cached_tok = usage.get("cached_input_tokens", 0)
        if (
            type(in_tok) is not int or in_tok < 0
            or type(out_tok) is not int or out_tok < 0
            or type(cached_tok) is not int or cached_tok < 0
        ):
            continue
        found = True
        total_in += in_tok
        total_cached += min(cached_tok, in_tok)
        total_out += out_tok
    if not found:
        return None
    return {
        "input_tokens": total_in,
        "cached_input_tokens": total_cached,
        "output_tokens": total_out,
    }


def estimate_cost_usd(usage: Dict[str, int], pricing: Dict[str, float]) -> float:
    uncached = max(0, int(usage["input_tokens"]) - int(usage.get("cached_input_tokens", 0)))
    cached = max(0, int(usage.get("cached_input_tokens", 0)))
    out_tok = max(0, int(usage["output_tokens"]))
    cost = (
        uncached * float(pricing["input_per_1m"])
        + cached * float(pricing["cached_input_per_1m"])
        + out_tok * float(pricing["output_per_1m"])
    ) / 1_000_000.0
    return round(max(0.0, cost), 6)


def is_api_quota_exhausted(stdout_text: str, stderr_text: str) -> Tuple[bool, str]:
    """Detects OpenAI API billing/hard-limit refusals from Codex CLI output."""
    from makewand.health import cli_own_output

    own = cli_own_output("codex", stdout_text or "", stderr_text or "")
    for haystack in (own, stderr_text or ""):
        for line in haystack.splitlines():
            for rx in _API_EXHAUSTION_PATTERNS:
                if rx.search(line):
                    return True, line.strip()[:200]
    return False, ""


def settle(
    reservation: FreeAPIReservation,
    *,
    launched: bool,
    stdout_text: str = "",
    stderr_text: str = "",
    quota_exhausted: bool = False,
    reason: Optional[str] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Settles a reservation after CLI execution (or releases it when unlaunched)."""
    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    month = _current_utc_month(moment)
    usage = extract_codex_json_usage(stdout_text) if launched else None
    detected_exhausted, detected_reason = is_api_quota_exhausted(stdout_text, stderr_text)
    exhausted = bool(quota_exhausted or detected_exhausted)
    exhaust_msg = reason or detected_reason or None

    if not launched:
        charged = 0.0
    elif usage is not None:
        charged = estimate_cost_usd(usage, reservation.pricing)
    else:
        charged = reservation.amount_usd

    def _op(ledger_path: Path):
        data = _read_ledger_unlocked(ledger_path, month)
        # Check reservation presence BEFORE _roll_and_reap so we know if our entry was reaped already.
        still_active = reservation.id in data["reservations"]
        # Prevent _roll_and_reap from reaping our own reservation right before settlement.
        own_entry = data["reservations"].pop(reservation.id, None)
        _roll_and_reap(data, moment, month)
        if launched:
            if own_entry is not None or still_active:
                data["spent_usd"] = round(float(data["spent_usd"]) + charged, 6)
                data["calls"] = int(data["calls"]) + 1
            else:
                # Reap previously billed reservation.amount_usd; reconcile upward if actual exceeded it.
                extra = max(0.0, round(charged - reservation.amount_usd, 6))
                if extra > 0:
                    data["spent_usd"] = round(float(data["spent_usd"]) + extra, 6)
        if exhausted:
            data["exhausted_month"] = month
            if exhaust_msg:
                data["exhausted_reason"] = exhaust_msg[:200]
        _write_ledger_atomic(ledger_path, data)
        return {
            "month": data["month"],
            "spent_usd": float(data["spent_usd"]),
            "cap_usd": reservation.cap_usd,
            "charged_usd": charged,
            "calls": int(data["calls"]),
            "exhausted": data.get("exhausted_month") == month,
            "exhausted_reason": data.get("exhausted_reason"),
            "usage": usage,
        }

    try:
        return _locked_ledger_op(_op)
    except Exception as exc:
        return {
            "month": month,
            "spent_usd": None,
            "cap_usd": reservation.cap_usd,
            "charged_usd": charged,
            "exhausted": exhausted,
            "error": str(exc),
            "usage": usage,
        }


def status_summary(*, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Read-only status summary for `makewand status` (never writes or creates directories)."""
    cfg, cfg_err = load_config()
    if cfg is None and cfg_err is None:
        return None
    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    month = _current_utc_month(moment)
    if cfg is None:
        return {
            "enabled": False,
            "error": cfg_err,
            "month": month,
        }
    key, key_err = load_api_key(cfg)
    ledger_path = _config.CONFIG_DIR / LEDGER_FILENAME
    try:
        data = _read_ledger_unlocked(ledger_path, month)
    except Exception as exc:
        return {
            "enabled": True,
            "key_ready": key is not None,
            "key_error": key_err,
            "month": month,
            "cap_usd": cfg.monthly_cap_usd,
            "ledger_error": str(exc),
        }
    if data["month"] != month:
        spent = 0.0
        calls = 0
        exhausted = False
        exhausted_reason = None
    else:
        spent = float(data["spent_usd"])
        calls = int(data["calls"])
        exhausted = data.get("exhausted_month") == month
        exhausted_reason = data.get("exhausted_reason")
    reserved = sum(
        float(item["amount_usd"])
        for item in data["reservations"].values()
        if moment < float(item["expires_at"]) and not _pid_dead(item.get("pid"))
    )
    return {
        "enabled": True,
        "key_ready": key is not None,
        "key_error": key_err,
        "month": month,
        "spent_usd": spent,
        "reserved_usd": round(reserved, 6),
        "cap_usd": cfg.monthly_cap_usd,
        "remaining_usd": max(0.0, round(cfg.monthly_cap_usd - spent - reserved, 6)),
        "calls": calls,
        "exhausted": exhausted,
        "exhausted_reason": exhausted_reason,
    }


def can_relay_hint(*, is_high_risk_review: bool = False, now: Optional[float] = None) -> Tuple[bool, Optional[str]]:
    """Read-only routing check: True when Codex free-API relay is armed and has remaining monthly cap."""
    cfg, _ = load_config()
    if cfg is None:
        return False, None
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, None
    key, _ = load_api_key(cfg)
    if key is None:
        return False, None
    from makewand.sandbox import is_bwrap_available

    if not is_bwrap_available():
        return False, None
    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    month = _current_utc_month(moment)
    try:
        data = _read_ledger_unlocked(_config.CONFIG_DIR / LEDGER_FILENAME, month)
    except Exception:
        return False, None
    if data["month"] == month and data.get("exhausted_month") == month:
        return False, None
    spent = float(data["spent_usd"]) if data["month"] == month else 0.0
    reserved = sum(
        float(item["amount_usd"])
        for item in data["reservations"].values()
        if moment < float(item["expires_at"]) and not _pid_dead(item.get("pid"))
    )
    if spent + reserved + cfg.per_call_reserve_usd > cfg.monthly_cap_usd + 1e-9:
        return False, None
    rem = max(0.0, cfg.monthly_cap_usd - spent - reserved)
    return True, f"本月余 ${rem:.2f} / 上限 ${cfg.monthly_cap_usd:.2f}"
