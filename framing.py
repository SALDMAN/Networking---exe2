# framing.py
"""
Shared newline-delimited JSON framing helpers for client, proxy, and server.

Why framing is required:
TCP exposes a raw byte stream, not discrete messages. One send() call does
not guarantee one recv() call on the peer: a recv() may return part of a
message, one message, or multiple messages at once. Each JSON object is
therefore terminated by a single '\\n' byte (0x0A), which json.dumps() never
emits unescaped inside a JSON payload.
"""
import json
import socket
from typing import Any, Dict, Optional, Tuple

MAX_MESSAGE_BYTES = 65_536  # 64 KiB cap (including trailing '\n')
RECV_CHUNK_SIZE = 4096


class MessageTooLargeError(Exception):
    """Raised when an incoming message exceeds MAX_MESSAGE_BYTES without '\\n'."""


def send_json(sock: socket.socket, obj: Dict[str, Any]) -> None:
    """Serialize `obj` to compact UTF-8 JSON terminated by '\\n' and send all bytes."""
    payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    sock.sendall(payload)


def recv_line(sock: socket.socket, buf: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Read exactly one '\\n'-delimited message from `sock` using persistent `buf`.

    Returns:
        (line, leftover) where `line` excludes the trailing b'\\n', or
        (None, b'') if the peer closed the connection before a full message
        arrived (any partial trailing bytes are logged and discarded).

    Raises:
        MessageTooLargeError: if a line exceeds MAX_MESSAGE_BYTES.
    """
    while True:
        nl_idx = buf.find(b"\n")
        if nl_idx != -1:
            if nl_idx + 1 > MAX_MESSAGE_BYTES:
                raise MessageTooLargeError(
                    f"Message exceeds {MAX_MESSAGE_BYTES} bytes limit"
                )
            return buf[:nl_idx], buf[nl_idx + 1 :]

        if len(buf) >= MAX_MESSAGE_BYTES:
            raise MessageTooLargeError(
                f"Message exceeds {MAX_MESSAGE_BYTES} bytes limit"
            )

        chunk = sock.recv(RECV_CHUNK_SIZE)
        if not chunk:
            if buf:
                print(
                    f"[framing] warning: peer disconnected mid-message "
                    f"({len(buf)} trailing bytes discarded)"
                )
            return None, b""

        buf += chunk
