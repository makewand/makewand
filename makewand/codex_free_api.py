"""Codex monthly free-API credit relay via direct read-only OpenAI Responses API.

Activates ONLY for read-only tasks after Codex subscription quota is exhausted
(and no reset credit restored it). Never touches global ``api_policy`` (which stays
``subscription_only``), never reads generic ``OPENAI_API_KEY`` / ``CODEX_API_KEY`` /
``OPENAI_BASE_URL``, never reads keys from environment variables, and never passes
the API key into a model sandbox.

The operator must still configure a hard monthly spend limit, ensure zero
purchased/prepaid paid balance, and disable auto-recharge on OpenAI Platform as
the server-side guarantee; Makewand's local monthly ledger acts as a fail-closed
worst-case cap and per-call reservation guard.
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
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from makewand import config as _config
from makewand import filelock

OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
DEFAULT_KEY_REL = Path(".config") / "makewand" / "credential-backups" / "codex" / "free-api-key"
LEDGER_FILENAME = "codex-free-api-ledger.json"
LOCK_FILENAME = "codex-free-api-ledger.json.lock"
MAX_LEDGER_BYTES = 1024 * 1024
MAX_KEY_BYTES = 4096
MICRO = 1_000_000
MIN_CAP_USD = 0.01
MAX_CAP_USD = 1000.0
MIN_RESERVE_USD = 0.01
MIN_OUTPUT_TOKENS = 64
DEFAULT_MAX_OUTPUT_TOKENS = 16384
MAX_OUTPUT_TOKENS_LIMIT = 128000
MAX_TOKENS_PER_FIELD = 10**12
PROMPT_OVERHEAD_TOKENS = 256
LONG_CONTEXT_TOKENS = 200_000
LONG_CONTEXT_MULTIPLIER = 2.0

_MONTH_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])\Z")
_REASONING_MODEL_RE = re.compile(r"^(?:gpt-[56]|o[1-9])", re.IGNORECASE)
_REASONING_EFFORTS = frozenset(("low", "medium", "high", "xhigh", "max"))

# Conservative upper-bound fallback matches highest-tier models (e.g. gpt-6.2-astra)
# so unknown or newer models never under-account local spend.
DEFAULT_PRICING: Dict[str, float] = {
    "input_per_1m": 10.0,
    "cached_input_per_1m": 2.5,
    "output_per_1m": 40.0,
}

_MODEL_PRICING_PREFIXES: Tuple[Tuple[str, Dict[str, float]], ...] = (
    ("gpt-6.2-astra", {"input_per_1m": 10.0, "cached_input_per_1m": 2.5, "output_per_1m": 40.0}),
    ("gpt-6.2-sol", {"input_per_1m": 10.0, "cached_input_per_1m": 2.5, "output_per_1m": 40.0}),
    ("gpt-6", {"input_per_1m": 10.0, "cached_input_per_1m": 2.5, "output_per_1m": 40.0}),
    ("gpt-5.5", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 30.0}),
    ("gpt-5.4", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
    ("gpt-5.3", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
    ("gpt-5.2", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
    ("gpt-5.1", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
    ("gpt-5-", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
    ("gpt-4.1", {"input_per_1m": 3.0, "cached_input_per_1m": 0.75, "output_per_1m": 12.0}),
    ("gpt-4o-mini", {"input_per_1m": 0.6, "cached_input_per_1m": 0.3, "output_per_1m": 2.4}),
    ("gpt-4o", {"input_per_1m": 5.0, "cached_input_per_1m": 2.5, "output_per_1m": 20.0}),
    ("o4-mini", {"input_per_1m": 2.0, "cached_input_per_1m": 0.5, "output_per_1m": 8.0}),
    ("o3", {"input_per_1m": 10.0, "cached_input_per_1m": 2.5, "output_per_1m": 40.0}),
)

_CANONICAL_EXHAUSTION_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\binsufficient_quota\b", re.IGNORECASE), "insufficient_quota"),
    (re.compile(r"\bbilling_hard_limit_reached\b", re.IGNORECASE), "billing_hard_limit_reached"),
    (re.compile(r"\bproject_spend_limit_exceeded\b", re.IGNORECASE), "project_spend_limit_exceeded"),
    (re.compile(r"\borganization_spend_limit_exceeded\b", re.IGNORECASE), "organization_spend_limit_exceeded"),
    (re.compile(r"\bapi_key_spend_limit_exceeded\b", re.IGNORECASE), "api_key_spend_limit_exceeded"),
    (re.compile(r"\borganization_usage_limit_exceeded\b", re.IGNORECASE), "organization_usage_limit_exceeded"),
    (re.compile(r"\bcredit_balance_exhausted\b", re.IGNORECASE), "credit_balance_exhausted"),
    (re.compile(r"exceeded\s+your\s+current\s+quota", re.IGNORECASE), "insufficient_quota"),
    (re.compile(r"hard\s+limit\s+has\s+been\s+reached", re.IGNORECASE), "billing_hard_limit_reached"),
    (re.compile(r"credit\s+balance\s+is\s+too\s+low", re.IGNORECASE), "credit_balance_exhausted"),
    (re.compile(r"spend\s+limit\s+(?:has\s+been\s+)?(?:reached|exceeded)", re.IGNORECASE), "project_spend_limit_exceeded"),
)
_ALLOWED_EXHAUSTION_CODES = frozenset({
    "insufficient_quota",
    "billing_hard_limit_reached",
    "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
    "credit_balance_exhausted",
    "quota_exceeded",
})

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


@dataclass(frozen=True)
class FreeAPIConfig:
    enabled: bool
    server_hard_limit_confirmed: bool
    zero_paid_balance_confirmed: bool
    monthly_cap_usd: float
    per_call_reserve_usd: float
    allow_high_risk_review: bool
    key_file: Path
    pricing_override: Optional[Dict[str, float]]
    model: Optional[str]
    max_output_tokens: int


@dataclass(frozen=True)
class FreeAPIReservation:
    id: str
    api_key: str
    amount_usd: float
    month: str
    cap_usd: float
    model: str
    pricing: Dict[str, float]
    max_output_tokens: int

    def __repr__(self) -> str:
        return (
            f"FreeAPIReservation(id={self.id!r}, month={self.month!r}, "
            f"amount_usd={self.amount_usd!r}, cap_usd={self.cap_usd!r}, "
            f"model={self.model!r}, max_output_tokens={self.max_output_tokens!r}, "
            f"api_key='[REDACTED]')"
        )


def _current_utc_month(now: Optional[float] = None) -> str:
    dt = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.strftime("%Y-%m")


def _positive_finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _nonnegative_finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def _to_micro(usd: float) -> int:
    return int(round(float(usd) * MICRO))


def _floor_micro(usd: float) -> int:
    return int((Decimal(str(float(usd))) * MICRO).to_integral_value(rounding=ROUND_FLOOR))


def _from_micro(micro: int) -> float:
    return micro / float(MICRO)


def _quantize_usd(usd: float) -> float:
    return _from_micro(_to_micro(usd))


def _quantize_usd_floor(usd: float) -> float:
    return _from_micro(_floor_micro(usd))


def pricing_for_model(model: Optional[str], override: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """Returns conservative per-1M pricing for `model`, applying explicit overrides."""
    base = dict(DEFAULT_PRICING)
    name = (model or "").strip().lower()
    if name:
        for prefix, table in _MODEL_PRICING_PREFIXES:
            if name.startswith(prefix):
                base = dict(table)
                break
    if override:
        base.update(override)
    return base


def _sanitize_exhausted_code(code: Optional[str]) -> Optional[str]:
    if not isinstance(code, str) or not code.strip():
        return None
    norm = code.strip().lower()
    if norm in _ALLOWED_EXHAUSTION_CODES:
        return norm
    for rx, canonical in _CANONICAL_EXHAUSTION_RULES:
        if rx.search(norm):
            return canonical
    return "quota_exceeded"


def validate_effort_for_responses(
    model: Optional[str],
    effort: Optional[str],
    *,
    is_high_risk_review: bool = False,
) -> Optional[str]:
    """Ensures verified high-risk review reasoning effort is never silently dropped."""
    if not effort or str(effort).strip().lower() in ("none", "default"):
        return None
    eff = str(effort).strip().lower()
    if is_high_risk_review:
        if eff not in _REASONING_EFFORTS:
            return f"高风险审查指定的推理档 {effort!r} 不受 OpenAI Responses API 支持，拒绝降档执行"
        if not _REASONING_MODEL_RE.match(model or ""):
            return f"高风险审查指定的模型 {model!r} 不支持 OpenAI Responses API reasoning.effort={eff}"
    return None


def load_config() -> Tuple[Optional[FreeAPIConfig], Optional[str]]:
    """Loads and validates `codex_free_api` settings from user config (fail-closed)."""
    try:
        user_cfg = _config.load_user_config()
    except Exception as exc:
        return None, f"配置读取失败：{exc}"
    try:
        raw = user_cfg.get("codex_free_api")
        if not isinstance(raw, dict):
            return None, None
        if raw.get("enabled") is not True:
            return None, None
        if raw.get("server_hard_limit_confirmed") is not True:
            return None, "codex_free_api 未确认服务端硬上限（需设置 server_hard_limit_confirmed=true）"
        if raw.get("zero_paid_balance_confirmed") is not True:
            return None, "codex_free_api 未确认组织无付费余额（需设置 zero_paid_balance_confirmed=true）"
        if "key_file" in raw and raw["key_file"] is not None:
            return None, "出于沙箱安全边界要求，codex_free_api 不支持自定义 key_file；请将密钥置于 credential-backups/codex/free-api-key"

        cap_raw = _positive_finite(raw.get("monthly_cap_usd"))
        if cap_raw is None or cap_raw < MIN_CAP_USD or cap_raw > MAX_CAP_USD:
            return None, f"codex_free_api.monthly_cap_usd 无效（须在 [{MIN_CAP_USD:g}, {MAX_CAP_USD:g}] 美元范围内）"
        cap = _quantize_usd_floor(cap_raw)
        if _to_micro(cap) < _to_micro(MIN_CAP_USD):
            return None, f"codex_free_api.monthly_cap_usd 须至少为 ${MIN_CAP_USD:g}"

        reserve_raw = raw.get("per_call_reserve_usd")
        if reserve_raw is None:
            per_call = _quantize_usd_floor(min(2.0, cap, max(MIN_RESERVE_USD, round(cap * 0.25, 4))))
        else:
            pc = _positive_finite(reserve_raw)
            if pc is None or pc < MIN_RESERVE_USD or pc > cap_raw:
                return None, f"codex_free_api.per_call_reserve_usd 须在 [{MIN_RESERVE_USD:g}, monthly_cap_usd] 范围内"
            per_call = _quantize_usd_floor(pc)
            if per_call < MIN_RESERVE_USD or _to_micro(per_call) > _to_micro(cap):
                return None, f"codex_free_api.per_call_reserve_usd 须在 [{MIN_RESERVE_USD:g}, monthly_cap_usd] 范围内"

        allow_hr_raw = raw.get("allow_high_risk_review", False)
        if type(allow_hr_raw) is not bool:
            return None, "codex_free_api.allow_high_risk_review 必须为布尔值"

        model_override: Optional[str] = None
        if "model" in raw and raw["model"] is not None:
            m = raw["model"]
            if not isinstance(m, str) or not m.strip() or len(m.strip()) > 128:
                return None, "codex_free_api.model 无效"
            if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in m.strip()):
                return None, "codex_free_api.model 含非法字符"
            model_override = m.strip()

        max_out_raw = raw.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
        if type(max_out_raw) is not int or max_out_raw < MIN_OUTPUT_TOKENS or max_out_raw > MAX_OUTPUT_TOKENS_LIMIT:
            return None, f"codex_free_api.max_output_tokens 须为 [{MIN_OUTPUT_TOKENS}, {MAX_OUTPUT_TOKENS_LIMIT}] 整数"

        pricing_override: Optional[Dict[str, float]] = None
        pricing_raw = raw.get("pricing")
        if pricing_raw is not None:
            if not isinstance(pricing_raw, dict):
                return None, "codex_free_api.pricing 必须为对象"
            parsed_pricing: Dict[str, float] = {}
            for field in ("input_per_1m", "cached_input_per_1m", "output_per_1m"):
                if field in pricing_raw:
                    val = _positive_finite(pricing_raw[field])
                    if val is None or val > 1000.0:
                        return None, f"codex_free_api.pricing.{field} 无效"
                    parsed_pricing[field] = val
            if parsed_pricing:
                pricing_override = parsed_pricing

        return (
            FreeAPIConfig(
                enabled=True,
                server_hard_limit_confirmed=True,
                zero_paid_balance_confirmed=True,
                monthly_cap_usd=cap,
                per_call_reserve_usd=per_call,
                allow_high_risk_review=allow_hr_raw,
                key_file=Path.home() / DEFAULT_KEY_REL,
                pricing_override=pricing_override,
                model=model_override,
                max_output_tokens=max_out_raw,
            ),
            None,
        )
    except Exception as exc:
        return None, f"codex_free_api 配置解析异常（fail closed）：{exc}"


def _validate_api_key(raw: str) -> Optional[str]:
    text = raw.strip()
    if len(text) < 20 or not text.startswith("sk-"):
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def _open_credential_fd(cfg: FreeAPIConfig) -> Tuple[int, Optional[str], Path]:
    """Safely opens the credential file fd strictly under $HOME/.config/makewand/credential-backups."""
    home_dir = Path.home()
    expected_path = home_dir / DEFAULT_KEY_REL
    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    file_flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    d_home = d_dotcfg = d_mw = d_bk = d_codex = fd = -1
    try:
        d_home = os.open(str(home_dir), os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
        d_dotcfg = os.open(".config", dir_flags, dir_fd=d_home)
        d_mw = os.open("makewand", dir_flags, dir_fd=d_dotcfg)
        d_bk = os.open("credential-backups", dir_flags, dir_fd=d_mw)
        d_codex = os.open("codex", dir_flags, dir_fd=d_bk)
        fd = os.open("free-api-key", file_flags, dir_fd=d_codex)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return -1, f"Codex 免费 API 凭据文件 {expected_path} 不是普通文件（拒绝读取）", expected_path
        if st.st_size > MAX_KEY_BYTES:
            return -1, f"Codex 免费 API 凭据文件 {expected_path} 过大（拒绝读取）", expected_path
        if os.name != "nt":
            if st.st_uid != os.getuid():
                return -1, f"Codex 免费 API 凭据文件 {expected_path} 属主不匹配（拒绝读取）", expected_path
            if (st.st_mode & 0o077) != 0:
                return -1, f"Codex 免费 API 凭据文件 {expected_path} 权限过宽，须设为 0600（chmod 600）", expected_path
        ret_fd = fd
        fd = -1
        return ret_fd, None, expected_path
    except FileNotFoundError:
        return -1, f"未找到 Codex 免费 API 凭据文件 {expected_path}", expected_path
    except NotADirectoryError:
        return -1, f"Codex 免费 API 凭据目录路径 {expected_path.parent} 不是目录或为符号链接（拒绝读取）", expected_path
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return -1, f"Codex 免费 API 凭据路径 {expected_path} 不允许为符号链接（拒绝读取）", expected_path
        return -1, f"无法读取 Codex 免费 API 凭据文件 {expected_path}: {exc.strerror or exc}", expected_path
    finally:
        for handle in (fd, d_codex, d_bk, d_mw, d_dotcfg, d_home):
            if handle >= 0:
                try:
                    os.close(handle)
                except OSError:
                    pass


def _read_credential_fd(fd: int, expected_path: Path) -> Tuple[Optional[str], Optional[str]]:
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            content = stream.read(MAX_KEY_BYTES + 1)
    except UnicodeDecodeError:
        return None, f"Codex 免费 API 凭据文件 {expected_path} 编码无效"
    except OSError as exc:
        return None, f"无法读取 Codex 免费 API 凭据文件 {expected_path}: {exc.strerror or exc}"
    validated = _validate_api_key(content)
    if validated is None:
        return None, f"Codex 免费 API 凭据文件 {expected_path} 中的格式无效（须为 sk- 开头且无空白字符）"
    return validated, None


def load_api_key(cfg: FreeAPIConfig) -> Tuple[Optional[str], Optional[str]]:
    """Loads the dedicated Codex free-API key exclusively from $HOME/.config/makewand/credential-backups."""
    fd, open_err, expected_path = _open_credential_fd(cfg)
    if fd < 0:
        return None, open_err
    return _read_credential_fd(fd, expected_path)


def probe_credential_ready(cfg: FreeAPIConfig) -> Tuple[bool, Optional[str]]:
    """Checks credential file readability & format, returning ONLY a status boolean and safe diagnostic."""
    fd, open_err, expected_path = _open_credential_fd(cfg)
    if fd < 0:
        return False, open_err
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            is_valid = _validate_api_key(stream.read(MAX_KEY_BYTES + 1)) is not None
    except UnicodeDecodeError:
        return False, f"Codex 免费 API 凭据文件 {expected_path} 编码无效"
    except OSError as exc:
        return False, f"无法读取 Codex 免费 API 凭据文件 {expected_path}: {exc.strerror or exc}"
    if not is_valid:
        return False, f"Codex 免费 API 凭据文件 {expected_path} 中的格式无效（须为 sk- 开头且无空白字符）"
    return True, None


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
    if not isinstance(month, str) or not _MONTH_RE.fullmatch(month):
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
        cleaned = dict(item)
        cleaned["amount_usd"] = _quantize_usd(amt)
        clean_res[rid] = cleaned
    ex_m = data.get("exhausted_month")
    ex_r = data.get("exhausted_reason")
    if ex_m is not None and (not isinstance(ex_m, str) or not _MONTH_RE.fullmatch(ex_m)):
        raise ValueError("invalid codex free API ledger exhausted_month")
    if ex_r is not None and not isinstance(ex_r, str):
        raise ValueError("invalid codex free API ledger exhausted_reason")
    return {
        "version": 1,
        "month": month,
        "spent_usd": _quantize_usd(spent),
        "calls": int(calls),
        "exhausted_month": ex_m,
        "exhausted_reason": _sanitize_exhausted_code(ex_r) if ex_r is not None else None,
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


def _project_month_state(data: Dict[str, Any], now: float, now_month: str) -> Dict[str, Any]:
    """Pure integer-microdollar projection matching `_roll_and_reap`."""
    if not _MONTH_RE.fullmatch(now_month):
        raise ValueError(f"invalid UTC month: {now_month!r}")
    if now_month < data["month"]:
        raise ValueError(f"ledger month {data['month']} ahead of current UTC month {now_month}")
    if now_month > data["month"]:
        return {
            "month": now_month,
            "spent_micro": 0,
            "reserved_micro": 0,
            "spent_usd": 0.0,
            "reserved_usd": 0.0,
            "calls": 0,
            "exhausted": False,
            "exhausted_reason": None,
        }
    spent_micro = _to_micro(data["spent_usd"])
    reserved_micro = 0
    calls = int(data["calls"])
    for entry in data["reservations"].values():
        amt_micro = _to_micro(entry["amount_usd"])
        if now >= float(entry["expires_at"]) or _pid_dead(entry.get("pid")):
            spent_micro += amt_micro
            calls += 1
        else:
            reserved_micro += amt_micro
    exhausted = data.get("exhausted_month") == now_month
    return {
        "month": now_month,
        "spent_micro": spent_micro,
        "reserved_micro": reserved_micro,
        "spent_usd": _from_micro(spent_micro),
        "reserved_usd": _from_micro(reserved_micro),
        "calls": calls,
        "exhausted": exhausted,
        "exhausted_reason": data.get("exhausted_reason") if exhausted else None,
    }


def _roll_and_reap(data: Dict[str, Any], now: float, now_month: str) -> None:
    """Monotonically rolls forward UTC month or reaps dead/expired same-month reservations."""
    if not _MONTH_RE.fullmatch(now_month):
        raise ValueError(f"invalid UTC month: {now_month!r}")
    if now_month < data["month"]:
        raise ValueError(f"ledger month {data['month']} ahead of current UTC month {now_month}")
    if now_month > data["month"]:
        data["month"] = now_month
        data["spent_usd"] = 0.0
        data["calls"] = 0
        data["exhausted_month"] = None
        data["exhausted_reason"] = None
        data["reservations"] = {}
        return
    reservations = data["reservations"]
    spent_micro = _to_micro(data["spent_usd"])
    for rid in list(reservations.keys()):
        entry = reservations[rid]
        if now >= float(entry["expires_at"]) or _pid_dead(entry.get("pid")):
            reservations.pop(rid)
            spent_micro += _to_micro(entry["amount_usd"])
            data["calls"] = int(data["calls"]) + 1
    data["spent_usd"] = _from_micro(spent_micro)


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


def _cost_micro(
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    pricing: Dict[str, float],
    *,
    long_context: bool = False,
) -> int:
    if (
        type(input_tokens) is not int or input_tokens < 0
        or type(cached_tokens) is not int or cached_tokens < 0
        or type(output_tokens) is not int or output_tokens < 0
        or max(input_tokens, cached_tokens, output_tokens) > MAX_TOKENS_PER_FIELD
    ):
        raise ValueError("token usage out of safe range")
    cached = min(cached_tokens, input_tokens)
    uncached = input_tokens - cached
    mult = LONG_CONTEXT_MULTIPLIER if (long_context or input_tokens > LONG_CONTEXT_TOKENS) else 1.0
    in_rate = _to_micro(float(pricing["input_per_1m"]) * mult)
    cached_rate = _to_micro(float(pricing["cached_input_per_1m"]) * mult)
    out_rate = _to_micro(float(pricing["output_per_1m"]) * mult)
    total_scaled = uncached * in_rate + cached * cached_rate + output_tokens * out_rate
    if total_scaled == 0:
        return 0
    return (total_scaled + MICRO - 1) // MICRO


def _estimate_prompt_upper_tokens(prompt: Optional[str]) -> int:
    text = prompt or ""
    # Worst-case BPE bound: <= 1 token per UTF-8 byte + framing/reasoning overhead.
    return max(len(text.encode("utf-8", errors="replace")), 1) + PROMPT_OVERHEAD_TOKENS


def _plan_worst_case_call(
    prompt: Optional[str],
    pricing: Dict[str, float],
    max_output_tokens_limit: int,
    budget_micro: int,
) -> Tuple[Optional[int], Optional[int]]:
    """Computes `(worst_case_micro, effective_max_output_tokens)` guaranteed <= `budget_micro`."""
    prompt_upper = _estimate_prompt_upper_tokens(prompt)
    long_ctx = prompt_upper > LONG_CONTEXT_TOKENS
    worst_in_rate = max(float(pricing["input_per_1m"]), float(pricing["cached_input_per_1m"]))
    worst_in_pricing = {**pricing, "input_per_1m": worst_in_rate}
    in_micro = _cost_micro(prompt_upper, 0, 0, worst_in_pricing, long_context=long_ctx)
    out_budget = budget_micro - in_micro
    if out_budget <= 0:
        return None, None
    mult = LONG_CONTEXT_MULTIPLIER if long_ctx else 1.0
    out_rate_micro = max(1, _to_micro(float(pricing["output_per_1m"]) * mult))
    affordable_out = (out_budget * MICRO) // out_rate_micro
    eff_out = min(int(max_output_tokens_limit), affordable_out)
    if eff_out < MIN_OUTPUT_TOKENS:
        return None, None
    out_micro = _cost_micro(0, 0, eff_out, pricing, long_context=long_ctx)
    worst_micro = in_micro + out_micro
    if worst_micro > budget_micro:
        return None, None
    return worst_micro, eff_out


def is_relay_armed(*, readonly: bool = False, is_high_risk_review: bool = False) -> Tuple[bool, Optional[str]]:
    """Checks whether direct read-only Codex free-API relay is armed and allowed."""
    if not readonly:
        return False, "OpenAI Responses API 免费接力仅支持只读任务 (--readonly)"
    cfg, cfg_err = load_config()
    if cfg is None:
        return False, cfg_err
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, "高风险审查默认禁止使用纯文本 Responses API 接力（可在 codex_free_api.allow_high_risk_review 开启）"
    ready, cred_err = probe_credential_ready(cfg)
    if not ready:
        return False, cred_err
    return True, None


def reserve(
    model: str,
    timeout_seconds: int = 1800,
    *,
    prompt: str = "",
    effort: Optional[str] = None,
    readonly: bool = False,
    is_high_risk_review: bool = False,
    cfg: Optional[FreeAPIConfig] = None,
    now: Optional[float] = None,
) -> Tuple[Optional[FreeAPIReservation], Optional[str]]:
    """Atomically computes worst-case cost bound, clamps output tokens, and reserves monthly cap."""
    if not readonly:
        return None, "OpenAI Responses API 免费接力仅支持只读任务 (--readonly)"
    if cfg is None:
        cfg, cfg_err = load_config()
    else:
        cfg_err = None
    if cfg is None:
        return None, cfg_err or "未开启 codex_free_api 自动接力"
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return None, "当前配置禁止高风险审查使用 OpenAI Responses API 免费接力"

    effective_model = cfg.model or str(model or "gpt-5.4")
    effort_err = validate_effort_for_responses(effective_model, effort, is_high_risk_review=is_high_risk_review)
    if effort_err is not None:
        return None, effort_err

    key, key_err = load_api_key(cfg)
    if key is None:
        return None, key_err

    effective_pricing = pricing_for_model(effective_model, cfg.pricing_override)
    cap_micro = _to_micro(cfg.monthly_cap_usd)
    per_call_cap_micro = _to_micro(cfg.per_call_reserve_usd)
    ttl = max(int(timeout_seconds or 1800) + 120, 600)

    def _op(ledger_path: Path):
        moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
        month = _current_utc_month(moment)
        data = _read_ledger_unlocked(ledger_path, month)
        _roll_and_reap(data, moment, month)
        if data.get("exhausted_month") == month:
            _write_ledger_atomic(ledger_path, data)
            why = data.get("exhausted_reason") or "quota_exceeded"
            return None, f"本月 Codex 免费 API 额度已耗尽（{month} 锁定停用，次月 UTC 1 日重置）：{why}"

        spent_micro = _to_micro(data["spent_usd"])
        reserved_micro = sum(_to_micro(item["amount_usd"]) for item in data["reservations"].values())
        remaining_micro = max(0, cap_micro - spent_micro - reserved_micro)
        avail_micro = min(remaining_micro, per_call_cap_micro)

        worst_micro, eff_max_out = _plan_worst_case_call(
            prompt, effective_pricing, cfg.max_output_tokens, avail_micro
        )
        if worst_micro is None or eff_max_out is None:
            _write_ledger_atomic(ledger_path, data)
            return None, (
                f"本月 Codex 免费 API 软上限或单次预算不足（本月已用 ${_from_micro(spent_micro):.2f} + "
                f"在途保留 ${_from_micro(reserved_micro):.2f}，可用 ${_from_micro(avail_micro):.4f} / "
                f"上限 ${cfg.monthly_cap_usd:.2f}，无法覆盖最坏情况输入与最低 {MIN_OUTPUT_TOKENS} 输出 token）"
            )

        worst_usd = _from_micro(worst_micro)
        rid = uuid.uuid4().hex
        data["reservations"][rid] = {
            "amount_usd": worst_usd,
            "pid": os.getpid(),
            "started_at": moment,
            "expires_at": moment + ttl,
            "model": effective_model,
        }
        _write_ledger_atomic(ledger_path, data)
        return (
            FreeAPIReservation(
                id=rid,
                api_key=key,
                amount_usd=worst_usd,
                month=month,
                cap_usd=cfg.monthly_cap_usd,
                model=effective_model,
                pricing=effective_pricing,
                max_output_tokens=eff_max_out,
            ),
            None,
        )

    try:
        return _locked_ledger_op(_op)
    except Exception as exc:
        return None, f"Codex 免费 API 账本异常（fail closed，拒绝消费）：{exc}"


def extract_responses_usage(resp_json: Any) -> Optional[Dict[str, int]]:
    """Extracts validated integer token usage from a Responses API JSON payload."""
    if not isinstance(resp_json, dict):
        return None
    usage = resp_json.get("usage")
    if not isinstance(usage, dict):
        return None
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    details = usage.get("input_tokens_details")
    cached_tok = 0
    if details is not None:
        if not isinstance(details, dict):
            return None
        cached_tok = details.get("cached_tokens", 0)
    if (
        type(in_tok) is not int or in_tok < 0 or in_tok > MAX_TOKENS_PER_FIELD
        or type(out_tok) is not int or out_tok < 0 or out_tok > MAX_TOKENS_PER_FIELD
        or type(cached_tok) is not int or cached_tok < 0 or cached_tok > MAX_TOKENS_PER_FIELD
    ):
        return None
    return {
        "input_tokens": in_tok,
        "cached_input_tokens": min(cached_tok, in_tok),
        "output_tokens": out_tok,
    }


def extract_responses_text(resp_json: Any) -> str:
    """Extracts assistant text from an OpenAI Responses API JSON payload."""
    if not isinstance(resp_json, dict):
        return ""
    parts = []
    output_items = resp_json.get("output")
    if isinstance(output_items, list):
        for item in output_items:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                    txt = block.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
    if parts:
        return "\n".join(parts)
    direct = resp_json.get("output_text")
    return direct if isinstance(direct, str) else ""


def detect_api_quota_exhausted(
    *,
    http_code: int,
    raw_body: str = "",
    err_text: str = "",
    resp_json: Any = None,
) -> Tuple[bool, Optional[str]]:
    """Detects OpenAI API billing/hard-limit exhaustion ONLY from structured error objects or plain-text HTTP != 200 failures."""
    parsed_dict = resp_json if isinstance(resp_json, dict) else None
    if parsed_dict is None and isinstance(raw_body, str) and raw_body.strip():
        try:
            maybe = json.loads(raw_body)
        except ValueError:
            maybe = None
        if isinstance(maybe, dict):
            parsed_dict = maybe

    candidates = []
    if parsed_dict is not None:
        err_obj = parsed_dict.get("error")
        if not isinstance(err_obj, dict):
            return False, None
        for field in ("code", "type", "message"):
            val = err_obj.get(field)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    elif http_code != 200:
        for raw_text in (raw_body, err_text):
            if isinstance(raw_text, str) and raw_text.strip():
                try:
                    parsed = json.loads(raw_text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    err_obj = parsed.get("error")
                    if not isinstance(err_obj, dict):
                        continue
                    for field in ("code", "type", "message"):
                        val = err_obj.get(field)
                        if isinstance(val, str) and val.strip():
                            candidates.append(val.strip())
                else:
                    candidates.append(raw_text[:2000])
    else:
        return False, None

    for text in candidates:
        for rx, canonical in _CANONICAL_EXHAUSTION_RULES:
            if rx.search(text):
                return True, canonical
    return False, None


def estimate_cost_usd(usage: Dict[str, int], pricing: Dict[str, float]) -> float:
    return _from_micro(
        _cost_micro(
            usage["input_tokens"],
            usage.get("cached_input_tokens", 0),
            usage["output_tokens"],
            pricing,
        )
    )


def call_responses_api(
    reservation: FreeAPIReservation,
    prompt: str,
    *,
    effort: Optional[str] = None,
    timeout: int = 180,
) -> Dict[str, Any]:
    """Executes a single non-retried POST to OpenAI Responses API without touching env/sandbox."""
    from makewand.providers.api_client import _make_http_request

    payload: Dict[str, Any] = {
        "model": reservation.model,
        "input": prompt,
        "store": False,
        "max_output_tokens": reservation.max_output_tokens,
    }
    if (
        isinstance(effort, str)
        and effort.lower() in _REASONING_EFFORTS
        and _REASONING_MODEL_RE.match(reservation.model or "")
    ):
        payload["reasoning"] = {"effort": effort.lower()}

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {reservation.api_key}",
        "User-Agent": "makewand-responses-client/1.0",
    }
    code, raw, err = _make_http_request(
        OPENAI_RESPONSES_URL,
        headers,
        payload,
        timeout=timeout,
        stream=False,
        max_retries=0,
    )
    resp_json: Any = None
    if isinstance(raw, str) and raw.strip():
        try:
            resp_json = json.loads(raw)
        except ValueError:
            resp_json = None

    usage = extract_responses_usage(resp_json)
    exhausted, exhausted_code = detect_api_quota_exhausted(
        http_code=code, raw_body=raw or "", err_text=str(err or ""), resp_json=resp_json
    )

    if code != 200:
        return {
            "ok": False,
            "text": "",
            "error": err if err else f"OpenAI Responses API returned status {code}",
            "http_code": code,
            "usage": usage,
            "quota_exhausted": exhausted,
            "exhausted_code": exhausted_code,
        }

    if not isinstance(resp_json, dict):
        return {
            "ok": False,
            "text": "",
            "error": "JSON parse error: invalid OpenAI Responses API payload",
            "http_code": code,
            "usage": None,
            "quota_exhausted": exhausted,
            "exhausted_code": exhausted_code,
        }

    status = resp_json.get("status")
    err_obj = resp_json.get("error")
    text = extract_responses_text(resp_json)
    if err_obj is not None or status in ("failed", "cancelled", "incomplete") or (status is not None and status != "completed"):
        detail = err_obj.get("message") if isinstance(err_obj, dict) and err_obj.get("message") else f"status={status or 'error'}"
        return {
            "ok": False,
            "text": text,
            "error": f"OpenAI Responses API 未完成 ({detail})",
            "http_code": code,
            "usage": usage,
            "quota_exhausted": exhausted,
            "exhausted_code": exhausted_code,
        }
    if not text.strip():
        return {
            "ok": False,
            "text": "",
            "error": "OpenAI Responses API 未返回有效正文",
            "http_code": code,
            "usage": usage,
            "quota_exhausted": False,
            "exhausted_code": None,
        }

    return {
        "ok": True,
        "text": text,
        "error": None,
        "http_code": code,
        "usage": usage,
        "quota_exhausted": False,
        "exhausted_code": None,
    }


def settle(
    reservation: FreeAPIReservation,
    *,
    launched: bool,
    call_succeeded: bool = False,
    usage: Optional[Dict[str, int]] = None,
    quota_exhausted: bool = False,
    exhausted_code: Optional[str] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Settles a reservation after API execution (or releases it when unlaunched)."""
    fallback_month = reservation.month
    exhausted = bool(quota_exhausted)
    sanitized_code = _sanitize_exhausted_code(exhausted_code) if exhausted else None
    charged_micro = _to_micro(reservation.amount_usd) if launched else 0

    try:
        if not launched:
            charged_micro = 0
        elif usage is not None:
            est_micro = _cost_micro(
                usage["input_tokens"],
                usage.get("cached_input_tokens", 0),
                usage["output_tokens"],
                reservation.pricing,
            )
            reserve_micro = _to_micro(reservation.amount_usd)
            charged_micro = est_micro if call_succeeded else max(est_micro, reserve_micro)
        else:
            charged_micro = _to_micro(reservation.amount_usd)
        charged = _from_micro(charged_micro)

        def _op(ledger_path: Path):
            moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
            month = _current_utc_month(moment)
            data = _read_ledger_unlocked(ledger_path, month)
            still_active = reservation.id in data["reservations"]
            own_entry = data["reservations"].pop(reservation.id, None)
            _roll_and_reap(data, moment, month)
            spent_micro = _to_micro(data["spent_usd"])
            if launched:
                if data["month"] > reservation.month:
                    spent_micro += charged_micro
                    data["calls"] = int(data["calls"]) + 1
                elif own_entry is not None or still_active:
                    spent_micro += charged_micro
                    data["calls"] = int(data["calls"]) + 1
                else:
                    extra_micro = max(0, charged_micro - _to_micro(reservation.amount_usd))
                    if extra_micro > 0:
                        spent_micro += extra_micro
            data["spent_usd"] = _from_micro(spent_micro)
            # Only a call reserved in the active month may lock the active month.
            if exhausted and reservation.month == data["month"]:
                data["exhausted_month"] = data["month"]
                if sanitized_code:
                    data["exhausted_reason"] = sanitized_code
            _write_ledger_atomic(ledger_path, data)
            return {
                "ok": True,
                "month": data["month"],
                "spent_usd": float(data["spent_usd"]),
                "cap_usd": reservation.cap_usd,
                "charged_usd": charged,
                "calls": int(data["calls"]),
                "exhausted": data.get("exhausted_month") == data["month"],
                "exhausted_reason": data.get("exhausted_reason"),
                "usage": usage,
            }

        return _locked_ledger_op(_op)
    except Exception as exc:
        err_msg = str(exc).strip() or type(exc).__name__
        return {
            "ok": False,
            "month": fallback_month,
            "spent_usd": None,
            "cap_usd": reservation.cap_usd,
            "charged_usd": _from_micro(charged_micro),
            "exhausted": exhausted,
            "exhausted_reason": sanitized_code,
            "error": err_msg,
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
    cred_ready, cred_err = probe_credential_ready(cfg)
    ledger_path = _config.CONFIG_DIR / LEDGER_FILENAME
    try:
        data = _read_ledger_unlocked(ledger_path, month)
        proj = _project_month_state(data, moment, month)
    except Exception as exc:
        return {
            "enabled": True,
            "cred_ready": cred_ready,
            "cred_error": cred_err,
            "month": month,
            "cap_usd": cfg.monthly_cap_usd,
            "ledger_error": str(exc).strip() or type(exc).__name__,
        }
    cap_micro = _to_micro(cfg.monthly_cap_usd)
    rem_micro = max(0, cap_micro - proj["spent_micro"] - proj["reserved_micro"])
    return {
        "enabled": True,
        "cred_ready": cred_ready,
        "cred_error": cred_err,
        "month": proj["month"],
        "spent_usd": proj["spent_usd"],
        "reserved_usd": proj["reserved_usd"],
        "cap_usd": cfg.monthly_cap_usd,
        "remaining_usd": _from_micro(rem_micro),
        "calls": proj["calls"],
        "exhausted": proj["exhausted"],
        "exhausted_reason": proj["exhausted_reason"],
    }


def can_relay_hint(
    *,
    readonly: bool = False,
    is_high_risk_review: bool = False,
    now: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Read-only routing check: True when direct Responses API relay is armed and can afford a minimal call."""
    if not readonly:
        return False, None
    cfg, _ = load_config()
    if cfg is None:
        return False, None
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, None
    cred_ready, _ = probe_credential_ready(cfg)
    if not cred_ready:
        return False, None
    moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    month = _current_utc_month(moment)
    try:
        data = _read_ledger_unlocked(_config.CONFIG_DIR / LEDGER_FILENAME, month)
        proj = _project_month_state(data, moment, month)
    except Exception:
        return False, None
    if proj["exhausted"]:
        return False, None
    cap_micro = _to_micro(cfg.monthly_cap_usd)
    remaining_micro = max(0, cap_micro - proj["spent_micro"] - proj["reserved_micro"])
    avail_micro = min(remaining_micro, _to_micro(cfg.per_call_reserve_usd))
    pricing = pricing_for_model(cfg.model, cfg.pricing_override)
    min_worst_micro, _ = _plan_worst_case_call("", pricing, cfg.max_output_tokens, avail_micro)
    if min_worst_micro is None:
        return False, None
    return True, f"本月余 ${_from_micro(remaining_micro):.2f} / 上限 ${cfg.monthly_cap_usd:.2f}"
