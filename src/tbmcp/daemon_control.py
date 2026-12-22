"""Control socket authentication, request dispatch, and local daemon methods."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from . import ipc
from .addon_session import ProgressCb, error_payload
from .errors import BlockedError, NotConnectedError, TransportError, UsageError
from .handshake import describe_handshake
from .methods import is_read

if TYPE_CHECKING:
    from .daemon import Daemon

log = logging.getLogger("tbmcp.daemon")


async def serve_control(
    daemon: Daemon, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    peer = writer.get_extra_info("peername")
    if not peer or peer[0] not in ("127.0.0.1", "::1"):
        writer.close()
        return
    authenticated = False
    daemon._clients += 1
    try:
        while True:
            message = await ipc.read_message(reader)
            if message is None:
                return
            if not authenticated:
                if message.get("t") != "auth" or message.get("token") != daemon.control_token:
                    await ipc.write_message(
                        writer,
                        {
                            "t": "res",
                            "id": message.get("id"),
                            "ok": False,
                            "error": {
                                "kind": "transport",
                                "code": "UNAUTHORIZED",
                                "message": "bad control token",
                            },
                        },
                    )
                    return
                authenticated = True
                await ipc.write_message(writer, {"t": "ready", "id": message.get("id")})
                continue
            task = asyncio.create_task(dispatch(daemon, message, writer))
            daemon._inflight.add(task)
            task.add_done_callback(daemon._inflight.discard)
    except TransportError as exc:
        log.warning("control connection error: %s", exc)
    finally:
        daemon._clients -= 1
        daemon._last_client_at = time.time()
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()


async def dispatch(daemon: Daemon, message: dict[str, Any], writer: asyncio.StreamWriter) -> None:
    request_id = message.get("id")
    method = str(message.get("method", ""))
    params = message.get("params") or {}
    timeout = float(message.get("timeout") or 30.0)
    wants_progress = bool(message.get("wantsProgress"))

    async def forward_progress(frame: dict[str, Any]) -> None:
        await ipc.write_message(
            writer,
            {
                "t": "progress",
                "id": request_id,
                "done": frame.get("done"),
                "total": frame.get("total"),
                "message": frame.get("message"),
            },
        )

    try:
        result = await invoke(
            daemon,
            method,
            params,
            timeout=timeout,
            on_progress=forward_progress if wants_progress else None,
        )
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ipc.write_message(
                writer, {"t": "res", "id": request_id, "ok": False, "error": error_payload(exc)}
            )
        return
    with contextlib.suppress(Exception):
        await ipc.write_message(
            writer, {"t": "res", "id": request_id, "ok": True, "result": result}
        )


async def invoke(
    daemon: Daemon,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float,
    on_progress: ProgressCb | None,
) -> Any:
    """Daemon-local methods first, then anything the add-on handles."""
    if daemon._stop.is_set() and not is_read(method):
        raise BlockedError(
            "Daemon is shutting down; reconnect before writing.", code="DAEMON_STOPPING"
        )
    if method == "daemon.status":
        await daemon._follow_thunderbird()
        return daemon.status()
    if method == "daemon.events":
        return daemon._events_page(params)
    if method.startswith("daemon.operations."):
        return await daemon.operations().call(method.rsplit(".", 1)[-1], params)
    if method == "daemon.drafts.get":
        return await daemon.operations().draft_get(params)
    if method == "daemon.waitForThunderbird":
        wait = float(params.get("timeout") or 30.0)
        deadline = time.monotonic() + wait
        while not daemon._session_ready.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise not_connected(daemon)
            racers = [
                asyncio.ensure_future(daemon._session_ready.wait()),
                asyncio.ensure_future(daemon._follow_then_pause()),
            ]
            try:
                done, _ = await asyncio.wait(
                    racers, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
            finally:
                for task in racers:
                    task.cancel()
        return daemon.status()
    if method == "daemon.shutdown":
        if daemon._write_lock.locked():
            raise BlockedError(
                "A write is active or unresolved; finish it before replacing the daemon.",
                code="OPERATIONS_ACTIVE",
            )
        async with daemon._write_lock:
            # Reconciliation must hold the same lock as dispatch. Otherwise
            # an old receipt can erase the barrier of a concurrent new write.
            if (
                daemon.session
                and daemon._operations
                and not daemon._operations.busy
                and daemon._operations.journal.barrier()
            ):
                await daemon._clear_settled_barrier()
            if daemon.writes_active(include_lock=False):
                raise BlockedError(
                    "A write is active or unresolved; finish it before replacing the daemon.",
                    code="OPERATIONS_ACTIVE",
                )
            daemon._stop.set()
            return {"stopping": True}

    if is_read(method):
        return await daemon._addon_call(method, params, timeout=timeout, on_progress=on_progress)
    if method == "x.admin.restart":
        # Explicit, gated recovery remains possible when an uncertain old
        # add-on cannot produce a completion receipt.
        return await daemon._addon_call(method, params, timeout=timeout, on_progress=on_progress)
    async with daemon._write_lock:
        return await daemon._guarded_call(method, params, timeout=timeout, on_progress=on_progress)


def events_page(daemon: Daemon, params: dict) -> dict:
    since = params.get("since", 0)
    limit = params.get("limit", 50)
    if (
        not isinstance(since, int)
        or since < 0
        or not isinstance(limit, int)
        or not 1 <= limit <= 500
    ):
        raise UsageError("since must be nonnegative and limit must be 1-500.")
    cursor = params.get("cursor")
    if cursor:
        if since:
            raise UsageError("Use cursor or since, not both.")
        try:
            epoch, number = cursor.rsplit(":", 1)
            since = int(number)
            if epoch != daemon.event_epoch:
                raise UsageError(
                    "Event cursor belongs to an earlier daemon session; resynchronise the mailbox.",
                    code="EVENT_SESSION_CHANGED",
                )
            if since < 0:
                raise ValueError
        except (ValueError, AttributeError):
            raise UsageError("Invalid event cursor.", code="INVALID_CURSOR") from None
    if since > daemon.event_seq:
        raise UsageError(
            "Event sequence is ahead of this daemon; resynchronise.",
            code="EVENT_SESSION_CHANGED",
        )
    earliest = daemon.events[0]["seq"] if daemon.events else daemon.event_seq + 1
    gap = (
        {"from": since + 1, "to": earliest - 1, "count": earliest - since - 1}
        if since < earliest - 1
        else None
    )
    selected = [e for e in daemon.events if e["seq"] > since][:limit]
    delivered = selected[-1]["seq"] if selected else since
    resync = bool(gap) or any((e.get("data") or {}).get("resyncRequired") for e in selected)
    return {
        "events": selected,
        "latestSeq": delivered,
        "newestSeq": daemon.event_seq,
        "earliestAvailableSeq": earliest,
        "nextCursor": f"{daemon.event_epoch}:{delivered}",
        "hasMore": delivered < daemon.event_seq,
        "gap": gap,
        "resyncRequired": resync,
    }


def not_connected(daemon: Daemon) -> NotConnectedError:
    """Include handshake diagnosis with failures from the disconnected daemon."""
    return NotConnectedError(describe_handshake(daemon.handshakes.summary()))
