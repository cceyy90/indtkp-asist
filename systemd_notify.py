"""Minimal systemd sd_notify support using only the Python standard library."""
from __future__ import annotations

import os
import socket


def notify_systemd(message: str) -> bool:
    """Send a notification to systemd when running under a notifying service.

    Returns False when NOTIFY_SOCKET is absent, so local tests and manual runs
    remain ordinary Type=simple processes.
    """
    address = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.connect(address)
            channel.sendall(message.encode("utf-8"))
        return True
    except OSError:
        return False


def mark_ready(*, connected: bool) -> bool:
    """Signal READY only after the Telegram connection and listener setup succeed."""
    if not connected:
        return False
    return notify_systemd("READY=1\nSTATUS=Telegram connected; listeners initialized")


def extend_startup_timeout(seconds: float = 300.0) -> bool:
    """Extend systemd's startup deadline while retrying the Telegram connection.

    READY=1 is still sent only after a real Telegram connection; during long
    network outages the retry loop keeps the Type=notify start job alive so the
    process is not killed by TimeoutStartSec mid-backoff.
    """
    return notify_systemd(f"EXTEND_TIMEOUT_USEC={int(seconds * 1_000_000)}")
