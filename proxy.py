# proxy.py
"""
EX2 - Application-layer caching proxy (JSON-over-TCP).

        client  <--TCP-->  proxy  <--TCP-->  server

Run:
    py proxy.py --listen-port 5554 --server-port 5555 --cache-size 64
    py client.py --host 127.0.0.1 --port 5554 --mode calc --expr "sqrt(16)"

The proxy speaks the same newline-delimited JSON protocol as server.py
(see protocol.md), so the client cannot tell them apart:
    1. Reads each complete '\\n'-delimited request from the persistent client socket.
    2. Validates outer JSON structure (answering BAD_JSON / BAD_REQUEST itself).
    3. If options.cache is false, bypasses the cache and forwards directly
       (meta.proxy_cache = "bypass").
    4. On a cache HIT, replies immediately from the thread-safe LRU cache
       (meta.proxy_cache = "hit") without contacting the server.
    5. On a cache MISS, opens a fresh TCP connection to the server, caches
       ok=true responses, and replies (meta.proxy_cache = "miss"), or returns
       UPSTREAM_UNAVAILABLE if the server cannot be reached.
"""
import argparse
import collections
import copy
import json
import socket
import threading
import time
from typing import Any, Dict, Optional

from framing import MessageTooLargeError, recv_line, send_json

UPSTREAM_TIMEOUT_S = 30.0  # protocol.md §4: proxy waits up to 30 s for the server


# ======================================================================
# Cache
# ======================================================================
def cache_key(request: Dict[str, Any]) -> str:
    """
    Return a canonical cache key string from `mode` + `data` (protocol.md §5.1).

    * `options` and unknown extra fields are excluded.
    * `sort_keys=True` treats unordered JSON objects identically.
    * Bypassing when `options.cache == false` is handled in `handle_request()`.
    """
    return json.dumps(
        {"mode": request.get("mode"), "data": request.get("data")},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


class ProxyCache:
    """
    Thread-safe LRU cache storing response dicts keyed by cache_key() (protocol.md §5.4).

    Uses OrderedDict + threading.Lock:
    * get() moves a hit to the most-recently-used end and increments `hits`/`misses`.
    * put() inserts/updates at the most-recently-used end and evicts the least
      recently used entry (front) when capacity is exceeded.
    * Deep-copies stored dicts so per-response metadata edits (e.g. proxy_cache)
      cannot mutate cached entries across concurrent requests.
    """

    def __init__(self, capacity: int):
        self.capacity = capacity
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._entries: "collections.OrderedDict[str, Dict[str, Any]]" = (
            collections.OrderedDict()
        )

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if key not in self._entries:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return copy.deepcopy(self._entries[key])

    def put(self, key: str, response: Dict[str, Any]) -> None:
        if self.capacity <= 0:
            return
        with self._lock:
            self._entries[key] = copy.deepcopy(response)
            self._entries.move_to_end(key)
            if len(self._entries) > self.capacity:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# ======================================================================
# Upstream (server-facing)
# ======================================================================
def forward_to_server(server_host: str, server_port: int,
                      request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Open a fresh TCP connection to the real server, send ONE framed request,
    read ONE response dict, and close cleanly (protocol.md §5.5).
    Returns None if the server is unreachable, times out, or returns an invalid
    / incomplete response so the caller can reply with UPSTREAM_UNAVAILABLE.
    """
    try:
        with socket.create_connection(
            (server_host, server_port), timeout=UPSTREAM_TIMEOUT_S
        ) as upstream:
            send_json(upstream, request)
            line, _ = recv_line(upstream, b"")
            try:
                upstream.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            if line is None:
                return None

            resp = json.loads(line.decode("utf-8"))
            if not isinstance(resp, dict):
                return None
            return resp
    except (OSError, MessageTooLargeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"[proxy] upstream error ({type(exc).__name__}): {exc}")
        return None


# ======================================================================
# Per-client loop
# ======================================================================
def make_error(message: str, code: str = "BAD_REQUEST") -> Dict[str, Any]:
    """Build a structured error response matching protocol.md §3.2."""
    return {"ok": False, "error": message, "code": code}


def handle_request(msg: Any, cache: ProxyCache,
                   server_host: str, server_port: int) -> Dict[str, Any]:
    """
    Process ONE parsed JSON message according to protocol.md §5.3:
    validate outer shape -> bypass or cache lookup -> forward on miss -> tag meta.
    """
    if not isinstance(msg, dict):
        return make_error("Bad request: expected a JSON object", code="BAD_REQUEST")

    mode = msg.get("mode")
    if not isinstance(mode, str):
        return make_error("Bad request: 'mode' is required (string)", code="BAD_REQUEST")

    data = msg.get("data")
    if not isinstance(data, dict):
        return make_error("Bad request: 'data' is required (object)", code="BAD_REQUEST")

    options = msg.get("options")
    if options is None:
        options = {}
    elif not isinstance(options, dict):
        return make_error("Bad request: 'options' must be an object", code="BAD_REQUEST")

    use_cache = bool(options.get("cache", True))
    started = time.time()

    if not use_cache:
        resp = forward_to_server(server_host, server_port, msg)
        if resp is None:
            return make_error(
                "Server unavailable and response not cached",
                code="UPSTREAM_UNAVAILABLE",
            )
        if resp.get("ok") is True:
            meta = resp.setdefault("meta", {})
            meta["proxy_cache"] = "bypass"
            meta["took_ms"] = int((time.time() - started) * 1000)
        return resp

    key = cache_key(msg)
    cached = cache.get(key)
    if cached is not None:
        meta = cached.setdefault("meta", {})
        meta["proxy_cache"] = "hit"
        meta["took_ms"] = int((time.time() - started) * 1000)
        return cached

    resp = forward_to_server(server_host, server_port, msg)
    if resp is None:
        return make_error(
            "Server unavailable and response not cached",
            code="UPSTREAM_UNAVAILABLE",
        )

    if resp.get("ok") is True:
        cache.put(key, resp)
        meta = resp.setdefault("meta", {})
        meta["proxy_cache"] = "miss"
        meta["took_ms"] = int((time.time() - started) * 1000)
    return resp


def handle_client(conn: socket.socket, addr, cache: ProxyCache,
                  server_host: str, server_port: int) -> None:
    """Serve ONE client connection: many framed requests, one response each."""
    print(f"[proxy] + connection from {addr}")
    buf = b""
    try:
        with conn:
            while True:
                try:
                    line, buf = recv_line(conn, buf)
                except MessageTooLargeError as e:
                    print(f"[proxy] {addr}: {e}")
                    send_json(conn, make_error(str(e), code="MESSAGE_TOO_LARGE"))
                    break

                if line is None:
                    break

                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    send_json(conn, make_error(f"Bad JSON: {e}", code="BAD_JSON"))
                    continue

                try:
                    resp = handle_request(msg, cache, server_host, server_port)
                except Exception as exc:
                    print(f"[proxy] unexpected error handling request from {addr}: {exc}")
                    resp = make_error("Internal proxy error", code="INTERNAL_ERROR")

                send_json(conn, resp)
    except (OSError, BrokenPipeError, ConnectionResetError) as exc:
        print(f"[proxy] socket error with {addr}: {exc}")
    finally:
        print(f"[proxy] - connection from {addr} closed  (hits={cache.hits}, misses={cache.misses})")


# ======================================================================
# Accept loop
# ======================================================================
def serve(listen_host: str, listen_port: int, server_host: str, server_port: int,
          cache_size: int) -> None:
    cache = ProxyCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((listen_host, listen_port))
        srv.listen(16)
        print(f"[proxy] {listen_host}:{listen_port} -> {server_host}:{server_port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = srv.accept()
                threading.Thread(target=handle_client,
                                 args=(conn, addr, cache, server_host, server_port),
                                 daemon=True).start()
        except KeyboardInterrupt:
            print(f"\n[proxy] shutting down (hits={cache.hits}, misses={cache.misses})")


def main() -> None:
    ap = argparse.ArgumentParser(description="EX2 caching proxy")
    ap.add_argument("--listen-host", default="127.0.0.1")
    ap.add_argument("--listen-port", type=int, default=5554)
    ap.add_argument("--server-host", default="127.0.0.1")
    ap.add_argument("--server-port", type=int, default=5555)
    ap.add_argument("--cache-size", type=int, default=64)
    args = ap.parse_args()
    serve(args.listen_host, args.listen_port, args.server_host, args.server_port, args.cache_size)


if __name__ == "__main__":
    main()
