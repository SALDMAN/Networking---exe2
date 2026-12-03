# EX2 Application Protocol (v1)

This document defines the application-layer protocol spoken between the
**client**, the **proxy** and the **server**. The client and the proxy/server
cannot tell each other apart: the proxy speaks exactly the same protocol as
the server.

```
client  <--TCP-->  proxy  <--TCP-->  server  --HTTPS-->  OpenAI API
```

---

## 1. Transport and framing

| Property | Value |
|----------|-------|
| Transport | TCP (raw sockets) |
| Encoding | UTF-8 |
| Message format | exactly **one JSON object** per message |
| Message delimiter | a single newline byte `\n` (0x0A) after the object |
| Max message size | 64 KiB (65,536 bytes) including the `\n` |

**Why a delimiter is needed.** TCP is a byte stream, not a message stream.
One `send()` on one side does **not** equal one `recv()` on the other side: a
single `recv()` can return half a message, exactly one message, or one and a
half messages (e.g. when two requests are sent quickly). So the receiver needs
a rule that says where a message ends.

**Why `\n`.** `json.dumps()` never puts a raw newline inside its output (a
newline inside a string is escaped as the two characters `\` `n`). So the
byte `0x0A` can only appear at the end of a message and never inside one.
That makes `\n` a safe, simple delimiter. It is also easy to read in Wireshark
("Follow TCP Stream" shows one message per line).

**Receiving algorithm (`recv_line`).** Every component keeps a receive buffer per
connection:

1. If the buffer already contains `\n`, split at the first `\n`. The part
   before it is one complete message. The rest stays in the buffer for the
   next call.
2. Otherwise call `recv()` and append the bytes to the buffer, then go back to step 1.
3. If `recv()` returns `b""`, the peer has closed the connection:
   * empty buffer: a clean close, end the session.
   * non-empty buffer: **disconnect in the middle of a message**. The partial
     bytes are logged and thrown away. No response is sent, because nobody is
     left to receive it.
4. If the buffer grows past 64 KiB with no `\n`, the receiver sends a
   `MESSAGE_TOO_LARGE` error and closes the connection. It cannot reliably
   find where the next message starts.

---

## 2. Requests

```json
{"mode": "calc", "data": {"expr": "sin(2+3*4)"}, "options": {"cache": true}}
{"mode": "gpt",  "data": {"prompt": "Write a short summary about computer networks"}, "options": {}}
```

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `mode` | string | yes | Request type: `"calc"` or `"gpt"` |
| `data` | object | yes | Mode-specific payload (see below) |
| `options` | object | no | Processing options. Missing = `{}` |
| `options.cache` | boolean | no (default `true`) | `false` = do not use any cache (proxy or server) for this request: no lookup, no store |

Unknown extra fields are ignored. They are **not** part of the cache key.

### 2.1 `mode = "calc"`

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `data.expr` | string, 1-500 chars | yes | Arithmetic or logical expression |

The expression is parsed with Python's `ast` module and evaluated by walking
the tree (**`eval()` is never used**). Anything not on this list is rejected:

| Category | Allowed |
|----------|---------|
| Numbers | int and float literals (`3`, `2.5`, `1e3`) |
| Constants | `pi`, `e` |
| Arithmetic | `+ - * / // % **`, unary `-` `+`, parentheses |
| Functions | `sin cos tan sqrt log exp max min abs` |
| Comparisons | `< <= == != > >=`, including chains (`1 < 2 < 3` means `1<2 and 2<3`) |
| Logic | `and`, `or`, `not` |

**Not allowed:** the literals `True` / `False`, strings, variables, attribute
access, indexing, lambdas, imports, or any other function.

### 2.2 `mode = "gpt"`

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `data.prompt` | string, 1-4000 chars | yes | Text sent to the language model |

The server forwards the prompt to the OpenAI API (`gpt-4o-mini`). The API key
is read from `.env` (`OPENAI_API_KEY`). It is never in the code or the ZIP. If
there is no key, or the API call fails or times out (20 s), the server falls back
to a local stub, so the system always works. Only the prompt text is sent to
OpenAI.

---

## 3. Responses

Every request that reaches a component as a complete message gets **exactly
one** response, on the same connection and in the same order as the requests.

### 3.1 Success

```json
{"ok": true, "result": 7, "meta": {"from_cache": false, "took_ms": 1}}
```

| Field | Type | Always | Meaning |
|-------|------|--------|---------|
| `ok` | `true` | yes | Success marker |
| `result` | number / boolean / string | yes | The answer (see 3.3) |
| `meta.from_cache` | boolean | yes | `true` = the **server** answered from its own cache |
| `meta.took_ms` | integer | yes | Processing time in ms, measured by whoever sent the response |
| `meta.source` | `"openai"` / `"stub"` | gpt only | Who actually produced the GPT answer |
| `meta.proxy_cache` | `"hit"` / `"miss"` / `"bypass"` | only through the proxy | What the proxy did (see 5) |

### 3.2 Error

```json
{"ok": false, "error": "Bad expression: division by zero", "code": "MATH_ERROR"}
```

| Field | Type | Meaning |
|-------|------|---------|
| `ok` | `false` | Error marker |
| `error` | string | Message for a person to read |
| `code` | string | Error code a program can check (table below) |

| `code` | Sent by | When | Connection after |
|--------|---------|------|------------------|
| `BAD_JSON` | server, proxy | Message is not valid UTF-8 / JSON | stays open |
| `BAD_REQUEST` | server, proxy | JSON is not an object, `data` missing, `expr`/`prompt` missing, wrong type or too long | stays open |
| `UNKNOWN_MODE` | server | `mode` is not `calc` / `gpt` | stays open |
| `BAD_EXPR` | server | Syntax error, or an element that is not allowed | stays open |
| `MATH_ERROR` | server | Division by zero, `sqrt(-1)`, `log(0)`, overflow, result is NaN/inf | stays open |
| `LIMIT_EXCEEDED` | server | Safety limit hit (see 3.4) | stays open |
| `MESSAGE_TOO_LARGE` | server, proxy | More than 64 KiB without `\n` | **closed** |
| `UPSTREAM_UNAVAILABLE` | proxy | Cache miss **and** the server cannot be reached / did not answer | stays open |
| `INTERNAL_ERROR` | server, proxy | Unexpected bug (caught, so the thread does not crash) | stays open |

### 3.3 Result types (boolean representation)

| Expression | `result` | Rule |
|------------|----------|------|
| `1+2*3` | `7` | int operations stay int |
| `7/2`, `sqrt(16)` | `3.5`, `4.0` | `/` and math functions give float |
| `1 < 2` | `true` | comparisons give a **JSON boolean** |
| `1 < 2 and 3 >= 4` | `false` | `and` / `or` / `not` always give a JSON boolean |
| `2 and 3` | `true` | numbers in logic: `0` = false, anything else = true |
| prompt | `"..."` | gpt gives a string |

Why JSON `true`/`false`: they are real JSON types. They cannot be confused with
the numbers `1`/`0`, and every client can show them correctly.

* `and` / `or` **short-circuit** like Python: `0 and (1/0)` gives `false`
  with no division error.
* **Arithmetic on a boolean is rejected** (`(1<2) + 1` gives `BAD_EXPR`). This keeps
  numbers and truth values separate.

### 3.4 Safety limits (server)

| Limit | Value | Why |
|-------|-------|-----|
| Expression length | 500 chars | prevents huge parse trees |
| Exponent in `**` | absolute value at most 1000 | `9**9**9` would freeze the server |
| Prompt length | 4000 chars | cost / abuse |

---

## 4. Connection lifecycle (persistent connections)

1. The client opens **one** TCP connection and sends requests one after another,
   each followed by its response (request, response, request, response...).
2. The server/proxy keeps the connection open after each response and waits for
   the next request. It does not close after one request.
3. Errors such as `BAD_JSON` do **not** close the connection. The next valid
   request is served normally.
4. When finished, the client calls `shutdown(SHUT_WR)` and then `close()`. The
   other side's `recv()` returns `b""` (a FIN shows in Wireshark). It closes its
   side too.
5. Timeouts: the client waits up to **30 s** for a response. The proxy waits up
   to **30 s** for the server. The server waits up to **20 s** for OpenAI. That
   is shorter, so the stub fallback arrives before the proxy/client give up.

---

## 5. Proxy and cache

### 5.1 Cache key

```python
json.dumps({"mode": req["mode"], "data": req["data"]},
           sort_keys=True, separators=(",", ":"), ensure_ascii=False)
```

* **`mode` + `data` only.** `options` are not part of the key. They control
  *how* the request is processed, not *what the answer is*. With `options` in the
  key, `{"cache": true}` and a missing `options` would be stored as two copies of the
  same answer.
* **`sort_keys=True`**: JSON objects are unordered, so `{"a":1,"b":2}` and
  `{"b":2,"a":1}` give the same key.
* **No expression normalisation**: `"1+2"` and `"1 + 2"` are *different* keys.
  The result is still correct, just a missed chance to reuse a cached answer.
  Normalising text safely would mean the proxy has to parse expressions too.
* The server's own cache uses the same key.

### 5.2 `options.cache = false`

The proxy skips its cache completely: **no lookup and no store**. It forwards
the request unchanged, so the server also skips its cache. The response is
marked `meta.proxy_cache = "bypass"`.

### 5.3 Flow

```
request from client
   |-- not JSON / not an object --> proxy answers BAD_JSON / BAD_REQUEST itself
   |-- options.cache == false ----> forward, reply (proxy_cache="bypass")
   |-- key in cache (HIT) --------> reply from cache (proxy_cache="hit")
   |                                *** server is NOT contacted ***
   `-- MISS ----------------------> forward to server
                                     |-- server down / no answer --> UPSTREAM_UNAVAILABLE
                                     `-- response --> store if ok:true, reply (proxy_cache="miss")
```

* The proxy *must* parse the JSON anyway to compute the key, so it answers bad
  JSON itself instead of forwarding it. A request that is valid JSON but invalid
  (e.g. unknown mode) is forwarded. The server decides what is valid.
* **Only `ok: true` responses are cached.** Errors such as
  `UPSTREAM_UNAVAILABLE` are temporary and must not stick in the cache.
* GPT answers are cached too. The model can answer the same prompt differently
  each time, so the cache returns the first saved answer. This is fast and saves
  API cost. A fresh answer can be requested with `options.cache=false`.

### 5.4 Eviction policy: LRU

* Capacity = `--cache-size` entries (default 64).
* Built on an `OrderedDict`. A **hit** moves the entry to the "most recently
  used" end. An **insert** adds at that end and, if over capacity, removes the
  entry at the front (the **least recently used**).
* Why LRU: requests that were used recently are likely to be repeated (the same
  user repeating a request). Every operation is O(1).
* One lock protects the cache, because every client thread shares it. The proxy
  counts `hits` / `misses` and prints them in its log.

### 5.5 Upstream connection (proxy to server)

For every cache miss the proxy opens a **new TCP connection** to the server,
sends one request, reads one response and closes it. (The client-to-proxy
connection is still persistent. The two connections do not have to work the
same way.)

* In Wireshark a cache **hit** shows as *no traffic at all* to port 5555. A
  **miss** shows a full handshake, request, response and close. Scenario 2 is very
  easy to show.
* If the server restarts, nothing needs to be recovered. The next miss just
  connects again.
* The cost is an extra TCP handshake on every miss. That is fine on localhost.

### 5.6 Server down

* **Cached request**: answered from the cache as usual (`proxy_cache = "hit"`).
  The server is not needed.
* **Request not in the cache**: `connect()` fails right away (connection refused).
  The proxy immediately replies
  `{"ok": false, "error": "Server unavailable and response not cached", "code": "UPSTREAM_UNAVAILABLE"}`.
  The client connection stays open, so cached requests keep working.

---

## 6. Examples

```text
C->S  {"mode":"calc","data":{"expr":"1+2*3"},"options":{"cache":true}}
S->C  {"ok":true,"result":7,"meta":{"from_cache":false,"took_ms":0}}

C->S  {"mode":"calc","data":{"expr":"1 < 2 < 3"}}
S->C  {"ok":true,"result":true,"meta":{"from_cache":false,"took_ms":0}}

C->S  {this is not json
S->C  {"ok":false,"error":"Bad JSON: Expecting property name ...","code":"BAD_JSON"}

C->P  {"mode":"calc","data":{"expr":"sqrt(16)"},"options":{"cache":true}}    (2nd time)
P->C  {"ok":true,"result":4.0,"meta":{"from_cache":false,"took_ms":0,"proxy_cache":"hit"}}

C->P  {"mode":"gpt","data":{"prompt":"count to 10"}}   (server is down, not cached)
P->C  {"ok":false,"error":"Server unavailable and response not cached","code":"UPSTREAM_UNAVAILABLE"}
```
