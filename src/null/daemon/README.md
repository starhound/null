# Null operator daemon (PTY sessions + auth + UI mount)

Product-side component in `src/null/daemon/session_daemon.py`: the daemon owns
real PTYs, so the browser tab is just an attachment. Closing/refreshing a tab
never kills an agent; reconnecting replays the session's output ring and
continues against the same PID and terminal state. In product mode it also
mounts `null.ui.Assets(configured_origin)` and exposes the `/auth/*` gate;
`factory_handler` is the mount point for the product factory API
(`/review/queue`, `/work_orders/...`).

Stdlib-only; the compiled operator bundle comes from `src/null/ui/operator.zip`.

## Mounting in the product service

```python
from null.daemon.session_daemon import AUTH_PRODUCT, SessionDaemon, create_server

def factory(req):
    # req = {method, path, query, headers, body, auth}
    # Runs only after auth + cookie Origin/CSRF checks.
    # Return (status, json_payload[, extra_headers]) or None to fall through.
    ...

daemon = SessionDaemon(
    allowed_origin="http://127.0.0.1:18124",  # configured origin, never Host
    auth_mode=AUTH_PRODUCT,
    auth_token=token_from_owner_only_file,
    bootstrap_ttl_seconds=60.0,
    factory_handler=factory,
)
server, port = await create_server(daemon, port=18124)
```

- Assets: `GET /launch` and `/launch.js` are public; `/review` and `/review/*`
  require a valid session (`401` without one) and are served byte-for-byte with
  `Assets` headers (CSP, `Referrer-Policy: no-referrer`, `no-store`).
- `/auth/*` and `/sessions*` are built in. `/sessions/{id}/pty` upgrades with
  auth + exact `Origin` in product mode. Unknown API paths go to
  `factory_handler`; if it returns `None`, `404`.
- CLI stand-alone: `python3 -m null.daemon --auth-mode product
  --token-file ... --allowed-origin ...` (loopback only; with `PYTHONPATH=src`
  or installed package).

## HTTP + WebSocket contract

| Route | Purpose |
|---|---|
| `GET /sessions` | live session list for the GUI session strip: `{sessions:[view]}` |
| `POST /sessions` | spawn PTY: `{session_id?, argv[], cwd?, env?, cols?, rows?, label?, run_id?, work_order_id?}` (fixture/controller seam) |
| `GET /sessions/{id}` | one session view |
| `DELETE /sessions/{id}` | kill process group and remove |
| `GET /sessions/{id}/pty?client_id=<id>` | WebSocket upgrade; attach to live PTY |

Session view: `session_id`, `label`, `argv`, `cwd`, `run_id`,
`work_order_id`, `status` (`running|exited`), `exit_code`, `cols`, `rows`,
`pid`, `attached_clients`, `writer_client_id`, `output_bytes_total`,
`replay_bytes`, `created_at`, `updated_at`.

### WebSocket protocol

- **Server → client binary frames:** raw PTY output bytes. On attach the server
  first sends replay from the output ring, then live bytes (ring default 1 MiB,
  `replay_truncated` flags a gap). Browser writes them to `xterm.write(new Uint8Array(buf))`.
- **Server → client text frames:** JSON controls:
  - `{"type":"attached","session":{...},"client_id":"...","writer":bool,"replay_bytes":N,"replay_truncated":bool,"output_bytes_total":N}`
  - `{"type":"control_granted"}` / `{"type":"control_revoked"}` / `{"type":"observer"}`
  - `{"type":"writer_changed","writer_client_id":str|null}`
  - `{"type":"resize","cols":int,"rows":int,"by":str}`
  - `{"type":"exit","status":"exited","exit_code":int}`
  - `{"type":"error","code":"not_writer"|"bad_control","message":str}`
  - `{"type":"pong"}`
- **Client → server binary frames:** keyboard/input bytes; only accepted from the
  current writer.
- **Client → server text frames:** JSON controls:
  - `{"type":"resize","cols":int,"rows":int}` (writer only; sends `TIOCSWINSZ` and
    broadcasts the resize event to every attached client)
  - `{"type":"take_control"}` / `{"type":"release_control"}`
  - `{"type":"ping"}`

### Writer lease

- First attached client holds input control (`attached.writer: true` +
  `control_granted`). Additional tabs are read-only observers and receive
  `not_writer` for input/resize until they call `take_control`.
- `take_control` atomically transfers the lease (`control_granted` to requester,
  `control_revoked` to old writer, `writer_changed` to everyone).
- When the writer disconnects, the oldest remaining observer is promoted
  automatically (`control_granted`); with no clients left, writer is `null`.
- The lease is connection-bound, not a timer. A disconnected tab cannot write;
  the PTY and its process keep running until the session exits or is deleted.
- **Writer lease gates input and resize only — never output.** Every attached
  client (writer or observer) receives every PTY output byte frame; the daemon
  broadcasts to all clients, and the test asserts writer/observer buffers are
  byte-for-byte identical after a handoff. The browser `onmessage` binary
  handler must therefore be unconditional (do not wrap `xterm.write` in
  `if (isWriter)` or pause it on `control_revoked`); `control_revoked` only
  disables local keyboard input and resize. After a handoff, log frames at
  three layers: daemon WS send, browser WS receive, `xterm.buffer.active`
  contents in each tab.

## Browser wiring (for the htmx panel)

- Keep the terminal controller separate from htmx swaps: refresh the factory
  dashboard without tearing down the xterm canvas or WebSocket; the session
  strip only informs the controller which `session_id` is live.
- On attach: open `ws://<same-origin>/sessions/{id}/pty?client_id=<tab-id>`,
  send binary `ws.send(encoder.encode(data))` for xterm `onData`, send JSON
  `resize` from `ResizeObserver`, and call `terminal.resize(cols, rows)` on
  incoming `resize` events. Focus/keyboard capture only while the slide-over
  is active; `ctrl+shift+d` closes the socket (detach), not the session.
- Reconnect uses a fresh WS to the same `session_id`; the replay restores the
  screen state. If `replay_truncated` is true, the product should supply a
  server-side grid snapshot (current ring is bounded replay for the prototype).
- Security: see Auth gate below. Fixture mode is loopback-only and
  unauthenticated; product mode refuses to start without an explicit token file
  + allowed origin and enforces cookie/CSRF/Origin on every request/upgrade.

## Auth gate (product mode)

`fixture-none` (default) always binds `127.0.0.1` only — there is no `--host`
flag — and prints `"auth":{"mode":"fixture-none","loopback_only":true}` at
startup. Use it only for local development/tests; never put it behind a proxy
or connect it to a network-facing product UI.

Product mode is an explicit startup gate:

```sh
chmod 600 /path/to/auth.token      # >= 16 chars; group/world-readable refused
python3 session_daemon.py \
  --auth-mode product \
  --token-file /path/to/auth.token \
  --allowed-origin http://127.0.0.1:PORT
```

- Missing `--token-file`, missing `--allowed-origin`, missing token file, or
  loose permissions cause a non-zero exit before binding a port.
- HTTP requests need either `Authorization: Bearer <token>` (local API/tooling)
  or a session cookie. `POST /auth/session` with the bearer token exchanges it
  for an `HttpOnly; SameSite=Strict` session cookie plus a CSRF token/cookie
  (`csrf_token` in the JSON response). Browser JS never receives the bearer
  token; the same-origin product shell/launcher owns that exchange. Put
  `Secure` on both cookies when serving over HTTPS.
- Cookie-authenticated `POST`/`DELETE` require both `X-CSRF-Token` and the exact
  `Origin`; missing/wrong returns `403 csrf_failed` / `403 bad_origin`.
  Unauthenticated requests return `401`.
- WebSocket upgrades require valid auth and, in product mode, the exact
  `Origin` header (`401 unauthorized` / `403 bad_origin` before 101).

### Launcher bootstrap (one-use fragment code)

- The launcher (which holds the bearer token) mints a code with
  `POST /auth/bootstrap-code` (`Authorization: Bearer <token>` only; a browser
  cookie session cannot mint codes). Response: `{code, expires_in, redirect:
  "/review"}`; code is ≥32 base64url chars, default TTL 60 s (override with
  `--bootstrap-ttl-seconds` for tests).
- The daemon stores **only `sha256(code)` + expiry**, never the code itself.
- `POST /auth/bootstrap` consumes the code atomically under a lock (pop before
  issuing any cookie), with body `application/x-www-form-urlencoded`
  `code=<code>` and the exact `Origin`. `code` in the query string is rejected
  (`400 bad_request`). Wrong/missing `Origin` is rejected `403 bad_origin`
  **without burning the code**; invalid/expired/replayed codes return
  `403 bootstrap_invalid` / `403 bootstrap_expired` with no cookies.
- Success is `303 See Other` with `Location: /review`, `HttpOnly;
  SameSite=Strict` session cookie + CSRF cookie (same session store/TTL as
  `/auth/session`). Concurrent replays of the same code race at the lock:
  exactly one wins, the other gets `403 bootstrap_invalid`.
- The product launch page (`/launch`) should keep `Referrer-Policy:
  no-referrer` and CSP `connect-src 'self'; form-action 'none'`, strip the
  fragment with `history.replaceState`, and submit via same-origin `fetch()`
  POST (CORS mode preserves the real `Origin` even with `no-referrer`). The
  reference daemon serves an authenticated minimal `GET /review` page so the
  redirect can be followed locally; the product shell serves the real UI.
- Sessions are daemon-memory and TTL-bound (12 h in the reference). Restarting
  the daemon invalidates them and pending bootstrap codes; it is a loopback
  reference, not a TLS terminator.

## Interpreter notes

- PTY sessions are spawned with `setsid` + `TIOCSCTTY`, so full-screen TUIs and
  job control work; resize uses `TIOCSWINSZ` on the master.
- `DELETE` kills the process group. Exited sessions stay listed with
  `status: exited` / `exit_code` until deleted (history/attach replay).
- Stdlib-only: Python 3.12+; tests need no browser/GPU/display.

## Test

```sh
python3 tests/unit/test_operator_daemon.py
```

Covers: live list after spawn; WS attach/replay; writer input reaches the PTY;
detach keeps same PID and session running; reattach replays prior output and
continues process state (N=1 then N=2); resize event changes live PTY size;
observer input/resize rejected; `take_control` transfer; writer disconnect
auto-promotes the observer; fixture loopback-only startup; product-mode startup
refuses missing/insecurely-permissioned auth config; 401/403 gates for HTTP,
CSRF, Origin, and WebSocket upgrades; cookie exchange and writer attach;
bearer-only bootstrap-code minting; origin-preserving one-use redeem (303 to
`/review` + HttpOnly cookie); query-string rejection; wrong-origin code not
burned; concurrent replay exactly one winner; TTL expiry rejection; mounted UI
asset access (`/launch` public, `/review` + `/review/panel.js` cookie-gated);
factory handler mounted behind auth/CSRF (401 without auth, cookie POST blocked
before handler without CSRF, bearer GET and cookie+CSRF POST reach it).
