"""Process-safe admission ledger for bounded model task dispatches.

Reservations count attempted Makewand dispatches, including failures. Vendor
CLI internal turns and token usage remain separately measured or unknown.
"""
import copy
import json
import math
import errno
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from contextlib import contextmanager
from makewand import accounting_files, filelock, layered_budget, account_leases, ledger_compaction, ledger_registry, shared_capacity


class BudgetError(RuntimeError):
    pass


class BudgetDeadlineError(BudgetError):
    pass


class ConcurrencyBusyError(BudgetError):
    """A known, uncharged capacity refusal; catch before BudgetError."""


class BudgetCancelledError(BudgetError):
    """Admission was cancelled before a provider started."""


class BudgetConfigError(BudgetError):
    """Invalid admission configuration, not exhausted call capacity."""


class LeaseWaitConfigError(BudgetConfigError):
    """An invalid MAKEWAND_LEASE_WAIT_SECONDS."""


_LEASE_WAIT_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def lease_wait_seconds(deadline_monotonic=None, capacity_policy=None):
    value = os.environ.get("MAKEWAND_LEASE_WAIT_SECONDS")
    if not value:
        return capacity_policy["wait_seconds"] if capacity_policy else 30
    try:
        value = value.strip(" \t\r\n\v\f")
        if not _LEASE_WAIT_DECIMAL.fullmatch(value):
            raise ValueError()
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0 or seconds * 1e9 >= 2**63:
            raise ValueError()
        return min(seconds, capacity_policy["wait_seconds"]) if capacity_policy else seconds
    except ValueError as error:
        raise LeaseWaitConfigError("MAKEWAND_LEASE_WAIT_SECONDS must be a finite nonnegative decimal fitting int64 nanoseconds") from error


MAX_LEDGER_BYTES = 16 * 1024 * 1024


def _reject_nonfinite_json(_):
    raise BudgetError("model call budget contains a nonfinite JSON number")


def _admission_deadline():
    from makewand.execution_runtime import current_context
    return current_context().get("_deadline_monotonic")


@contextmanager
def _ledger(budget_file=None, max_model_calls=None, lock_deadline=None, migrate=True, admission=False, auto_layered=False):
    """Lock, read and validate the ledger. Without migrate, opening it writes nothing:
    a lifetime ledger is not converted and a tighter maximum is not persisted."""
    value = budget_file or os.environ.get("MAKEWAND_CALL_BUDGET_FILE")
    if not value and layered_budget.enabled():
        value = layered_budget.default_path()
    use_layered = layered_budget.enabled() or auto_layered
    if not value:
        if max_model_calls is not None or os.environ.get("MAKEWAND_MAX_MODEL_CALLS"):
            raise BudgetError("model call maximum requires a shared ledger path")
        yield None, None
        return
    if lock_deadline is not None and time.monotonic() >= lock_deadline:
        # As Go's transaction gate: an already expired transaction does no I/O.
        raise BudgetDeadlineError("execution deadline expired while acquiring the model call budget")
    with accounting_files.pin(value) as path:
        descriptor = path.open(path.lock_name, create=True, writable=True)
        path.lock_fd = descriptor
        acquired = False
        # Accounting/cleanup uses its own bounded deadline after cancellation.
        lock_deadline = time.monotonic() + 5 if lock_deadline is None else lock_deadline
        try:
            while True:
                if admission:
                    _check_admission_cancelled()
                try:
                    filelock.flock(descriptor, filelock.LOCK_EX | filelock.LOCK_NB)
                    acquired = True
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK) and getattr(error, "winerror", None) not in (33, 158):
                        raise
                # The deadline bounds waiting for another holder, not this
                # call's own I/O: a free lock is taken (as in Go's lockSidecar).
                if time.monotonic() >= lock_deadline:
                    raise BudgetDeadlineError("execution deadline expired while acquiring the model call budget")
                time.sleep(min(.01, max(0, lock_deadline - time.monotonic())))
            path.assert_named(path.lock_name, descriptor)
            try:
                ledger_fd = path.open(path.name)
            except FileNotFoundError:
                limit = int(max_model_calls if max_model_calls is not None else os.environ.get("MAKEWAND_MAX_MODEL_CALLS", "1000" if use_layered else "0"))
                if limit <= 0 and not use_layered:
                    raise BudgetError("model call budget requires a positive maximum")
                data = {"schema": 1, "maximum": limit, "attempts": []}
                if use_layered:
                    layered_budget.initialize(data)
            else:
                with os.fdopen(ledger_fd, "rb") as stream:
                    raw = stream.read(MAX_LEDGER_BYTES + 1)
                    if len(raw) > MAX_LEDGER_BYTES:
                        raise BudgetError("model call budget ledger exceeds 16 MiB")
                data = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite_json)
            _validate(data)
            ledger_compaction.compact(data)
            if migrate and layered_budget.enabled() and "scopes" not in data:
                legacy = data["maximum"]
                layered_budget.initialize(data)
                data["legacy_maximum"] = legacy
                data["legacy_used"] = _charged(data)
                _save(path, data)
            maximum = data["maximum"] if "scopes" in data else _maximum(data, max_model_calls)
            if migrate and maximum < data["maximum"]:
                data["maximum"] = maximum
                _save(path, data)
            yield path, data
        finally:
            if acquired:
                filelock.flock(descriptor, filelock.LOCK_UN)
            os.close(descriptor)


def _validate(data):
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or type(data.get("maximum")) is not int or not 0 < data["maximum"] <= 9223372036854775807
            or not isinstance(data.get("attempts"), list)):
        raise BudgetError("invalid model call budget ledger")
    if type(data.get("archived_used", 0)) is not int or not 0 <= data.get("archived_used", 0) <= 9223372036854775807:
        raise BudgetError("invalid archived call count")
    account_leases.validate(data)
    identifiers = set()
    for entry in data["attempts"]:
        if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                or not entry["id"] or entry["id"] in identifiers):
            raise BudgetError("invalid model call budget attempts")
        identifiers.add(entry["id"])
        finished = entry.get("finished_at")
        if finished is not None and (type(finished) not in (int, float) or not math.isfinite(finished) or finished < 0):
            raise BudgetError("invalid attempt finish timestamp")
    holds = data.get("holds", {})
    if not isinstance(holds, dict):
        raise BudgetError("invalid model call capacity holds")
    for lease, hold in holds.items():
        if (not isinstance(lease, str) or not lease or not isinstance(hold, dict)
                or type(hold.get("remaining")) is not int or not 0 <= hold["remaining"] <= 9223372036854775807
                or isinstance(hold.get("expires_at"), bool)
                or not isinstance(hold.get("expires_at"), (int, float))
                or (isinstance(hold["expires_at"], int) and abs(hold["expires_at"]) > 9223372036854775807)
                or not math.isfinite(hold["expires_at"])):
            raise BudgetError("invalid model call capacity hold")
        created = hold.get("created_at", 0)  # absent in holds written before they were dated
        if (isinstance(created, bool) or not isinstance(created, (int, float))
                or (isinstance(created, int) and created > 9223372036854775807)
                or not math.isfinite(created) or created < 0):
            raise BudgetError("invalid model call capacity hold creation time")

    if "scopes" in data:
        layered_budget.validate(data)


def _charged(data):
    return data.get("archived_used", 0) + sum(e.get("status") != "released" for e in data["attempts"])


def _maximum(data, max_model_calls=None):
    configured = max_model_calls if max_model_calls is not None else os.environ.get("MAKEWAND_MAX_MODEL_CALLS", data["maximum"])
    if isinstance(configured, bool):
        raise BudgetError("model call maximum must be a positive integer")
    configured = int(configured)
    if configured <= 0:
        raise BudgetError("model call maximum must be a positive integer")
    return min(data["maximum"], configured)


def _active_holds(data):
    now = layered_budget.effective_clock(data)
    holds = data.get("holds", {})
    expired = [lease for lease, hold in holds.items() if hold["expires_at"] <= now]
    for lease in expired:
        del holds[lease]
    return holds


def _save(path, data):
    ledger_compaction.compact(data)
    encoded = (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_LEDGER_BYTES:
        raise BudgetError("model call budget ledger exceeds 16 MiB")
    path.save(encoded, path.lock_fd)


def reserve(engine, tier, model=None, readonly=False, *, lease_id=None, task_id=None,
            stage="provider", account_ref=None, api_policy="subscription_only",
            budget_file=None, max_model_calls=None, deadline_monotonic=None, pending=False,
            wait_for_capacity=True, working_directory=None, caller=None, retry_approved=False,
            _auto_layered=False):
    if caller is not None:
        from makewand.outcome_ledger import CALLERS
        if not isinstance(caller, str) or caller not in CALLERS:
            raise BudgetConfigError("invalid caller metadata")
    if type(retry_approved) is not bool:
        raise BudgetConfigError("invalid retry approval metadata")
    deadline_monotonic = _admission_deadline() if deadline_monotonic is None else deadline_monotonic
    capacity_policy = shared_capacity.policy()
    ticket_id = uuid.uuid4().hex
    wait_seconds = lease_wait_seconds(deadline_monotonic, capacity_policy)
    now = time.monotonic()
    wait_until = now + wait_seconds if wait_for_capacity else now
    if deadline_monotonic is not None:
        remaining = max(0, deadline_monotonic - now)
        # Host policy leaves two thirds of the remaining budget for execution.
        latest = now + remaining / 3 if capacity_policy else deadline_monotonic - min(1, remaining / 2)
        wait_until = min(wait_until, latest)
    from makewand.providers.base import get_current_contestant_scope
    scope = get_current_contestant_scope()
    refusal = None
    try:
        reservation = _reserve_wait(engine, tier, model, readonly, lease_id=lease_id, task_id=task_id,
            stage=stage, account_ref=account_ref, api_policy=api_policy, budget_file=budget_file,
            max_model_calls=max_model_calls, deadline_monotonic=deadline_monotonic, pending=pending,
            capacity_policy=capacity_policy, ticket_id=ticket_id, wait_until=wait_until, scope=scope,
            working_directory=working_directory, caller=caller, retry_approved=retry_approved,
            _auto_layered=_auto_layered)
    except (ConcurrencyBusyError, BudgetDeadlineError) as error:
        refusal = error
        raise
    finally:
        shared_capacity.cancel(ticket_id, capacity_policy)
        if capacity_policy and refusal is not None:
            # After cancel, so writing this line never keeps the ticket queued ahead of others.
            shared_capacity.record_wait("model", engine, time.monotonic() - now, False, refusal)
    if capacity_policy:
        try:
            shared_capacity.record_wait("model", engine, time.monotonic() - now, True)
        except BaseException:
            # An interrupt here: the caller never receives this reservation, so no transport started.
            _abandon_capacity_reservation(reservation, budget_file, max_model_calls)
            raise
    return reservation


def _reserve_wait(engine, tier, model, readonly, *, capacity_policy, ticket_id, wait_until, scope, working_directory, **kwargs):
    delay, next_report = .05, 0
    busy_error = None
    while True:
        _check_admission_cancelled()
        try:
            transaction = dict(kwargs)
            if capacity_policy:
                # Never hold the host gate indefinitely waiting for a private
                # ledger. Failed short transactions retry outside both locks.
                lock_deadline = time.monotonic() + min(5, max(1, wait_until - time.monotonic()))
                if kwargs["deadline_monotonic"] is not None:
                    lock_deadline = min(lock_deadline, kwargs["deadline_monotonic"])
                transaction["deadline_monotonic"] = lock_deadline
            try:
                with shared_capacity.admission(capacity_policy, engine, kwargs["account_ref"], kwargs["budget_file"],
                        kwargs["task_id"], ticket_id, transaction["deadline_monotonic"], working_directory,
                        readonly=readonly) as gate:
                    return _reserve_once(engine, tier, model, readonly, capacity_gate=gate,
                                         capacity_policy=capacity_policy, **transaction)
            except BudgetDeadlineError as error:
                if capacity_policy and (kwargs["deadline_monotonic"] is None or time.monotonic() < kwargs["deadline_monotonic"]):
                    raise ConcurrencyBusyError("shared capacity transaction busy; no call admitted") from error
                raise
        except BudgetDeadlineError as error:
            if busy_error is not None:
                raise busy_error from error
            raise
        except ConcurrencyBusyError as error:
            busy_error = error
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                raise
            if capacity_policy and time.monotonic() >= next_report:
                shared_capacity.report_busy(error)
                next_report = time.monotonic() + shared_capacity.WAIT_REPORT_SECONDS
            # _reserve_once has exited _ledger: never sleep holding the lock.
            if scope is None:
                time.sleep(min(delay, remaining))
            else:
                scope.cancel_event.wait(min(delay, remaining))
            _check_admission_cancelled()
            delay = min(delay * 2, 1)
            if time.monotonic() >= wait_until:
                raise


def _check_admission_cancelled():
    from makewand.providers.base import get_current_contestant_scope
    scope = get_current_contestant_scope()
    if scope is not None and scope.cancel_event.is_set():
        raise BudgetCancelledError("cancelled while waiting for account capacity")


def _reserve_once(engine, tier, model=None, readonly=False, *, lease_id=None, task_id=None,
            stage="provider", account_ref=None, api_policy="subscription_only",
            budget_file=None, max_model_calls=None, deadline_monotonic=None, pending=False,
            capacity_gate=None, capacity_policy=None, caller=None, retry_approved=False,
            _auto_layered=False):
    attempt, ledger_path, write_attempted = None, None, False
    try:
        deadline_monotonic = _admission_deadline() if deadline_monotonic is None else deadline_monotonic
        # Admission without an execution deadline waits for the ledger like Go's
        # Reserve. The fixed five-second lock budget bounds settlement; applied
        # here it reported an expired deadline that no caller had set.
        lock_deadline = math.inf if deadline_monotonic is None else deadline_monotonic
        with _ledger(budget_file, max_model_calls, lock_deadline, admission=True, auto_layered=_auto_layered) as (path, data):
            _check_admission_cancelled()
            if data is None:
                if capacity_gate is not None:
                    raise BudgetConfigError("host capacity requires a model call ledger")
                return None
            maximum = data["maximum"] if "scopes" in data else _maximum(data, max_model_calls)
            holds = _active_holds(data)
            reserved = sum(hold["remaining"] for hold in holds.values())
            if lease_id is not None:
                hold = holds.get(lease_id)
                if hold is None or hold["remaining"] <= 0:
                    raise BudgetError("model call capacity hold expired or exhausted")
                reserved -= 1
            keys = None
            if "scopes" in data:
                keys = layered_budget.scopes(data, task_id, max_model_calls)
                _save(path, data)  # persist tightened scope limits even on refusal
                if lease_id and hold.get("scopes", [])[0:1] != keys[0:1]:
                    raise BudgetError("capacity hold belongs to another task")
                if layered_budget.available(data, keys, holds, hold if lease_id else None) <= 0:
                    raise BudgetError("model task budget exhausted (layered scope)")
            elif _charged(data) + reserved >= maximum:
                raise BudgetError(f"model task budget exhausted ({len(data['attempts'])}/{maximum})")
            account_lease = None
            if "scopes" in data or capacity_policy:
                account_lease = account_leases.admission(data, engine, account_ref, capacity_policy)
            if lease_id is not None:
                hold["remaining"] -= 1
            if keys:
                layered_budget.spend(data, keys)
            attempt = uuid.uuid4().hex
            if account_lease is not None:
                data["leases"][attempt] = account_lease
            data["attempts"].append({"id": attempt, "engine": engine, "tier": tier,
                                     "requested_model": model, "readonly": readonly,
                                     "benchmark_run": os.environ.get("MAKEWAND_BENCHMARK_RUN_ID"),
                                     "started_at": time.time(), "status": "reserved" if pending else "started",
                                     "scopes": keys,
                                     "task_id": task_id, "stage": stage,
                                     "account_ref": account_ref, "api_policy": api_policy,
                                     "result_status": None, "outcome_known": None,
                                     "tokens": None, "monetary_cost": None})
            if caller is not None:
                data["attempts"][-1]["caller"] = caller
            if retry_approved:
                data["attempts"][-1]["retry_approved_by_caller"] = True
            if capacity_gate is not None:
                data["attempts"][-1].update(capacity_project=capacity_gate.ticket["project"],
                                            capacity_label=capacity_gate.ticket["label"])
            ledger_path = path.path
            write_attempted = True
            _save(path, data)
        if capacity_gate is not None:
            capacity_gate.commit(ledger_path, attempt)
        ledger_registry.note(ledger_path)  # outside the ledger lock: visibility only
        return attempt
    except BaseException as error:
        if capacity_gate is not None and write_attempted:
            # The caller has not received a reservation, so no transport can
            # have started. Settle even an uncertain post-rename write failure.
            _abandon_capacity_reservation(attempt, ledger_path, max_model_calls)
        if isinstance(error, BudgetError):
            raise
        if isinstance(error, (OSError, ValueError, KeyError, TypeError, RuntimeError)):
            raise BudgetError(f"cannot reserve model task budget: {error}") from error
        raise


def _abandon_capacity_reservation(attempt, ledger_path, maximum):
    """Undo only a reservation whose admission never returned to its caller.

    Retry accounting after storage recovers, without invoking a provider or
    renewing the abandoned lease. The original reservation ID remains fixed.
    """
    def settle():
        try:
            reject_unlaunched(attempt, budget_file=ledger_path, max_model_calls=maximum)
        except BudgetError as error:
            # A missing record needs no settlement; an invocation fence must
            # never be refunded, even if a caller violated the gate contract.
            return str(error) in ("model task reservation disappeared", "cannot refund an invoked transport")
        except (OSError, ValueError, RuntimeError):
            return False
        return True

    if settle():
        return

    def retry():
        waiter, delay = threading.Event(), .1
        while True:
            waiter.wait(delay)
            if settle():
                return
            delay = min(delay * 2, 30)

    threading.Thread(target=retry, name="makewand-capacity-settlement", daemon=True).start()


# Once the provider process exists, a ledger transaction that gives up kills the model or
# discards an answer already paid for (the call ends UNKNOWN). Registering the process,
# recording that it stopped and settling wait this long for the lock, not the five seconds
# of every other transaction without a deadline.
_RUNNING_LOCK_WAIT = 60


def complete(attempt, success, seconds, *, result_status=None, outcome_known=True,
             tokens=None, monetary_cost=None, budget_file=None, max_model_calls=None,
             evidence_failed=False):
    """Settle the attempt. Returns whether its account lease is released (None without one)."""
    if attempt is None:
        return None
    with _ledger(budget_file, max_model_calls, time.monotonic() + _RUNNING_LOCK_WAIT) as (path, data):
        if data is None:
            raise BudgetError("model task reservation ledger disappeared")
        for entry in data["attempts"]:
            if entry["id"] == attempt:
                if entry["status"] not in ("completed", "released"):
                    entry.update(status="completed", success=bool(success), seconds=seconds,
                                 finished_at=time.time(), result_status=result_status,
                                 outcome_known=bool(outcome_known), tokens=tokens,
                                 monetary_cost=monetary_cost)
                if evidence_failed:
                    # Final evidence can fail after accounting released the
                    # lease. Downgrade the outcome without charging/refunding
                    # again or changing the original settlement timestamp.
                    entry.update(success=False, result_status="UNKNOWN", outcome_known=False)
                account_leases.settle(data, attempt)
                _save(path, data)
                return attempt not in data.get("leases", {})
        raise BudgetError("model task reservation disappeared")


def repair_clock(budget_file=None, apply=False):
    """Report a budget clock or day bucket that leads real time; apply=True brings it back.

    Runs under the shared ledger lock (layered_budget.repair_clock). Nothing is
    written without apply. Returns the report, with the ledger path and zone.
    """
    value = budget_file or os.environ.get("MAKEWAND_CALL_BUDGET_FILE") or layered_budget.default_path()
    report = {"path": str(value), "exists": os.path.exists(value), "layered": False, "applied": False,
              "timezone": os.environ.get(layered_budget.TIMEZONE_ENV, "").strip() or "local"}
    if not report["exists"]:
        return report
    try:
        with _ledger(value, migrate=False) as (path, data):
            if "scopes" not in data:
                return report  # a lifetime ledger has no daily clock
            report["layered"] = True
            report.update(layered_budget.repair_clock(data if apply else copy.deepcopy(data)))
            if apply and report["changed"]:
                _save(path, data)
                report["applied"] = True
    except BudgetError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        raise BudgetError(f"cannot read the model call budget ledger: {error}") from error
    return report


def request_budget(request_id, maximum=None, budget_file=None):
    """Inspect or explicitly amend one request's cap, never refund spent calls.

    Raising a cap is an operator action after user approval, not admission.
    It cannot change machine/project caps or replace inherited task identity.
    """
    from makewand.execution_contract import identifier
    identifier(request_id, "request_id")
    inherited = os.environ.get("MAKEWAND_TASK_ID")
    if inherited and inherited != request_id:
        raise BudgetError("cannot amend a different inherited request")
    if maximum is not None and (type(maximum) is not int or not 0 < maximum <= 9223372036854775807):
        raise BudgetError("request maximum must be a positive integer")
    inherited_limit = os.environ.get("MAKEWAND_MAX_MODEL_CALLS")
    if maximum is not None and inherited_limit is not None:
        try:
            if maximum > int(inherited_limit):
                raise BudgetError("cannot raise an inherited request maximum (MAKEWAND_MAX_MODEL_CALLS is set in environment)")
        except ValueError as error:
            raise BudgetError("invalid inherited request maximum") from error
    value = budget_file or os.environ.get("MAKEWAND_CALL_BUDGET_FILE") or layered_budget.default_path()
    if not os.path.exists(value):
        raise BudgetError("request budget does not exist; no calls have been admitted")
    def _format_request_budget(data, path_obj=None):
        counter = data.get("scopes", {}).get("tasks", {}).get(request_id)
        if counter is None:
            # Sessions asked this before their first dispatch about 36 times (10-21..11-29) and retried.
            raise BudgetError(
                f"request ID is not present in the shared ledger：账本 {value} 里这个请求还没有放行过调用，"
                "没有可查或可调的上限。上限在第一次派发时按 --max-model-calls 建立（带 --request-id 时默认 3），"
                "之后才能用 budget request 查看或调整；派发时用了 --call-budget-file 的，这里也要带同一个；"
                "也请核对请求 ID 的拼写")
        before = counter["maximum"]
        if maximum is not None:
            counter["maximum"] = maximum
            # Somebody chose it, also when it equals what the request began with: the default
            # the command line fills in leaves it alone (layered_budget.maximum_chosen).
            counter["maximum_source"] = "stated"
            _save(path_obj, data)
        reserved = sum(hold["remaining"] for hold in _active_holds(data).values()
                       if ["tasks", request_id] in hold.get("scopes", []))
        return {"request_id": request_id, "maximum": counter["maximum"], "previous_maximum": before,
                "used": counter["used"], "reserved": reserved,
                "remaining": max(0, counter["maximum"] - counter["used"] - reserved),
                "applied": maximum is not None, "path": str(value)}

    try:
        try:
            with _ledger(value, migrate=False) as (path, data):
                return _format_request_budget(data, path)
        except OSError as lock_err:
            if maximum is not None or lock_err.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise
            # Read-only sandbox fallback for pure inspection queries (`budget request` without `--set-limit`).
            # Open read-only without calling accounting_files._private() (which runs fchmod and fails on EROFS).
            target = accounting_files.canonical_path(value)
            flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
                     | getattr(os, "O_NONBLOCK", 0))
            fd = os.open(str(target), flags)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise BudgetError("model call budget ledger must be a regular file")
                with os.fdopen(fd, "rb") as stream:
                    fd = -1
                    raw = stream.read(MAX_LEDGER_BYTES + 1)
                    if len(raw) > MAX_LEDGER_BYTES:
                        raise BudgetError("model call budget ledger exceeds 16 MiB")
            finally:
                if fd >= 0:
                    os.close(fd)
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite_json)
            _validate(data)
            ledger_compaction.compact(data)
            return _format_request_budget(data)
    except BudgetError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        raise BudgetError(f"cannot read request budget: {error}") from error


def start(attempt, *, budget_file=None, max_model_calls=None):
    """Commit the launch boundary. A crash after this point never refunds."""
    _transition(attempt, False, budget_file, max_model_calls)


def note_resolved_model(attempt, model, *, budget_file=None, max_model_calls=None):
    """Record a trusted command resolution; requested/observed model stay distinct."""
    if attempt is None:
        return
    with _ledger(budget_file, max_model_calls) as (path, data):
        for entry in data["attempts"]:
            if entry["id"] == attempt:
                if entry["status"] == "started" and not entry.get("resolved_model"):
                    entry["resolved_model"] = model
                    _save(path, data)
                return
        raise BudgetError("model task reservation disappeared")


def release_unstarted(attempt, *, budget_file=None, max_model_calls=None):
    # Also the first transaction of settlement, after the provider has run.
    _transition(attempt, True, budget_file, max_model_calls, lock_wait=_RUNNING_LOCK_WAIT)


def reject_unlaunched(attempt, *, budget_file=None, max_model_calls=None):
    """Trusted runtime account/quota refusal before any transport invocation."""
    _transition(attempt, True, budget_file, max_model_calls, account_refusal=True)


def _transition(attempt, release, budget_file, maximum, account_refusal=False, lock_wait=None):
    if attempt is None:
        return
    with _ledger(budget_file, maximum, lock_wait and time.monotonic() + lock_wait) as (path, data):
        for entry in data["attempts"]:
            if entry["id"] != attempt:
                continue
            lease = data.get("leases", {}).get(attempt)
            if account_refusal and lease and (lease["launch_pending"] or lease["workers"]):
                raise BudgetError("cannot refund an invoked transport")
            if entry["status"] != "reserved" and not (account_refusal and entry["status"] == "started"):
                if not release and entry["status"] != "started":
                    raise BudgetError("cannot start a released or settled reservation")
                return
            if release:
                if entry.get("scopes"):
                    layered_budget.spend(data, entry["scopes"], -1)
                entry["status"] = "released"
                entry["finished_at"] = time.time()
                data.get("leases", {}).pop(attempt, None)
            else:
                entry["status"] = "started"
            _save(path, data)
            return
        raise BudgetError("model task reservation disappeared")


def lease_update(attempt, action="heartbeat", pid=None, *, budget_file=None, max_model_calls=None, deadline=None):
    if attempt is None:
        return
    updated_lease = None
    lock_deadline = None
    if action in ("worker", "job_worker", "stopped"):
        now = time.monotonic()
        lock_deadline = now + _RUNNING_LOCK_WAIT
        if action != "stopped" and deadline is not None:
            # The process is running and its deadline is not checked while this waits: the
            # longer wait ends at that deadline, and is never shorter than the usual five seconds.
            lock_deadline = min(lock_deadline, max(deadline, now + 5))
    with _ledger(budget_file, max_model_calls, lock_deadline) as (path, data):
        lease = data.get("leases", {}).get(attempt)
        if lease is None:
            return
        now = layered_budget.effective_clock(data)
        lease.update(heartbeat_at=now, expires_at=now + account_leases.TTL)
        if action == "launch":
            lease["launch_pending"] = True
        elif action in ("worker", "job_worker"):
            ref = account_leases.process_ref(pid)
            if action == "job_worker":
                ref["job"] = "owner-kill-on-close"
            lease["workers"].append(ref)
            # If the launched process exited before we observed its identity,
            # no lifecycle proof is available; keep the uncertainty fence.
            lease["launch_pending"] = ref["token"] is None
        elif action == "launch_failed":
            lease["launch_pending"] = False
        elif action == "stopped":
            # Called only after provider runner tree cleanup and wait.
            if not Path("/proc").is_dir() or not any(account_leases.alive(w, True) for w in lease["workers"]):
                lease["workers"] = []
                lease["launch_pending"] = False
        elif action != "heartbeat":
            raise BudgetError("invalid lease update")
        if action == "stopped" and any(e["id"] == attempt and e["status"] == "completed" for e in data["attempts"]):
            account_leases.settle(data, attempt)
        if action in ("worker", "job_worker", "stopped"):
            updated_lease = dict(lease)
        _save(path, data)
    if updated_lease is not None:
        shared_capacity.sync_lease(attempt, updated_lease)


def finish_transport(attempt, *, budget_file=None, max_model_calls=None):
    if attempt is None:
        return
    with _ledger(budget_file, max_model_calls) as (path, data):
        lease = data.get("leases", {}).get(attempt)
        if lease and (lease["launch_pending"] or any(account_leases.alive(w, True) for w in lease["workers"])):
            raise BudgetError("previous provider transport has not stopped")
        for entry in data["attempts"]:
            if entry["id"] == attempt:
                if entry["status"] not in ("completed", "released"):
                    entry.update(status="completed", success=False, seconds=0,
                                 finished_at=time.time(), result_status="FAILED", outcome_known=True)
                account_leases.settle(data, attempt)
                _save(path, data)
                return
        raise BudgetError("model task reservation disappeared")


def api_lease(attempt, engine, *, budget_file=None, max_model_calls=None):
    """Atomically move this attempt to the API capacity before transport."""
    if attempt is None:
        return
    policy = shared_capacity.policy()
    with shared_capacity.relocation(policy, engine, budget_file, attempt) as gate:
        path = _api_lease(attempt, engine, budget_file, max_model_calls, policy)
        if gate is not None:
            gate.commit(path, attempt)


def _api_lease(attempt, engine, budget_file, max_model_calls, policy):
    with _ledger(budget_file, max_model_calls) as (path, data):
        leases = data.get("leases", {})
        old = leases.get(attempt)
        if old is None:
            return
        if old["launch_pending"] or old["workers"]:
            raise BudgetError("cannot change route while a CLI worker exists")
        del leases[attempt]
        new = account_leases.admission(data, engine + ":api", None, policy)
        leases[attempt] = new
        _save(path, data)
        return path.path
