"""Daemon startup and advertisement polling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from . import daemon_lock, ipc
from .daemon import DEFAULT_IDLE_TIMEOUT, Daemon
from .profile import SOURCE_LABELS, find_profile

log = logging.getLogger("tbmcp.daemon")


async def run_daemon(
    profile_hint: str | None = None,
    *,
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
    force: bool = False,
) -> int:
    # --force negotiates retirement; it does not bypass startup serialization.
    # Keep this lock through retirement/publication so two upgrade processes
    # cannot both publish independent write queues for the same profile.
    lock = daemon_lock.DaemonLock.acquire()
    if lock is None:
        existing = await _await_advertisement(timeout=6.0)
        if existing is not None:
            log.info("a daemon is already starting/running (pid %d); nothing to do", existing.pid)
            return 0
        log.error(
            "a live startup lock has no advertisement; finish or stop that startup before retrying"
        )
        return 2

    daemon = None
    try:
        existing = ipc.DaemonInfo.load()
        if existing is not None:
            if not force:
                log.info("a daemon is already running (pid %d); nothing to do", existing.pid)
                return 0
            if not await _retire_existing(existing):
                return 2
        profile = find_profile(profile_hint)
        if profile is None:
            log.error("no Thunderbird profile found; pass --profile with an explicit path")
            return 2
        log.info("selected profile %s (%s)", profile.path, SOURCE_LABELS[profile.source])
        daemon = Daemon(profile, idle_timeout=idle_timeout, startup_lock=lock)
        await daemon.run()
    except asyncio.CancelledError:
        if daemon:
            daemon._cleanup()
        raise
    finally:
        lock.release()
    return 0


async def _retire_existing(info: ipc.DaemonInfo) -> bool:
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", info.port, limit=ipc.MAX_LINE), timeout=5
        )
        await ipc.write_message(writer, {"t": "auth", "id": 1, "token": info.token})
        reply = await asyncio.wait_for(ipc.read_message(reader), timeout=5)
        if not reply or reply.get("t") != "ready":
            raise RuntimeError("existing daemon did not authenticate")
        await ipc.write_message(writer, {"t": "req", "id": 2, "method": "daemon.status"})
        reply = await asyncio.wait_for(ipc.read_message(reader), timeout=5)
        if not reply or not reply.get("ok"):
            raise RuntimeError("existing daemon status unavailable")
        status = reply.get("result") or {}
        if "operationJournal" not in status:
            # An old owner cannot atomically refuse shutdown after a new write
            # races its status reply, nor track native work after a timeout.
            raise RuntimeError(
                "older daemon cannot confirm safe retirement; finish its work and explicitly restart Thunderbird and the daemon before upgrading"
            )
        await ipc.write_message(writer, {"t": "req", "id": 3, "method": "daemon.shutdown"})
        reply = await asyncio.wait_for(ipc.read_message(reader), timeout=5)
        if not reply or not reply.get("ok"):
            detail = (reply or {}).get("error", {}).get("message", "shutdown not acknowledged")
            raise RuntimeError(detail)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = ipc.DaemonInfo.load()
            if current is None:
                return True
            if current.pid != info.pid:
                raise RuntimeError("another daemon appeared during shutdown")
            await asyncio.sleep(0.05)
        raise RuntimeError("existing daemon has not finished shutting down")
    except Exception as exc:
        log.error("cannot replace daemon %d: %s", info.pid, exc)
        return False
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def _await_advertisement(*, timeout: float) -> ipc.DaemonInfo | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = ipc.DaemonInfo.load()
        if info is not None:
            return info
        await asyncio.sleep(0.25)
    return ipc.DaemonInfo.load()
