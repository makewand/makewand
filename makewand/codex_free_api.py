"""Codex monthly free-API credit relay via direct read-only OpenAI Responses API.

Activates ONLY for read-only tasks after Codex subscription quota is exhausted
(and no reset credit restored it). Never touches global ``api_policy`` (which stays
``subscription_only``), never reads generic ``OPENAI_API_KEY`` / ``CODEX_API_KEY`` /
``OPENAI_BASE_URL``, and never passes the API key into a model sandbox.

The operator must still configure a hard monthly spend limit and disable
auto-recharge on OpenAI Platform as the server-side backstop; Makewand's local
monthly ledger acts as a fail-closed cap and per-call reservation guard.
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

OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
KEY_ENV = "MAKEWAND_CODEX_FREE_API_KEY"
KEY_FILE_ENV = "MAKEWAND_CODEX_FREE_API_KEY_FILE"
DEFAULT_KEY_REL = Path("credential-backups") / "codex" / "free-api-key"
LEDGER_FILENAME = "codex-free-api-ledger.json"
LOCK_FILENAME = "codex-free-api-ledger.json.lock"
MAX_LEDGER_BYTES = 1024 * 1024
MAX_KEY_BYTES = 4096
MIN_CAP_USD = 0.01
MAX_CAP_USD = 1000.0
MIN_RESERVE_USD = 0.01
DEFAULT_MAX_OUTPUT_TOKENS = 16384
MAX_OUTPUT_TOKENS_LIMIT = 128000
MAX_TOKENS_PER_FIELD = 10**12

_MONTH_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])\Z")
_REASONING_MODEL_RE = re.compile(r"^(?:gpt-[56]|o[1-9])", re.IGNORECASE)
_REASONING_EFFORTS = frozenset(("low", "medium", "high", "xhigh"))

# Conservative upper-bound fallback matches high-tier models (e.g. gpt-6.2-astra)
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
    ("gpt-5", {"input_per_1m": 5.0, "cached_input_per_1m": 1.25, "output_per_1m": 20.0}),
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
    "credit_balance_exhausted",
    "quota_exceeded",
})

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
            f"model={self.model!r}, api_key='[REDACTED]')"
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
    if cap is None or cap < MIN_CAP_USD or cap > MAX_CAP_USD:
        return None, f"codex_free_api.monthly_cap_usd 无效（须在 [{MIN_CAP_USD:g}, {MAX_CAP_USD:g}] 美元范围内）"
    reserve_raw = raw.get("per_call_reserve_usd")
    if reserve_raw is None:
        per_call = min(2.0, cap, max(MIN_RESERVE_USD, round(cap * 0.25, 4)))
    else:
        per_call = _positive_finite(reserve_raw)
        if per_call is None or per_call < MIN_RESERVE_USD or per_call > cap:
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
    if type(max_out_raw) is not int or max_out_raw < 1 or max_out_raw > MAX_OUTPUT_TOKENS_LIMIT:
        return None, f"codex_free_api.max_output_tokens 须为 [1, {MAX_OUTPUT_TOKENS_LIMIT}] 整数"

    key_override = os.environ.get(KEY_FILE_ENV) or raw.get("key_file")
    if key_override is not None:
        if not isinstance(key_override, str) or not key_override.strip():
            return None, "codex_free_api.key_file 无效"
        key_file = Path(key_override.strip()).expanduser()
    else:
        key_file = _config.CONFIG_DIR / DEFAULT_KEY_REL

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
            monthly_cap_usd=cap,
            per_call_reserve_usd=per_call,
            allow_high_risk_review=allow_hr_raw,
            key_file=key_file,
            pricing_override=pricing_override,
            model=model_override,
            max_output_tokens=max_out_raw,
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
        clean_res[rid] = dict(item)
    ex_m = data.get("exhausted_month")
    ex_r = data.get("exhausted_reason")
    if ex_m is not None and (not isinstance(ex_m, str) or not _MONTH_RE.fullmatch(ex_m)):
        raise ValueError("invalid codex free API ledger exhausted_month")
    if ex_r is not None and not isinstance(ex_r, str):
        raise ValueError("invalid codex free API ledger exhausted_reason")
    return {
        "version": 1,
        "month": month,
        "spent_usd": round(float(spent), 6),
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
    """Pure projection matching `_roll_and_reap` without mutating or writing disk."""
    if not _MONTH_RE.fullmatch(now_month):
        raise ValueError(f"invalid UTC month: {now_month!r}")
    if now_month < data["month"]:
        raise ValueError(f"ledger month {data['month']} ahead of current UTC month {now_month}")
    if now_month > data["month"]:
        return {
            "month": now_month,
            "spent_usd": 0.0,
            "reserved_usd": 0.0,
            "calls": 0,
            "exhausted": False,
            "exhausted_reason": None,
        }
    spent = float(data["spent_usd"])
    reserved = 0.0
    calls = int(data["calls"])
    for entry in data["reservations"].values():
        amt = float(entry["amount_usd"])
        if now >= float(entry["expires_at"]) or _pid_dead(entry.get("pid")):
            spent = round(spent + amt, 6)
            calls += 1
        else:
            reserved = round(reserved + amt, 6)
    exhausted = data.get("exhausted_month") == now_month
    return {
        "month": now_month,
        "spent_usd": round(spent, 6),
        "reserved_usd": round(reserved, 6),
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
    for rid in list(reservations.keys()):
        entry = reservations[rid]
        if now >= float(entry["expires_at"]) or _pid_dead(entry.get("pid")):
            reservations.pop(rid)
            data["spent_usd"] = round(float(data["spent_usd"]) + float(entry["amount_usd"]), 6)
            data["calls"] = int(data["calls"]) + 1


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


def is_relay_armed(*, readonly: bool = False, is_high_risk_review: bool = False) -> Tuple[bool, Optional[str]]:
    """Checks whether direct read-only Codex free-API relay is armed and allowed."""
    if not readonly:
        return False, "OpenAI Responses API 免费接力仅支持只读任务 (--readonly)"
    cfg, cfg_err = load_config()
    if cfg is None:
        return False, cfg_err
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, "高风险审查默认禁止使用纯文本 Responses API 接力（可在 codex_free_api.allow_high_risk_review 开启）"
    key, key_err = load_api_key(cfg)
    if key is None:
        return False, key_err
    return True, None


def reserve(
    model: str,
    timeout_seconds: int = 1800,
    *,
    readonly: bool = False,
    is_high_risk_review: bool = False,
    now: Optional[float] = None,
) -> Tuple[Optional[FreeAPIReservation], Optional[str]]:
    """Atomically checks monthly cap + reserves per_call_reserve_usd before launching."""
    if not readonly:
        return None, "OpenAI Responses API 免费接力仅支持只读任务 (--readonly)"
    cfg, cfg_err = load_config()
    if cfg is None:
        return None, cfg_err or "未开启 codex_free_api 自动接力"
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return None, "当前配置禁止高风险审查使用 OpenAI Responses API 免费接力"
    key, key_err = load_api_key(cfg)
    if key is None:
        return None, key_err

    effective_model = cfg.model or str(model or "gpt-5.4")
    effective_pricing = pricing_for_model(effective_model, cfg.pricing_override)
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
            "model": effective_model,
        }
        _write_ledger_atomic(ledger_path, data)
        return (
            FreeAPIReservation(
                id=rid,
                api_key=key,
                amount_usd=cfg.per_call_reserve_usd,
                month=month,
                cap_usd=cfg.monthly_cap_usd,
                model=effective_model,
                pricing=effective_pricing,
                max_output_tokens=cfg.max_output_tokens,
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
    """Detects OpenAI API billing/hard-limit exhaustion ONLY when the request failed."""
    failed = http_code != 200
    if isinstance(resp_json, dict):
        status = resp_json.get("status")
        if resp_json.get("error") is not None or status in ("failed", "cancelled", "incomplete"):
            failed = True
    if not failed:
        return False, None

    candidates = []
    if isinstance(resp_json, dict):
        err_obj = resp_json.get("error")
        if isinstance(err_obj, dict):
            for field in ("code", "type", "message"):
                val = err_obj.get(field)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
    for raw_text in (raw_body, err_text):
        if isinstance(raw_text, str) and raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                err_obj = parsed["error"]
                for field in ("code", "type", "message"):
                    val = err_obj.get(field)
                    if isinstance(val, str) and val.strip():
                        candidates.append(val.strip())
            candidates.append(raw_text[:2000])

    for text in candidates:
        for rx, canonical in _CANONICAL_EXHAUSTION_RULES:
            if rx.search(text):
                return True, canonical
    return False, None


def estimate_cost_usd(usage: Dict[str, int], pricing: Dict[str, float]) -> float:
    in_tok = int(usage["input_tokens"])
    cached_raw = int(usage.get("cached_input_tokens", 0))
    out_tok = int(usage["output_tokens"])
    if in_tok < 0 or cached_raw < 0 or out_tok < 0 or max(in_tok, cached_raw, out_tok) > MAX_TOKENS_PER_FIELD:
        raise ValueError("token usage out of safe range")
    cached = min(cached_raw, in_tok)
    uncached = in_tok - cached
    cost = (
        uncached * float(pricing["input_per_1m"])
        + cached * float(pricing["cached_input_per_1m"])
        + out_tok * float(pricing["output_per_1m"])
    ) / 1_000_000.0
    if not math.isfinite(cost) or cost < 0.0:
        raise ValueError("non-finite estimated cost")
    if cost == 0.0:
        return 0.0
    # Round UP to microdollar so non-zero token usage never collapses to $0.0.
    return math.ceil(cost * 1_000_000.0) / 1_000_000.0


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
    charged = reservation.amount_usd if launched else 0.0

    try:
        if not launched:
            charged = 0.0
        elif usage is not None:
            est = estimate_cost_usd(usage, reservation.pricing)
            charged = est if call_succeeded else max(est, reservation.amount_usd)
        else:
            charged = reservation.amount_usd

        def _op(ledger_path: Path):
            moment = datetime.now(timezone.utc).timestamp() if now is None else float(now)
            month = _current_utc_month(moment)
            data = _read_ledger_unlocked(ledger_path, month)
            still_active = reservation.id in data["reservations"]
            own_entry = data["reservations"].pop(reservation.id, None)
            _roll_and_reap(data, moment, month)
            if launched:
                if data["month"] > reservation.month:
                    # Settling in a newer UTC month than when reserved: never roll back month;
                    # charge conservatively against the current active month.
                    data["spent_usd"] = round(float(data["spent_usd"]) + charged, 6)
                    data["calls"] = int(data["calls"]) + 1
                elif own_entry is not None or still_active:
                    data["spent_usd"] = round(float(data["spent_usd"]) + charged, 6)
                    data["calls"] = int(data["calls"]) + 1
                else:
                    extra = max(0.0, round(charged - reservation.amount_usd, 6))
                    if extra > 0:
                        data["spent_usd"] = round(float(data["spent_usd"]) + extra, 6)
            if exhausted:
                data["exhausted_month"] = data["month"]
                if sanitized_code:
                    data["exhausted_reason"] = sanitized_code
            _write_ledger_atomic(ledger_path, data)
            return {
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
        return {
            "month": fallback_month,
            "spent_usd": None,
            "cap_usd": reservation.cap_usd,
            "charged_usd": charged,
            "exhausted": exhausted,
            "exhausted_reason": sanitized_code,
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
        proj = _project_month_state(data, moment, month)
    except Exception as exc:
        return {
            "enabled": True,
            "key_ready": key is not None,
            "key_error": key_err,
            "month": month,
            "cap_usd": cfg.monthly_cap_usd,
            "ledger_error": str(exc),
        }
    return {
        "enabled": True,
        "key_ready": key is not None,
        "key_error": key_err,
        "month": proj["month"],
        "spent_usd": proj["spent_usd"],
        "reserved_usd": proj["reserved_usd"],
        "cap_usd": cfg.monthly_cap_usd,
        "remaining_usd": max(0.0, round(cfg.monthly_cap_usd - proj["spent_usd"] - proj["reserved_usd"], 6)),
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
    """Read-only routing check: True when direct Responses API relay is armed and within cap."""
    if not readonly:
        return False, None
    cfg, _ = load_config()
    if cfg is None:
        return False, None
    if is_high_risk_review and not cfg.allow_high_risk_review:
        return False, None
    key, _ = load_api_key(cfg)
    if key is None:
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
    if proj["spent_usd"] + proj["reserved_usd"] + cfg.per_call_reserve_usd > cfg.monthly_cap_usd + 1e-9:
        return False, None
    rem = max(0.0, cfg.monthly_cap_usd - proj["spent_usd"] - proj["reserved_usd"])
    return True, f"本月余 ${rem:.2f} / 上限 ${cfg.monthly_cap_usd:.2f}"
