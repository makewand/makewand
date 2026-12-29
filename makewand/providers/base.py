"""
Base provider execution runner with process-group isolation, non-blocking streaming, and rigorous timeout cleanup.
"""

import os
import io
import sys
import time
import signal
import shutil
import codecs
import math
import selectors
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional, Tuple, Dict, List, Union

MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MB output guardrail
MAX_STREAM_QUEUE_BYTES = 256 * 1024


class ProviderAPIRelay:
    """One policy and route-reporting boundary for subscription API fallbacks."""

    def __init__(self, provider, *, color, **request):
        self.provider = provider
        self.color = color
        self.request = request

    @property
    def available(self):
        from makewand.config import api_relay_available
        from makewand.execution_runtime import current_context
        if current_context().get("review_dispatch") is not None:
            return False
        return api_relay_available(self.provider)

    def unavailable(self, reason, hint):
        from makewand.config import api_relay_blocked_note
        return f"{reason} ({api_relay_blocked_note(self.provider) or hint})"

    def __call__(self, notice, *, cwd):
        from makewand.config import c
        from makewand.providers.api_client import call_api_chat
        from makewand.usage import note_dispatch_route
        from makewand.workflow import provider_outcome
        if not self.available:
            return False, None, self.unavailable("API 接力不可用", "未配置 API Key")
        print(c(notice, self.color), file=sys.stderr)
        note_dispatch_route("api")
        # cwd may have been normalized during a CLI attempt before its quota
        # refusal. Use the caller's current value, as the former closures did.
        return provider_outcome(call_api_chat(provider=self.provider, cwd=cwd, **self.request))


_STREAM_WRITER = (
    "import os\n"
    "while True:\n"
    " data = os.read(0, 65536)\n"
    " if not data: break\n"
    " while data:\n"
    "  written = os.write(1, data)\n"
    "  data = data[written:]\n"
)


class ProcessExecutionError(str):
    """String-compatible runner evidence; never derived from model output."""
    def __new__(cls, message, status):
        value = super().__new__(cls, message)
        value.execution_status = status
        return value


class CapturedStderr(str):
    """A process's stderr text; `apart` is False when stream mode merged it into stdout."""
    def __new__(cls, text, apart=True):
        value = super().__new__(cls, text)
        value.apart = apart
        return value


def stderr_captured_apart(stderr, stream: bool) -> bool:
    """Whether run_subprocess kept stderr apart from stdout for this result.

    run_subprocess says so itself (CapturedStderr). For other runners and test
    doubles the historical contract holds: stream mode merges stderr into stdout.
    """
    apart = getattr(stderr, "apart", None)
    return not stream if apart is None else bool(apart)


def is_process_timeout(error):
    """Timeout evidence belongs to the runner, never partial model output."""
    import re
    return (getattr(error, "execution_status", None) == "TIMEOUT"
            or isinstance(error, str) and re.fullmatch(r"Command timed out after [0-9.]+ seconds", error) is not None)


def model_process_failure(engine, code, output, stderr=None, exception=None, readonly=False):
    """A local process exit cannot establish a remote model's final outcome.

    Call this only after explicit configuration/quota/auth rejection handling.
    Spawn errors are known preflight failures; an admitted process's generic
    nonzero termination is unknown, including positive exit codes and stderr.
    """
    from makewand.execution_contract import ExecutionResult
    status = getattr(exception, "execution_status", None)
    if status is None and is_process_timeout(exception):
        status = "TIMEOUT"  # compatibility with runner fixtures/older callers
    status = status or "UNKNOWN"
    if getattr(exception, "sandbox_startup", False):
        return ExecutionResult(
            False, output, str(exception), status="FAILED", engine=engine,
            readonly=readonly, outcome_known=True, error_kind="sandbox_startup",
        )
    # Keep useful stderr on generic exits without treating its text as proof of
    # remote completion. Timeout/spawn evidence takes precedence over stderr.
    memory_kill = getattr(exception, "memory_kill", None)
    if memory_kill:
        # The runner knows what killed the process; what the provider printed last follows.
        error = "\n".join(part for part in (str(exception), str(stderr or "").strip()) if part)
    else:
        error = (exception or stderr) if status in ("TIMEOUT", "FAILED") else (stderr or exception)
    error = error or f"{engine} returned exit code {code}"
    if status == "UNKNOWN":
        # Keep what the CLI printed, so an uncatalogued refusal can be found later.
        from makewand import cli_failure_log
        if memory_kill:
            cli_failure_log.record_message(engine, "memory", exception)
        else:
            cli_failure_log.record(engine, code, stderr)
    return ExecutionResult(False, output, str(error), status=status, engine=engine,
        readonly=readonly, outcome_known=status == "FAILED",
        error_kind="deadline" if status == "TIMEOUT" else "process_start" if status == "FAILED" else "process_exit")

def killed_for_memory(code, error):
    """Whether the provider process itself was killed and its sandbox scope recorded a memory
    kill. Its stderr may still hold a line from a recovered retry ("rate limited ... attempt 1"):
    such a run is not read as a refusal. A run that went on after a child was killed and ended
    with its own exit code is classified as usual."""
    return bool(getattr(error, "memory_kill", None)) and (code < 0 or code in (128 + signal.SIGKILL, 128 + signal.SIGTERM))


_SANDBOX_WRAPPER_BINS = frozenset({"systemd-run", "prlimit", "nice", "ionice"})


def _is_bwrap_command(cmd) -> bool:
    """True when cmd invokes bubblewrap (bwrap) directly or under trusted resource-limit wrappers."""
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return False
    idx = 0
    n = len(cmd)
    while idx < n:
        name = os.path.basename(str(cmd[idx]))
        if name == "bwrap":
            # sandbox.wrap_bwrap appends the command with no "--" before it.
            return True
        if name not in _SANDBOX_WRAPPER_BINS:
            return False
        idx += 1
        if name in ("systemd-run", "prlimit"):
            # Skip wrapper flags until '--' separating wrapper from the wrapped command.
            while idx < n and str(cmd[idx]) != "--":
                idx += 1
            if idx >= n:
                return False
            idx += 1  # consume '--'
        elif name == "nice":
            while idx < n and str(cmd[idx]).startswith("-"):
                tok = str(cmd[idx])
                idx += 1
                if tok in ("-n", "--adjustment") and idx < n:
                    idx += 1
        elif name == "ionice":
            while idx < n and str(cmd[idx]).startswith("-"):
                tok = str(cmd[idx])
                idx += 1
                if tok in ("-c", "-n", "--class", "--classdata") and idx < n:
                    idx += 1
    return False


_BWRAP_PREEXEC_PREFIXES = (
    "bwrap: Can't ",
    "bwrap: setting up uid map",
    "bwrap: No permissions",
    "bwrap: execvp ",
    "bwrap: Creating new namespace failed",
)


def _bwrap_startup_error(cmd, ret, merge_stderr, stdout_bytes, stderr_bytes):
    """Return a typed sandbox-startup ProcessExecutionError when bwrap itself failed before exec."""
    if ret != 1 or merge_stderr or not _is_bwrap_command(cmd):
        return None
    if stdout_bytes:
        return None
    err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    lines = [line.strip() for line in err_text.splitlines() if line.strip()]
    if (1 <= len(lines) <= 3
            and all(line.startswith("bwrap: ") for line in lines)
            and any(line.startswith(_BWRAP_PREEXEC_PREFIXES) for line in lines)):
        err = ProcessExecutionError(err_text, "FAILED")
        err.sandbox_startup = True
        return err
    return None


def _with_memory_kill(error, cmd, ret):
    """The runner's error for a nonzero exit, saying so when the sandbox scope the command ran
    in recorded a memory kill (sandbox.sandbox_scope_memory_kill). The outcome stays what it was:
    the model may have run before the process was killed."""
    signal_exit = ret < 0 or ret in (128 + signal.SIGKILL, 128 + signal.SIGTERM)
    try:
        from makewand.sandbox import sandbox_scope_memory_kill
        found = sandbox_scope_memory_kill(cmd, attempts=3 if signal_exit else 1)
    except Exception:  # noqa: BLE001 - a diagnosis never changes a result
        return error
    if not found:
        return error
    kind, memory = found
    if kind == "kernel":
        setting = "MUSE_MEM" if "--slice=muse" in cmd else "MAKEWAND_SANDBOX_MEMORY_MAX"
        text = (f"沙箱达到内存上限（MemoryMax={memory}），内核杀掉了沙箱里的进程（systemd 日志有记录）；"
                f"进程以退出码 {ret} 结束，模型是否已经运行不确定。要给沙箱更多内存，设 {setting}。")
    else:
        text = (f"主机内存紧张，systemd-oomd 杀掉了沙箱里的进程（systemd 日志有记录）；"
                f"进程以退出码 {ret} 结束，模型是否已经运行不确定。")
    noted = ProcessExecutionError(text, getattr(error, "execution_status", "UNKNOWN"))
    noted.memory_kill = kind
    return noted


def safe_which(bin_name: str, cwd: Optional[Union[str, Path]] = None) -> Optional[str]:
    """Resolve an executable binary safely without searching cwd on Windows.

    Aligns with Go 1.19+ exec.ErrDot behavior by refusing to execute binaries
    located in the current working directory or relative to it.
    """
    raw = os.fspath(bin_name)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    clean_entries = []
    cwd_resolved = Path(cwd).resolve() if cwd else None
    for entry in path_entries:
        if not entry or entry == ".":
            continue
        try:
            entry_p = Path(entry).resolve()
            if cwd_resolved and entry_p.is_relative_to(cwd_resolved):
                continue
        except (ValueError, RuntimeError):
            pass
        clean_entries.append(entry)
    clean_path = os.pathsep.join(clean_entries)

    resolved = shutil.which(raw, path=clean_path)
    if resolved:
        try:
            resolved_p = Path(resolved).resolve()
            if cwd_resolved and resolved_p.is_relative_to(cwd_resolved):
                return None
        except (ValueError, RuntimeError):
            pass
    if cwd_resolved:
        is_abs = Path(raw).is_absolute() or bool(os.path.splitdrive(raw)[0])
        if not is_abs:
            candidates = [cwd_resolved / raw]
            if not raw.lower().endswith((".exe", ".cmd", ".bat", ".com")):
                candidates.extend(cwd_resolved / f"{raw}{ext}" for ext in (".exe", ".cmd", ".bat"))
            for cand in candidates:
                if cand.is_file() and (not resolved or Path(resolved).resolve() == cand.resolve()):
                    return None
    return resolved


def check_cli_installed(bin_name: str, cwd: Optional[Union[str, Path]] = None) -> bool:
    return safe_which(bin_name, cwd=cwd) is not None

def kill_process_tree(proc: subprocess.Popen, timeout_grace: float = 0.3):
    """
    Terminates this runner's new-session process group, even after its leader exits.
    Descendants that deliberately leave that process group require a stronger
    sandbox/cgroup boundary and are not covered by process-group cleanup.
    """
    if proc is None:
        return
    if os.name == "nt":
        job = getattr(proc, "_makewand_job", None)
        if job is not None:
            job.terminate()
        else:
            # Only pre-assignment spawn cleanup reaches this fallback. Native
            # execution is started suspended and must join its job first.
            proc.kill()
        try:
            proc.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            pass
        return
    # Every process created below uses start_new_session=True: its initial PGID
    # is its PID. Looking up the leader after poll()/wait() would lose the group
    # when that leader has exited but children still hold its pipes or keep running.
    pgid = proc.pid

    # Step 1: SIGTERM to process group
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
    else:
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            pass

    # Wait grace period
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_grace:
        if proc.poll() is not None:
            break
        time.sleep(0.05)

    # Step 2: SIGKILL to process group to ensure child and grandchildren terminate
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
    else:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass

    try:
        proc.wait(timeout=0.3)
    except Exception:
        pass


_scope_local = threading.local()
_active_scopes: Dict[str, "RaceCancellationScope"] = {}
_scopes_lock = threading.Lock()


class RaceCancellationScope:
    """Thread-scoped process group manager for Winner-Take-All fast cancellation."""
    def __init__(self, scope_id: str):
        self.scope_id = scope_id
        self.cancel_event = threading.Event()
        self.procs: List[subprocess.Popen] = []
        self.lock = threading.Lock()

    def register_proc(self, proc: subprocess.Popen):
        if proc is None:
            return
        with self.lock:
            self.procs.append(proc)
            if self.cancel_event.is_set():
                kill_process_tree(proc)

    def unregister_proc(self, proc: subprocess.Popen):
        if proc is None:
            return
        with self.lock:
            if proc in self.procs:
                self.procs.remove(proc)

    def cancel(self):
        """Immediately send SIGTERM to all registered processes and set cancel event."""
        self.cancel_event.set()
        with self.lock:
            for proc in list(self.procs):
                try:
                    if os.name == "nt":
                        kill_process_tree(proc)
                    else:
                        pgid = proc.pid
                        if pgid is not None:
                            try:
                                os.killpg(pgid, signal.SIGTERM)
                            except (ProcessLookupError, OSError):
                                pass
                        else:
                            try:
                                proc.terminate()
                            except (ProcessLookupError, OSError):
                                pass
                except Exception:
                    pass


def get_current_contestant_scope() -> Optional[RaceCancellationScope]:
    return getattr(_scope_local, "current", None)


def run_subprocess(
    cmd,
    timeout: int = 180,
    cwd: Optional[str] = None,
    input_text: Optional[str] = None,
    stream: bool = False,
    print_prefix: str = "",
    pass_fds: tuple = (),
    preexec_fn: Optional[Callable[[], None]] = None,
    extra_env: Optional[dict] = None,
    separate_stderr: bool = False,
    evidence_protocol: bool = False,
) -> Tuple[int, str, str, Optional[str]]:
    """
    Executes a command with one deadline and a shared raw stdout/stderr byte limit.
    Pipe reads and stdin writes are non-blocking, including partial output lines.
    FD-backed stream display uses a killable writer process and a fixed-size
    queue; blocking consumers cannot stop the parent deadline loop. Exact built-in
    StringIO is also supported; arbitrary Python write callbacks are refused.
    Cleanup has a bounded termination grace after the deadline. Bytes already
    written cannot be undone; uninterruptible kernel I/O is not a hard-real-time
    cancellation guarantee.
    Stream mode merges stderr into stdout unless `separate_stderr` is set: then
    both are displayed live (stderr whole lines at a time) and captured apart,
    so a caller can tell the CLI's own stderr lines from the answer on stdout.
    Native Windows (windows_process) honours the same contract. The returned
    stderr is a CapturedStderr (see stderr_captured_apart).
    Returns: (returncode, stdout, stderr, exception_or_timeout_msg)
    """
    def observe(code, out, output_timing=None):
        from makewand.execution_runtime import current_context
        evidence = current_context().get("_evidence")
        if evidence is not None:
            evidence["process_exit_code"] = code
            if output_timing is not None:
                evidence["process_output"] = output_timing
            if evidence_protocol:
                from makewand.execution_evidence import protocol
                protocol(evidence, out)
                evidence["source"] = "private_home+cli_json" if "private_home" in evidence["source"] else "cli_json"

    if os.name == "nt":
        from makewand.windows_process import run_windows_subprocess
        result = run_windows_subprocess(cmd, timeout, cwd, input_text, stream, print_prefix, pass_fds,
                                      output_limit=MAX_OUTPUT_BYTES, stream_queue_limit=MAX_STREAM_QUEUE_BYTES,
                                      separate_stderr=separate_stderr, extra_env=extra_env)
        observe(result[0], result[1])
        return result
    scope = get_current_contestant_scope()
    merge_stderr = stream and not separate_stderr
    if scope and scope.cancel_event.is_set():
        return -1, "", CapturedStderr("", not merge_stderr), ProcessExecutionError("Command cancelled by competitor win", "CANCELLED")
    proc = None
    selector = None
    cleaned_group = False
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    total_bytes = 0
    launched_at = first_output_at = last_output_at = None
    decoders = {name: codecs.getincrementaldecoder("utf-8")(errors="replace") for name in ("stdout", "stderr")} if stream else None
    pending_stderr = []  # an unfinished stderr line, displayed once complete
    display_target = sys.stdout
    display_proc = None
    display_queue = bytearray()
    display_finalized = False
    cleaned_display = False

    def cleanup_group():
        nonlocal cleaned_group
        if proc is not None and not cleaned_group:
            cleaned_group = True
            kill_process_tree(proc)

    def cleanup_display():
        nonlocal cleaned_display
        if display_proc is not None and not cleaned_display:
            cleaned_display = True
            kill_process_tree(display_proc)

    def close_pipe(pipe):
        if pipe is None or pipe.closed:
            return
        if selector is not None:
            try:
                selector.unregister(pipe)
            except KeyError:
                pass
        if pipe is not None and not pipe.closed:
            pipe.close()

    def display(data, *, source="stdout", final=False):
        nonlocal display_proc, display_finalized
        if decoders is None:
            return
        if display_finalized:
            return
        if final:
            text = (decoders["stdout"].decode(data, final=True) + "".join(pending_stderr)
                    + decoders["stderr"].decode(b"", final=True))
            pending_stderr.clear()
            display_finalized = True
        elif source == "stderr":
            # Whole stderr lines only, so a CLI message is not cut into the answer.
            joined = "".join(pending_stderr) + decoders["stderr"].decode(data)
            cut = joined.rfind("\n") + 1
            text = joined[:cut]
            pending_stderr[:] = [joined[cut:]] if cut < len(joined) else []
        else:
            text = decoders["stdout"].decode(data)
        if text:
            text = text.replace("\n", f"\n{print_prefix} ") if print_prefix else text
            if type(display_target) is io.StringIO:
                display_target.write(text)
                return
            if display_proc is None:
                try:
                    target_fd = display_target.fileno()
                except (AttributeError, OSError, ValueError) as error:
                    raise RuntimeError("Stream display requires a file descriptor or built-in StringIO") from error
                # Fixed code only, no task/account environment or workspace loading.
                # This process owns the potentially blocking output write; it can
                # be terminated without changing the caller's stdout flags.
                display_proc = subprocess.Popen(
                    [sys.executable, "-I", "-u", "-c", _STREAM_WRITER],
                    stdin=subprocess.PIPE, stdout=target_fd, stderr=subprocess.DEVNULL,
                    bufsize=0, start_new_session=True, env={"PATH": os.defpath}, cwd="/"
                )
                os.set_blocking(display_proc.stdin.fileno(), False)
            encoded = text.encode(getattr(display_target, "encoding", None) or "utf-8", errors="replace")
            if len(display_queue) + len(encoded) > MAX_STREAM_QUEUE_BYTES:
                raise RuntimeError(f"Stream display exceeded its {MAX_STREAM_QUEUE_BYTES}-byte queue limit")
            display_queue.extend(encoded)
            if display_proc.stdin not in selector.get_map():
                selector.register(display_proc.stdin, selectors.EVENT_WRITE, "display")

    def result(code, error=None, *, flush_display=True):
        if flush_display:
            display(b"", final=True)
        out = captured["stdout"].decode("utf-8", errors="replace")
        err = captured["stderr"].decode("utf-8", errors="replace")
        if not stream:  # Preserve the former text-mode universal-newline behavior.
            out = out.replace("\r\n", "\n").replace("\r", "\n")
            err = err.replace("\r\n", "\n").replace("\r", "\n")
        # Sizes and timing only, so a run that hit its deadline shows where it went quiet.
        timing = None
        if launched_at is not None:
            now = time.monotonic()
            timing = dict(stdout_bytes=len(captured["stdout"]), stderr_bytes=len(captured["stderr"]),
                          runtime_seconds=round(now - launched_at, 3),
                          first_output_seconds=None if first_output_at is None else round(first_output_at - launched_at, 3),
                          silent_seconds=round(now - (last_output_at or launched_at), 3))
        observe(code, out, timing)
        return code, out, CapturedStderr(err, not merge_stderr), error

    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Command timeout must be finite and positive")
        popen_kwargs = {"pass_fds": pass_fds} if pass_fds else {}
        if preexec_fn is not None and os.name != "nt":
            popen_kwargs["preexec_fn"] = preexec_fn
        deadline = time.monotonic() + timeout
        sub_env = os.environ.copy()
        sub_env["NoDefaultCurrentDirectoryInExePath"] = "1"
        if extra_env:
            sub_env.update({str(k): str(v) for k, v in extra_env.items()})
        popen_kwargs["env"] = sub_env
        if isinstance(cmd, (list, tuple)) and cmd:
            safe_exe = safe_which(cmd[0], cwd=cwd)
            if safe_exe:
                cmd = [safe_exe, *cmd[1:]]
        from makewand.execution_runtime import provider_process_lease
        provider_process_lease("launch")
        proc = subprocess.Popen(
            cmd,
            shell=isinstance(cmd, str),
            # An inherited stdin that never closes makes `codex exec` wait for EOF until the deadline.
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            text=False,
            bufsize=0,
            cwd=cwd,
            start_new_session=True,
            **popen_kwargs
        )
        launched_at = time.monotonic()
        provider_process_lease("worker", proc.pid, deadline)
        if scope:
            scope.register_proc(proc)
        selector = selectors.DefaultSelector()
        for name, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if pipe is not None:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
        payload = memoryview(input_text.encode("utf-8") if isinstance(input_text, str) else input_text or b"")
        input_offset = 0
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(), False)
            if payload:
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                close_pipe(proc.stdin)

        while True:
            if scope and scope.cancel_event.is_set():
                cleanup_group()
                return result(-1, ProcessExecutionError("Command cancelled by competitor win", "CANCELLED"),
                              flush_display=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                provider_finished = proc.poll() is not None
                cleanup_group()
                if provider_finished and display_proc is not None:
                    return result(-1, ProcessExecutionError("Stream display did not finish before the command deadline", "UNKNOWN"),
                                  flush_display=False)
                return result(-1, ProcessExecutionError(f"Command timed out after {timeout} seconds", "TIMEOUT"),
                              flush_display=False)

            if display_proc is not None and display_proc.poll() is not None:
                if display_proc.returncode or not display_proc.stdin.closed:
                    raise RuntimeError("Stream display process ended before output was complete")

            ret = proc.poll()
            if ret is not None:
                cleanup_group()
                close_pipe(proc.stdin)
                if not any(key.data in ("stdout", "stderr") for key in selector.get_map().values()):
                    display(b"", final=True)
                    if display_proc is not None and not display_queue:
                        close_pipe(display_proc.stdin)
                    if display_proc is None or display_proc.poll() is not None:
                        error = _bwrap_startup_error(cmd, ret, merge_stderr, captured["stdout"], captured["stderr"]) if ret else None
                        if error is None and ret:
                            error = ProcessExecutionError(f"Command returned exit code {ret}", "UNKNOWN")
                        if ret:
                            error = _with_memory_kill(error, cmd, ret)
                        return result(ret, error)

            for key, _ in selector.select(timeout=min(0.05, remaining)):
                if key.data == "display":
                    try:
                        written = os.write(key.fd, display_queue[:65536])
                    except (BlockingIOError, InterruptedError):
                        continue
                    del display_queue[:written]
                    if not display_queue:
                        selector.unregister(key.fileobj)
                    continue
                if key.data == "stdin":
                    try:
                        input_offset += os.write(key.fd, payload[input_offset:input_offset + 65536])
                    except (BrokenPipeError, ConnectionResetError):
                        close_pipe(key.fileobj)
                    except (BlockingIOError, InterruptedError):
                        continue
                    else:
                        if input_offset == len(payload):
                            close_pipe(key.fileobj)
                    continue

                try:
                    chunk = os.read(key.fd, min(65536, MAX_OUTPUT_BYTES - total_bytes + 1))
                except (BlockingIOError, InterruptedError):
                    continue
                if not chunk:
                    close_pipe(key.fileobj)
                    continue
                available = MAX_OUTPUT_BYTES - total_bytes
                accepted = chunk[:available]
                last_output_at = time.monotonic()
                if first_output_at is None:
                    first_output_at = last_output_at
                captured[key.data].extend(accepted)
                total_bytes += len(accepted)
                display(accepted, source=key.data)
                if len(chunk) > available:
                    cleanup_group()
                    return result(-1, ProcessExecutionError(
                        f"Command output exceeded shared {MAX_OUTPUT_BYTES}-byte stdout/stderr limit", "UNKNOWN"),
                                  flush_display=False)

    except KeyboardInterrupt:
        raise
    except Exception as e:
        cleanup_group()
        return result(-1, ProcessExecutionError(str(e), "UNKNOWN" if proc is not None else "FAILED"),
                      flush_display=False)
    finally:
        if scope and proc is not None:
            scope.unregister_proc(proc)
        cleanup_group()
        from makewand.execution_runtime import provider_process_lease
        try:
            if proc is None:
                provider_process_lease("launch_failed")
            elif proc.poll() is not None:
                provider_process_lease("stopped")
        finally:
            cleanup_display()
            if selector is not None:
                selector.close()
            if proc is not None:
                for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None), getattr(proc, "stdin", None)):
                    if pipe and not getattr(pipe, "closed", True):
                        try:
                            pipe.close()
                        except Exception:
                            pass
            if display_proc is not None and not display_proc.stdin.closed:
                display_proc.stdin.close()
