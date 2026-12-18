# PTY session daemon (GUI "Drop in" reference)

Reference session plane for the GUI pivot: the daemon owns real PTYs, so the
browser tab is just an attachment. Closing/refreshing a tab never kills an
agent; reconnecting replays the session's output ring and continues against the
same PID and terminal state.

`session_daemon.py` is a stdlib-only reference (like the factory API fixture);
the product handler should own the same HTTP/WS contract.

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
- Security (product): same-origin UI + daemon, secure session cookie + CSRF on
  review mutations, strict `Origin` check on the WebSocket handshake; no bearer
  tokens in browser JS. Fixture supports `--allowed-origin <origin>` and rejects
  mismatched/missing Origin when set; tests omit Origin as a non-browser client.

## Interpreter notes

- PTY sessions are spawned with `setsid` + `TIOCSCTTY`, so full-screen TUIs and
  job control work; resize uses `TIOCSWINSZ` on the master.
- `DELETE` kills the process group. Exited sessions stay listed with
  `status: exited` / `exit_code` until deleted (history/attach replay).
- Stdlib-only: Python 3.12+; tests need no browser/GPU/display.

## Test

```sh
python3 prototype/terminal_sessions/test_session_daemon.py
```

Covers: live list after spawn; WS attach/replay; writer input reaches the PTY;
detach keeps same PID and session running; reattach replays prior output and
continues process state (N=1 then N=2); resize event changes live PTY size;
observer input/resize rejected; `take_control` transfer; writer disconnect
auto-promotes the observer.
