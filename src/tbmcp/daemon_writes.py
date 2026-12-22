"""Write serialisation for the daemon: operation journal, barrier and guarded calls.

Upstream keeps these as `Daemon` methods; they live here as functions so
`daemon.py` stays small. `Daemon` delegates to them one-to-one.
"""

from __future__ import annotations

import hashlib
import sys
import time
from typing import TYPE_CHECKING, Any

from . import ipc
from .addon_session import error_payload
from .errors import BlockedError, TransportError
from .operations import Operations

if TYPE_CHECKING:
    from .daemon import Daemon


def _profile_journal_id(path) -> str:
    value = str(path.resolve())
    if sys.platform == "win32":
        value = value.casefold()
    return hashlib.sha256(value.encode()).hexdigest()


def operations(daemon: Daemon) -> Operations:
    if daemon._operations is None:
        daemon._operations = Operations(daemon, daemon._operation_path())
    return daemon._operations


def operation_path(daemon: Daemon):
    return (
        ipc.state_dir()
        / "profiles"
        / _profile_journal_id(daemon.profile.path)
        / "operations.sqlite"
    )


def journal_health(daemon: Daemon) -> dict[str, Any]:
    health = {"available": True, "retentionDays": 7, "busy": False, "writeBlocked": False}
    try:
        # Recover persisted state before reporting it, without creating a
        # journal merely because a read-only client requested diagnostics.
        if daemon._operations is None and daemon._operation_path().exists():
            daemon.operations()
        if daemon._operations:
            journal = daemon._operations.journal
            worker_error = getattr(daemon._operations, "health_error", None)
            if worker_error:
                health.update(available=False, writeBlocked=True, error=worker_error)
            journal.purge()
            health.update(
                busy=daemon._operations.busy,
                writeBlocked=bool(worker_error or journal.barrier()),
                counts={
                    row[0]: row[1]
                    for row in journal.db.execute(
                        "SELECT status,COUNT(*) FROM operations GROUP BY status"
                    )
                },
            )
    except Exception as exc:
        health.update(available=False, writeBlocked=True, error=error_payload(exc))
    return health


def writes_active(daemon: Daemon, *, include_lock: bool = True) -> bool:
    health = daemon.journal_health()
    if (include_lock and daemon._write_lock.locked()) or health["busy"]:
        return True
    if daemon._operations:
        try:
            # A worker health latch blocks new writes but does not prevent
            # explicit daemon recovery once native work is proven finished.
            return bool(daemon._operations.journal.barrier())
        except Exception:
            return True
    return bool(health["writeBlocked"])


async def addon_call(
    daemon: Daemon, method: str, params: dict, *, timeout=30.0, on_progress=None
) -> Any:
    session = daemon.session
    if session is None:
        raise daemon._not_connected()
    return await session.call(method, params, timeout=timeout, on_progress=on_progress)


async def clear_settled_barrier(daemon: Daemon) -> None:
    journal = daemon.operations().journal
    barrier = journal.barrier()
    if not barrier:
        return
    session = daemon.session
    if session is None:
        raise daemon._not_connected()
    epoch = session.hello.get("runtimeEpoch")
    # Native XPCOM work may outlive an add-on reload. A changed runtime epoch
    # alone never proves that a filter/calendar/send has stopped.
    settled = False
    if barrier.get("createdAt") and (
        barrier.get("needsRestart") or epoch != barrier.get("epoch") or not epoch
    ):
        try:
            app = await daemon._addon_call("x.admin.appInfo", {}, timeout=15)
            started = app.get("processStartedAt")
            settled = isinstance(started, (int, float)) and started > barrier["createdAt"] * 1000
        except Exception:
            pass
    if (
        not barrier.get("needsRestart")
        and daemon._barrier_session is session
        and not session._closed.is_set()
    ):
        outcome = session.late_outcomes.get(barrier.get("requestId"))
        if outcome is not None:
            result = outcome.get("result")
            error = outcome.get("error")
            native_unknown = (
                isinstance(result, dict)
                and (
                    result.get("status") == "unknown"
                    or (
                        barrier.get("method") == "x.filters.run"
                        and result.get("completed") is False
                    )
                )
            ) or getattr(error, "code", None) in {
                "NATIVE_TIMEOUT",
                "TIMEOUT",
                "OUTCOME_UNKNOWN",
            }
            if native_unknown:
                barrier["needsRestart"] = True
                journal.set_barrier(barrier)
            else:
                settled = True
    if (
        not settled
        and not barrier.get("needsRestart")
        and epoch
        and epoch == barrier.get("epoch")
        and barrier.get("operationId")
    ):
        answer = await daemon._addon_call(
            "operations.receipt",
            {
                "operationId": barrier["operationId"],
                "itemId": barrier.get("itemId", 0),
                "method": barrier["method"],
            },
            timeout=15,
        )
        settled = bool(
            answer.get("found")
            and not answer.get("pending")
            and (answer.get("result") or {}).get("status") != "unknown"
            and (answer.get("error") or {}).get("code")
            not in {"OUTCOME_UNKNOWN", "NATIVE_TIMEOUT", "TIMEOUT"}
        )
    if settled:
        journal.set_barrier(None)
        daemon._barrier_session = None
        return
    raise BlockedError(
        "A previous write may still be running. Read its operation status; if no receipt is available, install the 1.4.0 add-on and restart Thunderbird explicitly. Reconnecting alone does not finish native work.",
        code="WRITE_IN_FLIGHT",
    )


async def guarded_call(
    daemon: Daemon, method: str, params: dict, *, timeout=180.0, on_progress=None
) -> Any:
    if daemon._stop.is_set():
        raise BlockedError(
            "Daemon is shutting down; reconnect before writing.", code="DAEMON_STOPPING"
        )
    if getattr(daemon.operations(), "health_error", None):
        raise BlockedError(
            "Operation history failed; inspect status and repair it before another write.",
            code="JOURNAL_UNHEALTHY",
        )
    await daemon._clear_settled_barrier()
    session = daemon.session
    if session is None:
        raise daemon._not_connected()
    if (
        method.startswith("compose.")
        and params.get("signatureMode")
        and not (session.capabilities.get("features", {}).get("draftSignaturesV1"))
    ):
        raise BlockedError(
            "Signature-safe drafts require the 1.5 bridge. Run tbmcp install-addon.",
            code="UNSUPPORTED_CAPABILITY",
        )
    journal = daemon.operations().journal
    journal.set_barrier(
        {
            "epoch": session.hello.get("runtimeEpoch"),
            "method": method,
            "createdAt": time.time(),
            "requestId": getattr(session, "_next_id", 0) + 1,
            "operationId": params.get("operationId"),
            "itemId": params.get("itemId", 0),
        }
    )
    daemon._barrier_session = session
    try:
        result = await daemon._addon_call(method, params, timeout=timeout, on_progress=on_progress)
    except TransportError as exc:
        # TIMEOUT received as an add-on error may represent a native deadline
        # rather than our pending transport future. In that case a completed
        # handler receipt does not prove that the native mutation stopped.
        if not session.uncertain and not session._closed.is_set():
            barrier = journal.barrier() or {}
            barrier["needsRestart"] = True
            journal.set_barrier(barrier)
        raise TransportError(
            "The write may have completed; it was not repeated. Inspect operation status before doing it again.",
            code="OUTCOME_UNKNOWN",
            **{k: v for k, v in error_payload(exc).items() if k in {"recoveryWindowOpen", "tabId"}},
        ) from exc
    except Exception as exc:
        if getattr(exc, "code", None) in {"NATIVE_TIMEOUT", "OUTCOME_UNKNOWN"}:
            barrier = journal.barrier() or {}
            barrier["needsRestart"] = True
            journal.set_barrier(barrier)
            raise TransportError(
                "Native work may still be running; restart Thunderbird before another write.",
                code="OUTCOME_UNKNOWN",
                **{
                    k: v
                    for k, v in error_payload(exc).items()
                    if k in {"recoveryWindowOpen", "tabId"}
                },
            ) from exc
        # An error response is still a receipt: the handler has finished.
        journal.set_barrier(None)
        daemon._barrier_session = None
        raise
    native_continues = (
        method == "x.filters.run" and isinstance(result, dict) and result.get("completed") is False
    )
    if native_continues:
        result = {**result, "status": "unknown", "code": "NATIVE_IN_FLIGHT"}
    if isinstance(result, dict) and result.get("status") == "unknown":
        barrier = journal.barrier() or {}
        barrier["needsRestart"] = True
        journal.set_barrier(barrier)
    else:
        journal.set_barrier(None)
        daemon._barrier_session = None
    return result
