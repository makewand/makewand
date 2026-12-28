"""
Muse Code provider adapter (Meta subscription / Muse interactive coding agent).
"""

import os
import re
from typing import Tuple, Optional, List
from makewand.config import c, COLOR_PURPLE
from makewand.providers.base import ProviderAPIRelay, run_subprocess, model_process_failure, is_process_timeout, stderr_captured_apart, killed_for_memory

def parse_muse_quota(output: str, stderr: Optional[str] = None) -> Tuple[bool, str, Optional[str]]:
    """Login prompts and limit refusals Muse Code prints itself
    (health.CLI_MESSAGE_CATALOG["muse"]); a "429" or "rate limit" elsewhere in
    the transcript ("429 passed", "line 429", "added a rate limit") is task
    content. `stderr` is passed when the streams were captured apart."""
    from makewand.health import find_cli_messages, extract_reset_phrase
    found = find_cli_messages("muse", ("auth", "quota", "rate"), output, stderr)
    if "auth" in found:
        return True, "未登录或需配置凭据 (运行 'muse login' 或在 ~/.config/muse/env 中配置 META_API_KEY)", "需登录授权"
    # A retry's rate limit may print first; only the quota line knows when the subscription resets.
    line = found.get("quota") or found.get("rate")
    if line is not None:
        if re.search(r"\bapi error 402\b", line, re.IGNORECASE):
            # Meta refuses the whole account until its billing is settled; no reset time exists.
            return True, "Meta 账单验证未通过 (402 billing_error)，账单处理好之前整个 Muse 订阅不可用", "待重置"
        reset_time = extract_reset_phrase(line)
        if reset_time:
            return True, f"Meta 订阅额度耗尽或频次受限 ({reset_time})", reset_time
        return True, "Meta 订阅额度耗尽或频次受限", "待重置"
    return False, "", None


def muse_model_refusal(output: str, stderr: Optional[str] = None) -> Optional[str]:
    """The model Muse Code says it does not offer to this account, from the error it ends with:
    model `<name>` does not exist or you lack access. No model ran. `stderr` as in parse_muse_quota."""
    from makewand.health import cli_model_refusal
    refused = cli_model_refusal("muse", output, stderr)
    return None if refused is None else refused[0]

def _is_dbus_systemd_available() -> bool:
    """Checks whether user-level systemd / D-Bus session bus is functional."""
    import shutil
    if not shutil.which("systemd-run"):
        return False

    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if addr:
        if addr.startswith("unix:path="):
            sock_path = addr.split("unix:path=", 1)[1].split(",", 1)[0]
            if not os.path.exists(sock_path):
                return False
    else:
        bus_path = f"/run/user/{os.getuid()}/bus"
        if not os.path.exists(bus_path):
            return False
    return True

def is_muse_guard_installed() -> bool:
    """Detects whether muse-guard egress filter is active or configured on the system."""
    import shutil
    if os.path.exists("/etc/nftables-muse-guard.nft") or os.path.exists("/etc/systemd/system/muse-guard.service"):
        return True
    if shutil.which("systemctl"):
        try:
            import subprocess
            res = subprocess.run(
                ["systemctl", "is-active", "--quiet", "muse-guard"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False

def detect_muse_guard(muse_bin: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """
    Detects whether muse is wrapped by muse-guard (enforcing muse.slice cgroup and proxy).
    Returns (is_guard, real_bin_path).
    """
    import shutil
    if not muse_bin:
        muse_bin = shutil.which("muse") or "muse"

    real_bin = os.environ.get("MUSE_REAL_BIN")
    is_guard = False

    if os.path.isfile(muse_bin):
        try:
            with open(muse_bin, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read(4096)
                if "muse-guard" in content or "muse.slice" in content:
                    is_guard = True
                    if not real_bin:
                        match = re.search(r'REAL=["\']?([^"\'\n]+)["\']?', content)
                        if match:
                            candidate_real = match.group(1).strip()
                            candidate_real = os.path.expanduser(candidate_real.replace("$HOME", "~"))
                            if os.path.isfile(candidate_real) and os.access(candidate_real, os.X_OK):
                                real_bin = candidate_real
        except Exception:
            pass

    if not is_guard and is_muse_guard_installed():
        is_guard = True

    return is_guard, real_bin

def verify_muse_guard() -> Tuple[bool, str]:
    """
    Verifies that muse-guard egress control is active and muse.slice is running.
    Fails closed if the guard is not verified, unless MUSE_ALLOW_UNGUARDED=1.
    """
    if os.environ.get("MUSE_ALLOW_UNGUARDED") == "1":
        return True, ""
    import shutil
    import subprocess
    if not shutil.which("systemctl"):
        return False, "系统未找到 systemctl，无法确保 muse.slice / muse-guard 出网管控生效"
    try:
        subprocess.run(
            ["systemctl", "--user", "start", "muse.slice"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except Exception:
        pass
    try:
        res = subprocess.run(
            ["systemctl", "is-active", "--quiet", "muse-guard"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if res.returncode != 0:
            return False, "muse-guard 出网管控服务未运行 (systemctl is-active muse-guard 返回非 0)"
    except Exception as e:
        return False, f"检查 muse-guard 状态异常: {e}"
    return True, ""

def get_muse_executable(sandboxed: bool = False) -> Tuple[str, List[str]]:
    """
    Resolves the muse binary path and extra flags.
    When wrapped by muse-guard and running under a sandbox where systemd-run cannot be
    called inside the sandbox, directly invokes the real underlying binary while the
    outer caller places the execution into muse.slice.
    Never passes --disable-sandbox by default (#runtime-host-1).
    """
    import shutil

    muse_bin = shutil.which("muse") or "muse"
    is_guard, real_bin = detect_muse_guard(muse_bin)

    if not real_bin:
        candidates = [
            os.environ.get("MUSE_REAL_BIN"),
            os.path.expanduser("~/.local/libexec/muse-bin/muse"),
        ]
        for cand in candidates:
            if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                real_bin = cand
                break

    if sandboxed and is_guard and real_bin:
        return real_bin, []

    return muse_bin, []

def execute_muse_task(
    prompt: str,
    cwd: Optional[str] = None,
    timeout: int = 300,
    tier: str = "standard",
    model: Optional[str] = None,
    effort: Optional[str] = None,
    stream: bool = False,
    readonly: bool = False,
    repo_root: Optional[str] = None,
    repo_trust: str = "trusted",
    allow_network: bool = True
) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Dispatches task to Muse Code.
    If readonly=True, omits --yolo bypass flag.
    If repo_root is provided, wraps execution in bubblewrap with transparent repo_root bind-mount.
    """
    from makewand.health import find_cli_messages, load_status_cache, record_engine_limit
    from makewand.sandbox import (
        is_bwrap_available,
        SandboxConfigError, ProviderStartupError,
        verify_writable_sandbox_or_authorized,
    )
    from makewand.git_helper import find_git_root
    # Untrusted repo enforcement
    if repo_trust == "untrusted":
        allow_network = False
        if not is_bwrap_available():
            return False, None, "不可信仓库 (--repo-trust=untrusted) 强制要求 Bubblewrap 物理沙箱隔离，未检测到 bwrap，拒绝执行"
        if not readonly:
            return False, None, "不可信仓库 (--repo-trust=untrusted) 仅允许只读审计与分析，禁止执行写入或修改任务"

    cache = load_status_cache()
    from makewand.config import has_subscription_configured
    from makewand.usage import note_dispatch_route

    relay = ProviderAPIRelay(
        "muse", color=COLOR_PURPLE, prompt=prompt, model=model, tier=tier, stream=stream,
        timeout=timeout, role="reviewer" if readonly else "coder",
        repo_trust=repo_trust, readonly=readonly,
    )

    # If subscription is limited or missing, fallback to API
    if not has_subscription_configured("muse"):
        if relay.available:
            return relay("[Makewand -> Muse] (纯 API 模式) 派发任务至 Meta API...", cwd=cwd)
        return False, None, relay.unavailable("未找到 Muse CLI 订阅", "未配置 META_API_KEY")

    if cache.get("muse", {}).get("status") == "needs_auth" and relay.available:
        return relay("[Makewand -> Muse] 订阅不可用或受限，无缝自动降级为 Meta API 模式接力执行...", cwd=cwd)

    # A stored "limited" status is a reminder (model_quota.before_cli_launch prints
    # it): only the provider's own answer or a current official reading stops or
    # relays a launch.

    # Normalize cwd and repo_root to ensure sandbox is never bypassed
    if not cwd:
        cwd = os.getcwd()
    cwd = os.path.realpath(cwd)

    if not repo_root:
        repo_root = find_git_root(cwd) or cwd
    repo_root = os.path.realpath(repo_root)

    # Fail-closed enforcement: if writable, sandbox is mandatory unless explicitly authorized
    host_auth_source = None
    if not readonly:
        ok, host_auth_source, err = verify_writable_sandbox_or_authorized("muse", repo_trust=repo_trust)
        if not ok:
            return False, None, err

    import shutil
    raw_muse_bin = shutil.which("muse") or "muse"
    is_guard, _ = detect_muse_guard(raw_muse_bin)

    # If muse-guard is detected, enforce egress self-check (fail closed)
    if is_guard:
        guard_ok, guard_reason = verify_muse_guard()
        if not guard_ok:
            return False, None, f"Muse 出网管控自检失败 (fail-closed): {guard_reason} (如需临时跳过请设 MUSE_ALLOW_UNGUARDED=1)"

    sandboxed = is_bwrap_available()
    muse_bin, extra_flags = get_muse_executable(sandboxed=sandboxed)

    cmd = [muse_bin, "exec", "--no-session-log"]
    for flag in extra_flags:
        if flag not in cmd:
            cmd.append(flag)
    if not readonly:
        cmd.append("--yolo")
    else:
        cmd.extend(["--trust-workspace", "--disable-approval", "--disable-write"])
    if cwd:
        cmd.extend(["--workspace", str(cwd)])
    from makewand.discovery import get_provider_model_tier, normalize_provider_effort
    resolved = get_provider_model_tier("muse", tier) if not (model and effort) else {}
    target_model = model or resolved.get("model")
    if target_model and target_model != "default":
        cmd.extend(["--model", target_model])
    target_effort = normalize_provider_effort("muse", effort or resolved.get("effort"))
    if target_effort and target_effort != "none":
        cmd.extend(["--reasoning-effort", target_effort])

    p_file = None
    p_dir = None
    try:
        if len(prompt.encode("utf-8")) > 32 * 1024:
            import tempfile
            p_dir = tempfile.mkdtemp(prefix="makewand-muse-")
            p_file = os.path.join(p_dir, "prompt.txt")
            with open(p_file, "w", encoding="utf-8") as pf:
                pf.write(prompt)
            cmd.extend(["--prompt-file", str(p_file)])
        else:
            cmd.append(prompt)

        from makewand.model_quota import before_cli_launch, review_launch_refusal
        quota_refusal = before_cli_launch('muse', target_model, relay=relay, cwd=cwd, effort=target_effort)
        if quota_refusal is not None:
            return quota_refusal

        from makewand.sandbox import provider_sandbox_launch, SandboxUnavailableError
        from makewand.execution_runtime import mark_provider_invocation
        # muse-guard confines muse in its own slice; it then carries the limits itself.
        from makewand.sandbox import _trusted_system_binary
        systemd_run = _trusted_system_binary("systemd-run")
        use_muse_slice = bool(systemd_run) and is_guard and _is_dbus_systemd_available()
        launch_prefix = []
        if use_muse_slice:
            from makewand.sandbox import _limits_probe, _systemd_scope_usable, sandbox_scope_options
            scope_ok = _systemd_scope_usable(systemd_run)  # learns OOMPolicy=continue and --expand-environment=no
            if not scope_ok and _limits_probe.get("expand_environment") is None:
                return ProviderStartupError(
                    "无法确认 systemd-run 参数原样传递（--expand-environment=no），已拒绝在 muse.slice 下启动 Muse（fail-closed）"
                ).as_result("muse", readonly)
            muse_mem = os.environ.get("MUSE_MEM", "16G")
            launch_prefix = [
                systemd_run, "--user", "--scope", "--quiet",
                "--slice=muse", "--collect", *sandbox_scope_options(),
                "-p", f"MemoryMax={muse_mem}",
                "-p", "MemorySwapMax=0",
                "-p", f"TasksMax={os.environ.get('MAKEWAND_SANDBOX_TASKS_MAX', '512')}",
                "--",
            ]
        try:
            with provider_sandbox_launch(
                "muse", cmd, cwd,
                readonly=readonly,
                repo_root=repo_root,
                repo_trust=repo_trust,
                allow_network=allow_network,
                extra_ro_binds=[p_file] if p_file else None,
                host_auth_source=host_auth_source,
                apply_limits=not use_muse_slice,
                command_prefix=launch_prefix,
            ) as launch:
                from makewand.execution_runtime import current_context
                if current_context().get("review_dispatch") is not None and launch.sandboxed:
                    # The model catalog is Muse's own cache file. Whether the sandbox reads the
                    # same copy the host validated against is a reminder: the model and effort
                    # are passed explicitly and checked below (review_launch_refusal).
                    from makewand.discovery import muse_review_uses_sandbox_profile
                    from makewand.model_quota import remind
                    home = getattr(launch, "home", None)
                    if not muse_review_uses_sandbox_profile():
                        remind("muse", "沙箱使用默认数据目录，和当前自定义目录里的模型目录可能不同；"
                                       "型号和推理档已按指定值传入，以 Muse 实际答复为准")
                    elif home is None or not home.muse_review_snapshot_is_current():
                        remind("muse", "沙箱里的模型目录快照和本机当前目录不一致（目录可能刚更新）；"
                                       "型号和推理档已按指定值传入，以 Muse 实际答复为准")
                exec_cmd = launch.cmd
                import sys
                print(c(f"[Makewand -> Muse] 派发任务 (Tier: {tier}, Meta Provider)...", COLOR_PURPLE), file=sys.stderr)
                refusal = review_launch_refusal("muse", target_model, target_effort)
                if refusal is not None:
                    return refusal
                note_dispatch_route("cli")
                mark_provider_invocation()
                code, out, err, ex = run_subprocess(
                    exec_cmd,
                    timeout=timeout,
                    cwd=cwd,
                    stream=stream,
                    print_prefix=c("[Muse Live]", COLOR_PURPLE),
                    pass_fds=launch.pass_fds,
                    extra_env=launch.env,
                    separate_stderr=True,
                )
        except SandboxUnavailableError as exc:
            return False, None, str(exc)
        except SandboxConfigError as exc:
            if isinstance(exc, ProviderStartupError):
                return exc.as_result("muse", readonly)
            return False, None, f"Muse 沙箱构建失败，拒绝执行 (fail closed): {exc}"
    finally:
        if p_file and os.path.exists(p_file):
            try:
                os.unlink(p_file)
            except Exception:
                pass
        if p_dir and os.path.exists(p_dir):
            try:
                import shutil
                shutil.rmtree(p_dir, ignore_errors=True)
            except Exception:
                pass
    apart = stderr_captured_apart(err, stream)
    combined = f"{out}\n{err}" if apart else out

    if code == 0:
        return True, out, None

    if is_process_timeout(ex) or code < 0 or killed_for_memory(code, ex):
        return model_process_failure("muse", code, combined, err, ex, readonly)

    is_limited, reason, resets = parse_muse_quota(out, err if apart else None)
    if is_limited:
        # Meta's quota window covers the whole subscription: muse-wonder-full-1.0 and muse-wonder-1.0
        # were refused with the same reset. A rate limit may still be one model's.
        whole_subscription = "quota" in find_cli_messages("muse", ("quota",), out, err if apart else None)
        billing_hold = 72 * 3600 if "billing_error" in str(reason or "") else None
        record_engine_limit("muse", reason, resets, model=None if whole_subscription else target_model, hold_seconds=billing_hold)
        if relay.available:
            return relay(f"[Makewand -> Muse] 订阅触发限流 ({reason})，无缝切换为 Meta API Key 模式接力执行...", cwd=cwd)
        return False, None, relay.unavailable(f"Muse Code 执行中检测到限制: {reason}", "可配置 META_API_KEY 实现自动接力")

    refused_model = muse_model_refusal(out, err if apart else None)
    if refused_model is not None:
        # Meta answered before any model ran: a known refusal of this model, not an unknown outcome.
        refused_model = refused_model or target_model
        reason = f"Meta 不向当前账号提供型号 {refused_model}（不存在或无权使用）"
        record_engine_limit("muse", reason, "待重置", model=refused_model, hold_seconds=7 * 86400)
        return False, None, f"Muse Code 拒绝了这次调用: {reason}"

    return model_process_failure("muse", code, combined, err, ex, readonly)
