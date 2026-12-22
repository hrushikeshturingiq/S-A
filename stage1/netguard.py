"""Network guard: makes every outbound connection attempt in this Python process fail and be logged.

Used by the offline tests and enabled by default in the pipeline (config: ocr.network_guard).
The log records only host and port of the attempt, never document content.
"""
from __future__ import annotations

import socket
import threading
from datetime import datetime
from pathlib import Path

_lock = threading.Lock()
_attempts: list[str] = []
_log_path: Path | None = None
_installed = False


class NetworkBlockedError(OSError):
    pass


def _record(kind: str, target: object) -> None:
    line = f"{datetime.now().isoformat(timespec='seconds')} BLOCKED {kind} target={target!r}"
    with _lock:
        _attempts.append(line)
        if _log_path:
            with open(_log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")


def install(log_path: str | Path | None = "logs/network_guard.log", reset: bool = True) -> None:
    """Patch socket-level entry points so any connection attempt raises NetworkBlockedError.

    reset=True starts a fresh log (main process); worker processes use reset=False to append."""
    global _installed, _log_path
    if log_path:
        _log_path = Path(log_path)
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        if reset:
            _log_path.write_text(f"{stamp} guard installed\n", encoding="utf-8")
        else:  # worker process: append, so the log proves every worker had the guard
            import os
            with open(_log_path, "a", encoding="utf-8") as fh:
                fh.write(f"{stamp} guard installed (worker pid {os.getpid()})\n")
    if _installed:
        return

    def _connect(self, address):
        _record("socket.connect", address)
        raise NetworkBlockedError(f"network blocked: {address!r}")

    def _connect_ex(self, address):
        _record("socket.connect_ex", address)
        raise NetworkBlockedError(f"network blocked: {address!r}")

    def _create_connection(address, *a, **k):
        _record("socket.create_connection", address)
        raise NetworkBlockedError(f"network blocked: {address!r}")

    def _getaddrinfo(host, port, *a, **k):
        if host in (None, "localhost", "127.0.0.1", "::1"):
            return _orig_getaddrinfo(host, port, *a, **k)
        _record("socket.getaddrinfo", (host, port))
        raise NetworkBlockedError(f"DNS blocked: {host!r}")

    _orig_getaddrinfo = socket.getaddrinfo
    socket.socket.connect = _connect          # type: ignore[method-assign]
    socket.socket.connect_ex = _connect_ex    # type: ignore[method-assign]
    socket.create_connection = _create_connection  # type: ignore[assignment]
    socket.getaddrinfo = _getaddrinfo         # type: ignore[assignment]
    _installed = True


def attempts() -> list[str]:
    with _lock:
        return list(_attempts)


def log_path() -> Path | None:
    return _log_path


def blocked_in_log(path: str | Path) -> int:
    """Count BLOCKED lines in a guard log (covers worker processes too)."""
    p = Path(path)
    if not p.exists():
        return 0
    return sum(1 for line in p.read_text(encoding="utf-8").splitlines() if " BLOCKED " in line)
