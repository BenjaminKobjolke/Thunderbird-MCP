"""Where the daemon advertises itself, and how the two sides frame messages.

Shared by `bridge` (client half) and `daemon` (server half) so the framing can
never drift between them.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .errors import TransportError

PROTOCOL_VERSION = 1
MAX_LINE = 64 * 1024 * 1024  # a raw message body can legitimately be large


def newest_source_mtime() -> float:
    """Latest readable Python source modification time in the tbmcp package."""
    newest = 0.0
    try:
        for path in Path(__file__).parent.rglob("*.py"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return newest


def state_dir() -> Path:
    """Per-user directory for the daemon advertisement, lock and log.

    `TBMCP_STATE_DIR` overrides the platform default on every platform. macOS has
    no conventional environment variable for this directory, so without an
    explicit override there is no way for a test — or a CI job — to keep the
    daemon's files out of the user's real ~/Library.
    """
    override = os.environ.get("TBMCP_STATE_DIR")
    if override:
        base = override
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / "tbmcp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def daemon_log_path() -> Path:
    """Where the daemon keeps its log.

    The daemon is spawned detached with its streams on DEVNULL, so everything it
    logs is discarded the moment it is written. One known path is what turns "the
    bridge went quiet" into something anyone can read after the fact.
    """
    return state_dir() / "daemon.log"


@dataclass
class DaemonInfo:
    """Contents of `<state_dir>/daemon.json` — how `serve` finds the daemon."""

    version: int
    port: int
    token: str
    pid: int
    profile: str

    @classmethod
    def path(cls) -> Path:
        return state_dir() / "daemon.json"

    @classmethod
    def load(cls) -> DaemonInfo | None:
        try:
            raw = json.loads(cls.path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            info = cls(
                version=int(raw["version"]),
                port=int(raw["port"]),
                token=str(raw["token"]),
                pid=int(raw["pid"]),
                profile=str(raw.get("profile", "")),
            )
        except (KeyError, TypeError, ValueError):
            return None
        return info if info.version == PROTOCOL_VERSION and info.is_alive() else None

    def is_alive(self) -> bool:
        """Whether the advertised process still exists."""
        if self.pid <= 0:
            return False
        if sys.platform == "win32":
            # Signal 0 is unavailable; ask the OS for the handle instead.
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, self.pid
            )
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            STILL_ACTIVE = 259
            return bool(ok) and exit_code.value == STILL_ACTIVE
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, PermissionError) as exc:
            return isinstance(exc, PermissionError)
        return True

    def write(self) -> None:
        path = self.path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        replace_restricted(tmp, path)

    @classmethod
    def clear(cls) -> None:
        try:
            cls.path().unlink()
        except FileNotFoundError:
            pass

    @classmethod
    def clear_if_owned(cls, pid: int) -> None:
        """Withdraw the advertisement only while it still names `pid`.

        A daemon that stands down because another one took the advertisement over
        must not delete the winner's file on its way out — that leaves `serve` with
        nothing to find and two healthy processes looking blameless.

        Reads the raw file rather than `load()`: what matters here is who wrote it,
        not whether that process is still alive or speaks our protocol version.
        """
        try:
            raw = json.loads(cls.path().read_text(encoding="utf-8"))
            owner = int(raw["pid"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return
        if owner == pid:
            cls.clear()


def _grant_full_control(path: Path) -> None:
    if sys.platform == "win32":
        import subprocess

        user = os.environ.get("USERNAME")
        if not user:
            return
        # Full control, not (R,W): replacing this file on the next start needs DELETE.
        try:
            subprocess.run(
                ["icacls", str(path), "/grant:r", f"{user}:F"],
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            pass


def _restrict_permissions(path: Path) -> None:
    """Best-effort: make the token file readable only by this user."""
    if sys.platform == "win32":
        # icacls is the only dependency-free way to drop inherited ACEs.
        import subprocess

        try:
            subprocess.run(
                ["icacls", str(path), "/inheritance:r"],
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return
        _grant_full_control(path)
    else:
        try:
            path.chmod(0o600)
        except OSError:
            pass


def replace_restricted(tmp: Path, path: Path) -> None:
    """Repair old targets with (R,W), which lacks DELETE required by os.replace."""
    try:
        os.replace(tmp, path)
    except PermissionError:
        if sys.platform != "win32" or not path.exists():
            raise
        _grant_full_control(path)
        os.replace(tmp, path)
    _restrict_permissions(path)


def new_token() -> str:
    return secrets.token_urlsafe(32)


# ------------------------------------------------------------------ line framing


async def read_message(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """Read one newline-delimited JSON object. `None` means the peer hung up.

    Both ends must open their streams with `limit=MAX_LINE`; asyncio's own default is
    64 KiB, which is far below what a legitimate frame can be. A frame past the
    reader's buffer is not truncated but abandoned, and `readline()` reports that as a
    bare `ValueError` — untyped, it looked to the caller like the peer disconnecting.
    """
    try:
        line = await reader.readline()
    except (asyncio.IncompleteReadError, ConnectionResetError):
        return None
    except ValueError as exc:
        raise TransportError("control message exceeded the maximum size", code="TOO_LARGE") from exc
    if not line:
        return None
    if len(line) > MAX_LINE:
        raise TransportError("control message exceeded the maximum size", code="TOO_LARGE")
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        raise TransportError(f"malformed control message: {exc}", code="BAD_FRAME") from exc
    if not isinstance(message, dict):
        raise TransportError("control message was not an object", code="BAD_FRAME")
    return message


def encode_message(message: dict[str, Any]) -> bytes:
    # separators keep the wire compact; ensure_ascii=False keeps subjects intact.
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


async def write_message(writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
    writer.write(encode_message(message))
    await writer.drain()
