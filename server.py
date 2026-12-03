# server.py
"""
EX2 - Application-layer lab: JSON-over-TCP server.

Run:
    py server.py --host 127.0.0.1 --port 5555 --cache-size 128

The server accepts TCP connections, reads newline-delimited JSON messages
(one JSON object per line terminated by "\\n"), and answers each one with a
single JSON response over the same persistent connection. Two request modes
are supported: mode="calc" and mode="gpt" (see protocol.md).
"""
import argparse
import ast
import collections
import json
import math
import operator
import os
import pathlib
import socket
import threading
import time
from typing import Any, Dict, Optional, Tuple, Union

from framing import MAX_MESSAGE_BYTES, MessageTooLargeError, recv_line, send_json

# ======================================================================
# Safety limits & OpenAI configuration
# ======================================================================
MAX_EXPR_LEN = 500
MAX_PROMPT_LEN = 4000
MAX_EXPONENT = 1000
MAX_INT_BITS = 14_000  # stay safely below Python's 4300-digit JSON int limit

OPENAI_MODEL = "gpt-4o-mini"
OPENAI_TIMEOUT_S = 20.0
_PLACEHOLDER_KEY = "sk-REPLACE_WITH_YOUR_REAL_KEY"

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional
    load_dotenv = None  # type: ignore[assignment]


class LimitExceededError(ValueError):
    """Raised when an expression or prompt exceeds safety bounds."""


class MathError(ValueError):
    """Raised on domain, complex, or non-finite math errors."""


# ======================================================================
# LRU cache (GIVEN)
# ======================================================================
class LRUCache:
    """
    Minimal LRU cache built on OrderedDict.

    * get() moves the key to the "most recently used" end.
    * set() inserts/updates and evicts the LEAST recently used entry
      (the one at the front) when capacity is exceeded.
    """

    def __init__(self, capacity: int = 128):
        self.capacity = capacity
        self._d: "collections.OrderedDict[str, Any]" = collections.OrderedDict()
        self._lock = threading.Lock()  # several client threads share one cache

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key not in self._d:
                return None
            self._d.move_to_end(key)
            return self._d[key]

    def set(self, key: str, value: Any) -> None:
        if self.capacity <= 0:
            return
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            if len(self._d) > self.capacity:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        return len(self._d)


# ======================================================================
# Safe expression evaluation (AST walker, never eval())
# ======================================================================
_ALLOWED_FUNCS = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "sqrt": math.sqrt,
    "log": math.log,
    "exp": math.exp,
    "max": max,
    "min": min,
    "abs": abs,
}
_ALLOWED_CONSTS = {"pi": math.pi, "e": math.e}

_ALLOWED_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_ALLOWED_UNARY_ARITH = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

_ALLOWED_CMP_OPS = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_ORDERING_CMP_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _eval_node(node: ast.AST) -> Union[int, float, bool]:
    """Recursively evaluate a restricted AST node."""
    # --- numbers (reject bool literals because bool subclasses int) ----
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            raise ValueError("boolean literals are not allowed")
        if isinstance(node.value, (int, float)):
            return node.value
        raise ValueError("illegal constant type")

    # --- named constants (pi, e) ---------------------------------------
    if isinstance(node, ast.Name):
        if node.id in _ALLOWED_CONSTS:
            return _ALLOWED_CONSTS[node.id]
        raise ValueError(f"unknown symbol {node.id!r}")

    # --- unary operators (not, -, +) -----------------------------------
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            return not bool(_eval_node(node.operand))
        if type(node.op) in _ALLOWED_UNARY_ARITH:
            val = _eval_node(node.operand)
            if isinstance(val, bool):
                raise ValueError("arithmetic on boolean is not allowed")
            return _ALLOWED_UNARY_ARITH[type(node.op)](val)
        raise ValueError("illegal unary operator")

    # --- binary arithmetic ---------------------------------------------
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BIN_OPS:
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(left, bool) or isinstance(right, bool):
            raise ValueError("arithmetic on boolean is not allowed")
        if isinstance(node.op, ast.Pow) and abs(right) > MAX_EXPONENT:
            raise LimitExceededError(f"exponent exceeds limit ({MAX_EXPONENT})")
        res = _ALLOWED_BIN_OPS[type(node.op)](left, right)
        if isinstance(res, complex):
            raise MathError("complex result is not supported")
        if isinstance(res, int) and res.bit_length() > MAX_INT_BITS:
            raise LimitExceededError("integer result exceeds size limit")
        return res

    # --- function calls ------------------------------------------------
    if isinstance(node, ast.Call):
        if node.keywords:
            raise ValueError("keyword arguments are not allowed")
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
            raise ValueError("illegal function call")
        args = [_eval_node(a) for a in node.args]
        if any(isinstance(a, bool) for a in args):
            raise ValueError("math functions do not accept booleans")
        fn = _ALLOWED_FUNCS[node.func.id]
        try:
            return fn(*args)
        except ValueError as exc:
            if fn not in (max, min, abs):
                raise MathError(str(exc)) from exc
            raise

    # --- comparisons (including chained comparisons like 1 < 2 < 3) ----
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left)
        for op, comp_node in zip(node.ops, node.comparators):
            op_type = type(op)
            if op_type not in _ALLOWED_CMP_OPS:
                raise ValueError(f"illegal comparison operator {op_type.__name__}")
            right = _eval_node(comp_node)
            # Keep numbers and booleans distinct so Python's True == 1 does not leak.
            if isinstance(left, bool) or isinstance(right, bool):
                if op_type in _ORDERING_CMP_OPS or isinstance(left, bool) != isinstance(right, bool):
                    raise ValueError("cannot compare boolean with number")
            if not _ALLOWED_CMP_OPS[op_type](left, right):
                return False
            left = right
        return True

    # --- short-circuiting logical operators (and / or) -----------------
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            for value_node in node.values:
                if not bool(_eval_node(value_node)):
                    return False
            return True
        if isinstance(node.op, ast.Or):
            for value_node in node.values:
                if bool(_eval_node(value_node)):
                    return True
            return False
        raise ValueError("illegal boolean operator")

    raise ValueError("illegal expression")


def safe_eval_expr(expr: str) -> Union[int, float, bool]:
    """
    Parse `expr` and evaluate it safely without eval().

    Returns int/float for arithmetic expressions and bool (serialized as JSON
    true/false) for comparisons and logical expressions.
    """
    if not expr or not expr.strip():
        raise ValueError("empty expression")
    if len(expr) > MAX_EXPR_LEN:
        raise LimitExceededError(f"expression exceeds {MAX_EXPR_LEN} characters")

    tree = ast.parse(expr, mode="eval")
    val = _eval_node(tree.body)

    if isinstance(val, bool):
        return val
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        raise MathError("result is not finite")
    return val


# ======================================================================
# GPT component (OpenAI API with stub fallback)
# ======================================================================
def _get_openai_api_key() -> Optional[str]:
    """Load OPENAI_API_KEY from .env (if present) or environment variables."""
    if load_dotenv is not None:
        env_path = pathlib.Path(__file__).with_name(".env")
        load_dotenv(dotenv_path=env_path)
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key or key == _PLACEHOLDER_KEY:
        return None
    return key


def _stub_gpt(prompt: str, note: str = "") -> str:
    prefix = f"[GPT-STUB {note}] " if note else "[GPT-STUB] "
    return f"{prefix}Received a prompt of {len(prompt)} characters."


def call_gpt(prompt: str) -> Tuple[str, str]:
    """
    Send `prompt` to OpenAI when OPENAI_API_KEY is configured, otherwise fall
    back to a local stub so the system runs without an API key.

    Returns (answer_text, source) where source is "openai" or "stub".
    """
    api_key = _get_openai_api_key()
    if not api_key:
        return _stub_gpt(prompt), "stub"

    try:
        from openai import OpenAI
    except ImportError:
        print("[server] warning: 'openai' package not installed; using GPT stub")
        return _stub_gpt(prompt, "openai package missing"), "stub"

    try:
        client = OpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT_S)
        completion = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[{"role": "user", "content": prompt}],
        )
        content = (completion.choices[0].message.content or "").strip()
        if not content:
            return _stub_gpt(prompt, "empty API response"), "stub"
        return content, "openai"
    except Exception as exc:
        # Log the error type/message without exposing the API key.
        print(f"[server] OpenAI call failed ({type(exc).__name__}); falling back to stub")
        return _stub_gpt(prompt, "API fallback"), "stub"


# ======================================================================
# Request handling
# ======================================================================
def make_error(message: str, code: str = "BAD_REQUEST") -> Dict[str, Any]:
    """Build a structured error response matching protocol.md."""
    return {"ok": False, "error": message, "code": code}


def _cache_key(mode: str, data: Dict[str, Any]) -> str:
    """Canonical cache key from mode + data (options excluded, keys sorted)."""
    return json.dumps(
        {"mode": mode, "data": data},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def handle_request(msg: Any, cache: LRUCache) -> Dict[str, Any]:
    """
    Validate ONE parsed request dict and return ONE response dict.
    Pure application logic (no sockets) for straightforward unit testing.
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
    key = _cache_key(mode, data)

    if use_cache:
        hit = cache.get(key)
        if hit is not None:
            took = int((time.time() - started) * 1000)
            meta: Dict[str, Any] = {"from_cache": True, "took_ms": took}
            if mode == "gpt" and isinstance(hit, dict):
                meta["source"] = hit.get("source", "stub")
                return {"ok": True, "result": hit["result"], "meta": meta}
            return {"ok": True, "result": hit, "meta": meta}

    source: Optional[str] = None
    try:
        if mode == "calc":
            expr = data.get("expr")
            if not expr or not isinstance(expr, str):
                return make_error("Bad request: 'expr' is required (string)", code="BAD_REQUEST")
            result: Any = safe_eval_expr(expr)
        elif mode == "gpt":
            prompt = data.get("prompt")
            if not prompt or not isinstance(prompt, str):
                return make_error("Bad request: 'prompt' is required (string)", code="BAD_REQUEST")
            if len(prompt) > MAX_PROMPT_LEN:
                return make_error(
                    f"Limit exceeded: prompt exceeds {MAX_PROMPT_LEN} characters",
                    code="LIMIT_EXCEEDED",
                )
            result, source = call_gpt(prompt)
        else:
            return make_error(f"Bad request: unknown mode {mode!r}", code="UNKNOWN_MODE")
    except LimitExceededError as e:
        return make_error(f"Limit exceeded: {e}", code="LIMIT_EXCEEDED")
    except (MathError, ZeroDivisionError, OverflowError) as e:
        return make_error(f"Math error: {e}", code="MATH_ERROR")
    except (ValueError, SyntaxError, TypeError) as e:
        return make_error(f"Bad expression: {e}", code="BAD_EXPR")

    took = int((time.time() - started) * 1000)
    if use_cache:
        cache_entry = {"result": result, "source": source} if mode == "gpt" else result
        cache.set(key, cache_entry)

    meta = {"from_cache": False, "took_ms": took}
    if source is not None:
        meta["source"] = source
    return {"ok": True, "result": result, "meta": meta}


# ======================================================================
# Per-connection persistent loop
# ======================================================================
def handle_client(conn: socket.socket, addr, cache: LRUCache) -> None:
    """Serve ONE client over a persistent TCP connection until disconnect."""
    print(f"[server] + connection from {addr}")
    buf = b""
    try:
        with conn:
            while True:
                try:
                    line, buf = recv_line(conn, buf)
                except MessageTooLargeError as e:
                    print(f"[server] {addr}: {e}")
                    send_json(conn, make_error(str(e), code="MESSAGE_TOO_LARGE"))
                    break

                if line is None:
                    break  # clean EOF or logged mid-message disconnect

                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    send_json(conn, make_error(f"Bad JSON: {e}", code="BAD_JSON"))
                    continue

                try:
                    resp = handle_request(msg, cache)
                except Exception as exc:
                    print(f"[server] unexpected error handling request from {addr}: {exc}")
                    resp = make_error("Internal server error", code="INTERNAL_ERROR")

                send_json(conn, resp)
    except (OSError, BrokenPipeError, ConnectionResetError) as exc:
        print(f"[server] socket error with {addr}: {exc}")
    finally:
        print(f"[server] - connection from {addr} closed")


# ======================================================================
# Accept loop (GIVEN)
# ======================================================================
def serve(host: str, port: int, cache_size: int) -> None:
    cache = LRUCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(16)
        print(f"[server] listening on {host}:{port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = srv.accept()
                threading.Thread(
                    target=handle_client, args=(conn, addr, cache), daemon=True
                ).start()
        except KeyboardInterrupt:
            print("\n[server] shutting down")


def main() -> None:
    ap = argparse.ArgumentParser(description="EX2 JSON-over-TCP server (calc / gpt)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5555)
    ap.add_argument("--cache-size", type=int, default=128)
    args = ap.parse_args()
    serve(args.host, args.port, args.cache_size)


if __name__ == "__main__":
    main()
