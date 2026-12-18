#!/usr/bin/env python3
"""Reference PTY session daemon for the Null GUI's "Drop in" terminal.

A session is a real PTY owned by the daemon, independent of any browser tab:
closing/reconnecting a WebSocket never kills the process. The daemon exposes:

  POST   /sessions          spawn a PTY session (fixture/controller seam)
  GET    /sessions          live session list for the GUI strip
  GET    /sessions/{id}     one session view
  DELETE /sessions/{id}     kill session process group and remove it
  GET    /sessions/{id}/pty WebSocket attach (same port / same origin)

WebSocket protocol (after HTTP 101 upgrade):
  server -> client  binary frames = raw PTY output bytes (replay first, then live)
  server -> client  text frames   = JSON control events
      {"type":"attached","session":{...},"client_id":"...","writer":bool,
       "replay_bytes":N,"replay_truncated":bool,"output_bytes_total":N}
      {"type":"control_granted"} {"type":"control_revoked"}
      {"type":"writer_changed","writer_client_id":str|null}
      {"type":"resize","cols":int,"rows":int,"by":str}
      {"type":"exit","status":"exited","exit_code":int}
      {"type":"error","code":"not_writer"|"bad_control"|...,"message":str}
      {"type":"pong"}
  client -> server  binary frames = keyboard/input bytes (only accepted from writer)
  client -> server  text frames   = JSON controls:
      {"type":"resize","cols":int,"rows":int} (writer only; broadcasts resize)
      {"type":"take_control"} / {"type":"release_control"}
      {"type":"ping"}

Writer lease: first attached client holds input control; other clients are
read-only observers. `take_control` transfers the lease atomically. On writer
disconnect the oldest remaining observer is promoted automatically. The lease
is tied to the connection, not a timer: a disconnected writer cannot send
input, and the PTY keeps running until explicitly deleted or it exits.

Production UI must be same-origin with secure session cookie + CSRF on review
mutations and strict Origin checks on the WebSocket handshake (the fixture's
optional --allowed-origin enforces a matching Origin header when supplied).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import errno
import fcntl
import hashlib
import hmac
import inspect
import json
import os
import pty
import re
import secrets
import signal
import stat
import struct
import sys
import termios
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_SRC_DIR = Path(__file__).resolve().parents[2]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from null.ui.assets import Assets  # noqa: E402

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BIND_HOST = "127.0.0.1"  # fixture is loopback-only by construction
AUTH_FIXTURE = "fixture-none"
AUTH_PRODUCT = "product"
SESSION_COOKIE = "fnull_session"
CSRF_COOKIE = "fnull_csrf"
SESSION_TTL_SECONDS = 12 * 3600
REASONS = {
    101: "Switching Protocols",
    200: "OK",
    201: "Created",
    204: "No Content",
    303: "See Other",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    409: "Conflict",
    426: "Upgrade Required",
    500: "Internal Server Error",
}


def _now() -> float:
    return time.time()


def _winsize_pack(cols: int, rows: int) -> bytes:
    return struct.pack("HHHH", rows, cols, 0, 0)


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _ws_frame(opcode: int, payload: bytes = b"", *, fin: bool = True) -> bytes:
    first = (0x80 if fin else 0) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        header = bytes([first, n])
    elif n < 65536:
        header = bytes([first, 126]) + struct.pack("!H", n)
    else:
        header = bytes([first, 127]) + struct.pack("!Q", n)
    return header + payload


async def _read_ws_message(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """Read one complete client message (unmasked) or handle ping/close. None = closed."""
    fragments: list[bytes] = []
    message_opcode: int | None = None
    while True:
        try:
            b1, b2 = await reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None, b""
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await reader.readexactly(8))[0]
        mask = await reader.readexactly(4) if masked else b""
        data = await reader.readexactly(length) if length else b""
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:  # close
            return 0x8, data
        if opcode == 0x9:  # ping
            writer.write(_ws_frame(0xA, data))
            await writer.drain()
            continue
        if opcode == 0xA:  # pong
            continue
        if opcode in (0x1, 0x2):
            message_opcode = opcode
            fragments = [data]
        elif opcode == 0x0 and message_opcode is not None:
            fragments.append(data)
        else:
            continue
        if fin:
            return message_opcode, b"".join(fragments)


def _http_response(status: int, payload: Any = None, extra_headers: list[tuple[str, str]] | None = None) -> bytes:
    if payload is None:
        body = b""
    else:
        body = _json_bytes(payload)
    lines = [
        f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    for name, value in extra_headers or []:
        lines.append(f"{name}: {value}")
    lines.extend(["", ""])
    return "\r\n".join(lines).encode() + body


def _html_response(status: int, body: bytes, extra_headers: list[tuple[str, str]] | None = None) -> bytes:
    lines = [
        f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}",
        "Content-Type: text/html; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Referrer-Policy: no-referrer",
        "X-Content-Type-Options: nosniff",
        "Connection: close",
    ]
    for name, value in extra_headers or []:
        lines.append(f"{name}: {value}")
    lines.extend(["", ""])
    return "\r\n".join(lines).encode() + body


def _raw_response(status: int, headers: dict[str, str], body: bytes) -> bytes:
    merged = dict(headers)
    merged.setdefault("Content-Length", str(len(body)))
    merged.setdefault("Connection", "close")
    lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}"]
    lines.extend(f"{name}: {value}" for name, value in merged.items())
    lines.extend(["", ""])
    return "\r\n".join(lines).encode() + body


async def _read_http_request(reader: asyncio.StreamReader):
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw.decode("latin1").split("\r\n")
    try:
        method, target, _version = lines[0].split(" ", 2)
    except ValueError:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        key, _, value = line.partition(":")
        headers[key.strip().lower()] = value.strip()
    body = b""
    if "content-length" in headers:
        length = int(headers["content-length"])
        if length > 0:
            body = await reader.readexactly(length)
    return method.upper(), target, headers, body


class WsClient:
    def __init__(self, session: "PtySession", client_id: str, writer: asyncio.StreamWriter):
        self.session = session
        self.client_id = client_id
        self.writer = writer
        self.queue: asyncio.Queue[tuple[int | None, bytes]] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None

    def enqueue(self, opcode: int, payload: bytes = b"") -> None:
        self.queue.put_nowait((opcode, payload))

    def enqueue_json(self, obj: Any) -> None:
        self.enqueue(0x1, _json_bytes(obj))

    def enqueue_close(self) -> None:
        self.queue.put_nowait((None, b""))

    async def pump(self) -> None:
        try:
            while True:
                opcode, payload = await self.queue.get()
                if opcode is None:
                    try:
                        self.writer.write(_ws_frame(0x8, struct.pack("!H", 1000)))
                        await self.writer.drain()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                if self.writer.is_closing():
                    break
                # Chunk large payloads so one replay doesn't monopolize the loop.
                for offset in range(0, max(len(payload), 1), 65536):
                    chunk = payload[offset : offset + 65536] if payload else b""
                    if len(payload) > 65536 or offset == 0:
                        self.writer.write(_ws_frame(opcode, chunk))
                await self.writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass


class PtySession:
    def __init__(
        self,
        daemon: "SessionDaemon",
        session_id: str,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        cols: int = 80,
        rows: int = 24,
        label: str | None = None,
        run_id: str | None = None,
        work_order_id: str | None = None,
    ):
        self.daemon = daemon
        self.session_id = session_id
        self.argv = argv
        self.cwd = cwd or os.getcwd()
        self.env = env or {}
        self.cols = cols
        self.rows = rows
        self.label = label or " ".join(argv[:1])
        self.run_id = run_id
        self.work_order_id = work_order_id
        self.status = "starting"
        self.exit_code: int | None = None
        self.created_at = _now()
        self.updated_at = self.created_at
        self.master_fd: int = -1
        self.pid: int = -1
        self.output = bytearray()
        self.total_output = 0
        self.replay_truncated = False
        self.clients: dict[str, WsClient] = {}
        self.client_order: list[str] = []
        self.writer_client_id: str | None = None
        self._pending_input = bytearray()
        self._input_scheduled = False
        self._closed = False
        self._spawn()

    # -- process / PTY -------------------------------------------------------
    def _spawn(self) -> None:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, _winsize_pack(self.cols, self.rows))
        fcntl.ioctl(master, termios.TIOCSWINSZ, _winsize_pack(self.cols, self.rows))
        env = {**os.environ, "TERM": os.environ.get("TERM", "xterm-256color"), **self.env}
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child process
            try:
                os.close(master)
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                os.dup2(slave, 0)
                os.dup2(slave, 1)
                os.dup2(slave, 2)
                if slave > 2:
                    os.close(slave)
                os.chdir(self.cwd)
                os.execvpe(self.argv[0], self.argv, env)
            except Exception:  # noqa: BLE001
                os._exit(127)
        os.close(slave)
        self.pid = pid
        self.master_fd = master
        os.set_blocking(master, False)
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(master, self._on_readable)
        self.status = "running"
        self.updated_at = _now()

    def _on_readable(self) -> None:
        try:
            data = os.read(self.master_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._append_output(data)
        else:
            self._finish()

    def _append_output(self, data: bytes) -> None:
        self.total_output += len(data)
        self.output.extend(data)
        limit = self.daemon.max_history_bytes
        if len(self.output) > limit:
            del self.output[: len(self.output) - limit]
            self.replay_truncated = True
        self.updated_at = _now()
        for client in list(self.clients.values()):
            client.enqueue(0x2, data)

    def _finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.loop.remove_reader(self.master_fd)
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(self.master_fd)
        except OSError:
            pass
        code = 0
        try:
            waited_pid, status = os.waitpid(self.pid, 0)
            if waited_pid == self.pid:
                code = os.waitstatus_to_exitcode(status)
        except (ChildProcessError, OSError):
            code = -1
        self.status = "exited"
        self.exit_code = code
        self.updated_at = _now()
        clients = list(self.clients.values())
        self.clients.clear()
        self.client_order.clear()
        self.writer_client_id = None
        for client in clients:
            client.enqueue_json(
                {"type": "exit", "session_id": self.session_id, "status": "exited", "exit_code": code}
            )
            client.enqueue_close()

    # -- views ---------------------------------------------------------------
    def view(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "label": self.label,
            "argv": self.argv,
            "cwd": self.cwd,
            "run_id": self.run_id,
            "work_order_id": self.work_order_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "cols": self.cols,
            "rows": self.rows,
            "pid": self.pid if self.status == "running" else None,
            "attached_clients": len(self.clients),
            "writer_client_id": self.writer_client_id,
            "output_bytes_total": self.total_output,
            "replay_bytes": len(self.output),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    # -- lease / client lifecycle -------------------------------------------
    def _notify_writer_changed(self) -> None:
        self.broadcast_json({"type": "writer_changed", "session_id": self.session_id, "writer_client_id": self.writer_client_id})

    def _grant_writer(self, client: WsClient) -> None:
        old_id = self.writer_client_id
        self.writer_client_id = client.client_id
        old = self.clients.get(old_id) if old_id else None
        if old is not None and old is not client:
            old.enqueue_json({"type": "control_revoked", "session_id": self.session_id})
        client.enqueue_json({"type": "control_granted", "session_id": self.session_id})
        if old is not client:
            self._notify_writer_changed()

    def _promote_writer_if_needed(self) -> None:
        if self.writer_client_id is not None:
            return
        for cid in list(self.client_order):
            client = self.clients.get(cid)
            if client is not None:
                self._grant_writer(client)
                return
        self._notify_writer_changed()

    def attach(self, writer: asyncio.StreamWriter, requested_client_id: str | None = None) -> WsClient:
        cid = (requested_client_id or f"c-{uuid.uuid4().hex[:8]}").strip()
        if not cid:
            cid = f"c-{uuid.uuid4().hex[:8]}"
        if cid in self.clients:
            cid = f"{cid}-{uuid.uuid4().hex[:4]}"
        client = WsClient(self, cid, writer)
        is_writer = False
        if self.status == "running":
            if self.writer_client_id is None:
                self.writer_client_id = cid
                is_writer = True
            self.clients[cid] = client
            self.client_order.append(cid)
        replay = bytes(self.output)
        client.enqueue_json(
            {
                "type": "attached",
                "session_id": self.session_id,
                "session": self.view(),
                "client_id": cid,
                "writer": is_writer,
                "replay_bytes": len(replay),
                "replay_truncated": self.replay_truncated,
                "output_bytes_total": self.total_output,
            }
        )
        for offset in range(0, len(replay), 65536):
            client.enqueue(0x2, replay[offset : offset + 65536])
        if self.status == "exited":
            client.enqueue_json(
                {"type": "exit", "session_id": self.session_id, "status": "exited", "exit_code": self.exit_code}
            )
            client.enqueue_close()
        else:
            client.enqueue_json(
                {"type": "control_granted", "session_id": self.session_id, "client_id": cid}
                if is_writer
                else {"type": "observer", "session_id": self.session_id, "client_id": cid}
            )
            if is_writer:
                self.broadcast_json(
                    {"type": "writer_changed", "session_id": self.session_id, "writer_client_id": cid},
                    exclude=cid,
                )
            else:
                # A second client attaching while another holds control sees current state.
                pass
        return client

    def detach(self, client: WsClient) -> None:
        removed = self.clients.pop(client.client_id, None)
        if client.client_id in self.client_order:
            self.client_order.remove(client.client_id)
        if removed is not None and self.writer_client_id == client.client_id:
            self.writer_client_id = None
            self._promote_writer_if_needed()
        self.updated_at = _now()

    # -- input / control -----------------------------------------------------
    def _flush_pending_input(self) -> None:
        self._input_scheduled = False
        if not self._pending_input or self.master_fd < 0:
            return
        try:
            while self._pending_input:
                written = os.write(self.master_fd, self._pending_input)
                del self._pending_input[:written]
        except BlockingIOError:
            if not self._input_scheduled:
                self._input_scheduled = True
                try:
                    self.loop.add_writer(self.master_fd, self._flush_pending_input)
                except Exception:  # noqa: BLE001
                    pass
        except OSError:
            self._pending_input.clear()

    def write_pty_input(self, data: bytes) -> None:
        if not data or self.status != "running":
            return
        self._pending_input.extend(data)
        self._flush_pending_input()
        if not self._pending_input and self.master_fd >= 0:
            try:
                self.loop.remove_writer(self.master_fd)
            except Exception:  # noqa: BLE001
                pass

    def apply_resize(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        self.updated_at = _now()
        if self.master_fd >= 0:
            try:
                fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, _winsize_pack(cols, rows))
            except OSError:
                pass
        self.broadcast_json({"type": "resize", "session_id": self.session_id, "cols": cols, "rows": rows})

    def handle_input(self, client: WsClient, data: bytes) -> None:
        if self.status != "running":
            return
        if client.client_id != self.writer_client_id:
            client.enqueue_json(
                {
                    "type": "error",
                    "session_id": self.session_id,
                    "code": "not_writer",
                    "message": "input rejected: take_control to send input",
                }
            )
            return
        self.write_pty_input(data)

    def handle_control(self, client: WsClient, data: bytes) -> None:
        try:
            msg = json.loads(data.decode("utf-8"))
            if not isinstance(msg, dict):
                raise ValueError("control must be an object")
        except Exception as exc:  # noqa: BLE001
            client.enqueue_json({"type": "error", "session_id": self.session_id, "code": "bad_control", "message": str(exc)})
            return
        kind = msg.get("type")
        if kind == "ping":
            client.enqueue_json({"type": "pong", "session_id": self.session_id})
            return
        if kind == "take_control":
            if self.status == "running":
                self._grant_writer(client)
            return
        if kind == "release_control":
            if client.client_id == self.writer_client_id:
                self.writer_client_id = None
                client.enqueue_json({"type": "control_revoked", "session_id": self.session_id})
                self._promote_writer_if_needed()
            return
        if kind == "resize":
            cols, rows = msg.get("cols"), msg.get("rows")
            if not isinstance(cols, int) or not isinstance(rows, int) or cols <= 0 or rows <= 0 or cols > 1000 or rows > 1000:
                client.enqueue_json({"type": "error", "session_id": self.session_id, "code": "bad_control", "message": "resize requires positive cols/rows"})
                return
            if client.client_id != self.writer_client_id:
                client.enqueue_json({"type": "error", "session_id": self.session_id, "code": "not_writer", "message": "resize rejected: take_control to resize"})
                return
            self.apply_resize(cols, rows)
            return
        client.enqueue_json({"type": "error", "session_id": self.session_id, "code": "bad_control", "message": f"unknown control {kind!r}"})

    def broadcast_json(self, obj: Any, *, exclude: str | None = None) -> None:
        for cid, client in list(self.clients.items()):
            if cid == exclude:
                continue
            client.enqueue_json(obj)

    def terminate(self) -> None:
        if self.status == "running" and self.pid > 0:
            try:
                os.killpg(os.getpgid(self.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(self.pid, signal.SIGTERM)
                except OSError:
                    pass
        self._finish()


class SessionDaemon:
    def __init__(
        self,
        max_history_bytes: int = 1 << 20,
        allowed_origin: str | None = None,
        *,
        auth_mode: str = AUTH_FIXTURE,
        auth_token: str | None = None,
        bootstrap_ttl_seconds: float = 60.0,
        factory_handler: Any = None,
        assets_origin: str | None = None,
    ):
        self.sessions: dict[str, PtySession] = {}
        self.max_history_bytes = max_history_bytes
        self.allowed_origin = allowed_origin
        self.auth_mode = auth_mode
        self.auth_token = auth_token
        self.auth_sessions: dict[str, dict[str, Any]] = {}
        self.bootstrap_ttl_seconds = bootstrap_ttl_seconds
        # Keys only: sha256 hex of one-use bootstrap codes -> {expires_at}.
        self.bootstrap_codes: dict[str, dict[str, Any]] = {}
        self.bootstrap_lock = asyncio.Lock()
        self.factory_handler = factory_handler
        origin = assets_origin or (allowed_origin if auth_mode == AUTH_PRODUCT else None)
        self.assets = Assets(origin) if origin else None

    # -- auth gate -----------------------------------------------------------
    def auth_info(self) -> dict[str, Any]:
        return {
            "mode": self.auth_mode,
            "loopback_only": True,
            "bind": BIND_HOST,
            "origin_required": self.auth_mode == AUTH_PRODUCT,
            "bootstrap_ttl_seconds": self.bootstrap_ttl_seconds,
            "ui_assets": self.assets is not None,
        }

    @staticmethod
    def _parse_cookies(headers: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in headers.get("cookie", "").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name:
                out[name] = value
        return out

    @staticmethod
    def _bearer(headers: dict[str, str]) -> str | None:
        raw = headers.get("authorization", "")
        if raw.lower().startswith("bearer "):
            return raw[7:].strip() or None
        return None

    def _cookie_session(self, headers: dict[str, str]) -> tuple[str, dict[str, Any]] | None:
        sid = self._parse_cookies(headers).get(SESSION_COOKIE)
        if not sid:
            return None
        info = self.auth_sessions.get(sid)
        if info is None:
            return None
        if float(info.get("expires_at", 0)) <= time.time():
            self.auth_sessions.pop(sid, None)
            return None
        info["last_seen"] = time.time()
        return sid, info

    def _authenticate(self, headers: dict[str, str]) -> dict[str, Any] | None:
        if self.auth_mode != AUTH_PRODUCT:
            return {"kind": "fixture"}
        token = self._bearer(headers)
        if token is not None and self.auth_token is not None and hmac.compare_digest(token, self.auth_token):
            return {"kind": "bearer"}
        cookie = self._cookie_session(headers)
        if cookie is not None:
            sid, info = cookie
            return {"kind": "cookie", "session_id": sid, "csrf": info["csrf"]}
        return None

    def _origin_ok(self, headers: dict[str, str]) -> bool:
        if self.auth_mode == AUTH_PRODUCT:
            return self.allowed_origin is not None and headers.get("origin") == self.allowed_origin
        if self.allowed_origin is not None:
            return headers.get("origin") == self.allowed_origin
        return True

    def _csrf_ok(self, headers: dict[str, str], auth: dict[str, Any]) -> bool:
        if auth["kind"] != "cookie":
            return True
        supplied = headers.get("x-csrf-token", "")
        cookie_csrf = self._parse_cookies(headers).get(CSRF_COOKIE, "")
        expected = str(auth["csrf"])
        return bool(
            supplied
            and cookie_csrf
            and hmac.compare_digest(supplied, expected)
            and hmac.compare_digest(cookie_csrf, expected)
        )

    def _issue_session_cookie(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = time.time()
        self.auth_sessions[sid] = {"csrf": csrf, "created_at": now, "last_seen": now, "expires_at": now + SESSION_TTL_SECONDS}
        return sid, csrf

    # -- HTTP API ------------------------------------------------------------
    async def handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await _read_http_request(reader)
            if req is None:
                writer.write(_http_response(400, {"error": "bad_request"}))
                await writer.drain()
                return
            method, target, headers, body = req
            parsed = urlparse(target)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            # Mounted UI bundle: public launch assets, authenticated review/assets.
            # Must run before the API auth gate because /launch and /launch.js are
            # public while protected assets use the session validation result.
            auth_preview = self._authenticate(headers)
            if method == "GET" and self.assets is not None:
                try:
                    asset = self.assets.get(path, authenticated=auth_preview is not None)
                except PermissionError:
                    writer.write(_http_response(401, {"error": "unauthorized"}))
                    await writer.drain()
                    return
                if asset is not None:
                    asset_headers, asset_body = asset
                    writer.write(_raw_response(200, asset_headers, asset_body))
                    await writer.drain()
                    return

            if path == "/auth/session" and method == "POST":
                if self.auth_mode != AUTH_PRODUCT:
                    writer.write(_http_response(400, {"error": "auth_not_enabled"}))
                    await writer.drain()
                    return
                token = self._bearer(headers)
                if token is None or self.auth_token is None or not hmac.compare_digest(token, self.auth_token):
                    writer.write(_http_response(401, {"error": "unauthorized"}))
                    await writer.drain()
                    return
                if "origin" in headers and self.allowed_origin is not None and headers.get("origin") != self.allowed_origin:
                    writer.write(_http_response(403, {"error": "bad_origin"}))
                    await writer.drain()
                    return
                sid, csrf = self._issue_session_cookie()
                max_age = SESSION_TTL_SECONDS
                cookie_headers = [
                    ("Set-Cookie", f"{SESSION_COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"),
                    ("Set-Cookie", f"{CSRF_COOKIE}={csrf}; SameSite=Strict; Path=/; Max-Age={max_age}"),
                ]
                writer.write(
                    _http_response(
                        200,
                        {"authenticated": True, "csrf_token": csrf, "expires_in": max_age},
                        extra_headers=cookie_headers,
                    )
                )
                await writer.drain()
                return

            if path == "/auth/bootstrap-code" and method == "POST":
                if self.auth_mode != AUTH_PRODUCT:
                    writer.write(_http_response(400, {"error": "auth_not_enabled"}))
                    await writer.drain()
                    return
                token = self._bearer(headers)
                if token is None or self.auth_token is None or not hmac.compare_digest(token, self.auth_token):
                    writer.write(_http_response(401, {"error": "unauthorized"}))
                    await writer.drain()
                    return
                code = secrets.token_urlsafe(48)
                key = hashlib.sha256(code.encode()).hexdigest()
                now = time.time()
                async with self.bootstrap_lock:
                    # Store only the hash; never the code itself.
                    for expired in [k for k, v in self.bootstrap_codes.items() if v["expires_at"] <= now]:
                        self.bootstrap_codes.pop(expired, None)
                    self.bootstrap_codes[key] = {"expires_at": now + self.bootstrap_ttl_seconds}
                writer.write(
                    _http_response(
                        200,
                        {
                            "code": code,
                            "expires_in": self.bootstrap_ttl_seconds,
                            "redirect": "/review",
                        },
                    )
                )
                await writer.drain()
                return

            if path == "/auth/bootstrap" and method == "POST":
                if self.auth_mode != AUTH_PRODUCT:
                    writer.write(_http_response(400, {"error": "auth_not_enabled"}))
                    await writer.drain()
                    return
                # Exact origin is checked BEFORE consuming so a wrong-origin
                # attempt cannot burn another origin's code.
                if not self._origin_ok(headers):
                    writer.write(_http_response(403, {"error": "bad_origin"}))
                    await writer.drain()
                    return
                if "code" in query:
                    writer.write(_http_response(400, {"error": "bad_request", "detail": "code must be in POST body"}))
                    await writer.drain()
                    return
                ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if ctype != "application/x-www-form-urlencoded":
                    writer.write(_http_response(400, {"error": "bad_request", "detail": "form body required"}))
                    await writer.drain()
                    return
                try:
                    form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
                except UnicodeDecodeError:
                    writer.write(_http_response(400, {"error": "bad_request"}))
                    await writer.drain()
                    return
                code = (form.get("code") or [None])[0]
                if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", code):
                    writer.write(_http_response(403, {"error": "bootstrap_invalid"}))
                    await writer.drain()
                    return
                key = hashlib.sha256(code.encode()).hexdigest()
                now = time.time()
                async with self.bootstrap_lock:
                    entry = self.bootstrap_codes.get(key)
                    if entry is None:
                        failure: tuple[int, dict[str, Any]] | None = (403, {"error": "bootstrap_invalid"})
                        sid = csrf = ""
                    elif float(entry["expires_at"]) <= now:
                        self.bootstrap_codes.pop(key, None)
                        failure = (403, {"error": "bootstrap_expired"})
                        sid = csrf = ""
                    else:
                        # Atomic one-use consume: pop before issuing anything;
                        # a concurrent replay sees the code missing.
                        self.bootstrap_codes.pop(key, None)
                        sid, csrf = self._issue_session_cookie()
                        failure = None
                if failure is not None:
                    writer.write(_http_response(failure[0], failure[1]))
                    await writer.drain()
                    return
                max_age = SESSION_TTL_SECONDS
                writer.write(
                    _http_response(
                        303,
                        {"authenticated": True, "redirect": "/review"},
                        extra_headers=[
                            ("Location", "/review"),
                            ("Set-Cookie", f"{SESSION_COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"),
                            ("Set-Cookie", f"{CSRF_COOKIE}={csrf}; SameSite=Strict; Path=/; Max-Age={max_age}"),
                        ],
                    )
                )
                await writer.drain()
                return

            auth = self._authenticate(headers)
            if auth is None:
                writer.write(_http_response(401, {"error": "unauthorized"}))
                await writer.drain()
                return
            if method in ("POST", "DELETE") and auth["kind"] == "cookie":
                if not self._origin_ok(headers):
                    writer.write(_http_response(403, {"error": "bad_origin"}))
                    await writer.drain()
                    return
                if not self._csrf_ok(headers, auth):
                    writer.write(_http_response(403, {"error": "csrf_failed"}))
                    await writer.drain()
                    return

            if path == "/review" and method == "GET":
                html = (
                    b"<!doctype html><html><head><meta charset=\"utf-8\">"
                    b"<title>Null review</title></head><body>Review</body></html>"
                )
                writer.write(
                    _html_response(
                        200,
                        html,
                        extra_headers=[
                            (
                                "Content-Security-Policy",
                                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                                "frame-ancestors 'none'; form-action 'none'; connect-src 'self'",
                            )
                        ],
                    )
                )
                await writer.drain()
                return

            if path == "/sessions" and method == "GET":
                writer.write(_http_response(200, {"sessions": [s.view() for s in self.sessions.values()]}))
                await writer.drain()
                return
            if path == "/sessions" and method == "POST":
                try:
                    payload = json.loads(body.decode() or "{}")
                    view = self.create_session(payload)
                except ValueError as exc:
                    writer.write(_http_response(400, {"error": "bad_request", "detail": str(exc)}))
                except KeyError as exc:
                    writer.write(_http_response(409, {"error": "session_exists", "detail": str(exc)}))
                else:
                    writer.write(_http_response(201, view))
                await writer.drain()
                return
            m = re.fullmatch(r"/sessions/([^/]+)", path)
            if m:
                sid = m.group(1)
                session = self.sessions.get(sid)
                if session is None:
                    writer.write(_http_response(404, {"error": "session_not_found", "session_id": sid}))
                    await writer.drain()
                    return
                if method == "GET":
                    writer.write(_http_response(200, session.view()))
                    await writer.drain()
                    return
                if method == "DELETE":
                    session.terminate()
                    self.sessions.pop(sid, None)
                    writer.write(_http_response(200, {"deleted": True, "session_id": sid}))
                    await writer.drain()
                    return
            pm = re.fullmatch(r"/sessions/([^/]+)/pty", path)
            if pm and headers.get("upgrade", "").lower() == "websocket":
                if (self.auth_mode == AUTH_PRODUCT or self.allowed_origin is not None) and not self._origin_ok(headers):
                    writer.write(_http_response(403, {"error": "bad_origin"}))
                    await writer.drain()
                    return
                session = self.sessions.get(pm.group(1))
                if session is None:
                    writer.write(_http_response(404, {"error": "session_not_found"}))
                    await writer.drain()
                    return
                key = headers.get("sec-websocket-key")
                if not key:
                    writer.write(_http_response(400, {"error": "missing_ws_key"}))
                    await writer.drain()
                    return
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode()
                )
                await writer.drain()
                await self._serve_ws(session, reader, writer, query)
                return
            if pm:
                writer.write(_http_response(426, {"error": "upgrade_required"}))
                await writer.drain()
                return

            # Mount point for the product factory API (work orders, review queue,
            # approvals, diff).  Runs after auth + Origin/CSRF checks; returns
            # (status, payload[, extra_headers]) or None to fall through to 404.
            if self.factory_handler is not None:
                result = self.factory_handler(
                    {
                        "method": method,
                        "path": path,
                        "query": query,
                        "headers": headers,
                        "body": body,
                        "auth": auth,
                    }
                )
                if inspect.isawaitable(result):
                    result = await result
                if result is not None:
                    status_code = int(result[0])
                    payload = result[1]
                    extra = result[2] if len(result) > 2 else None
                    writer.write(_http_response(status_code, payload, extra_headers=extra))
                    await writer.drain()
                    return

            writer.write(_http_response(404, {"error": "not_found", "path": path}))
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:  # noqa: BLE001 - fixture robustness
            try:
                writer.write(_http_response(500, {"error": "internal_error", "detail": repr(exc)}))
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                if not writer.is_closing():
                    writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    def create_session(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("body must be an object")
        argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise ValueError("argv must be a non-empty list of strings")
        sid = payload.get("session_id") or f"s-{uuid.uuid4().hex[:10]}"
        if not isinstance(sid, str) or sid in self.sessions:
            raise KeyError(sid)
        cols, rows = payload.get("cols", 80), payload.get("rows", 24)
        if not isinstance(cols, int) or not isinstance(rows, int) or cols <= 0 or rows <= 0 or cols > 1000 or rows > 1000:
            raise ValueError("cols/rows must be positive integers <= 1000")
        env = payload.get("env") or {}
        if not isinstance(env, dict):
            raise ValueError("env must be an object")
        session = PtySession(
            self,
            sid,
            argv,
            cwd=payload.get("cwd"),
            env={str(k): str(v) for k, v in env.items()},
            cols=cols,
            rows=rows,
            label=payload.get("label"),
            run_id=payload.get("run_id"),
            work_order_id=payload.get("work_order_id"),
        )
        self.sessions[sid] = session
        return session.view()

    async def _serve_ws(
        self,
        session: PtySession,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
    ) -> None:
        client = session.attach(writer, (query.get("client_id") or [None])[0])
        pump = asyncio.create_task(client.pump())
        try:
            while True:
                opcode, data = await _read_ws_message(reader, writer)
                if opcode is None or opcode == 0x8:
                    break
                if opcode == 0x2:
                    session.handle_input(client, data)
                elif opcode == 0x1:
                    session.handle_control(client, data)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            session.detach(client)
            client.enqueue_close()
            try:
                await asyncio.wait_for(pump, 1.0)
            except Exception:  # noqa: BLE001
                pump.cancel()

    def shutdown(self) -> None:
        for session in list(self.sessions.values()):
            session.terminate()
        self.sessions.clear()


async def create_server(daemon: SessionDaemon, *, port: int = 0) -> tuple[asyncio.AbstractServer, int]:
    """Mount the daemon component on an asyncio server (loopback only)."""
    server = await asyncio.start_server(daemon.handle_conn, BIND_HOST, port)
    actual_port = server.sockets[0].getsockname()[1]
    return server, actual_port


async def amain(args: argparse.Namespace, auth_token: str | None = None) -> None:
    daemon = SessionDaemon(
        max_history_bytes=args.max_history_bytes,
        allowed_origin=args.allowed_origin,
        auth_mode=args.auth_mode,
        auth_token=auth_token,
        bootstrap_ttl_seconds=args.bootstrap_ttl_seconds,
    )
    server, port = await create_server(daemon, port=args.port)
    print(
        json.dumps(
            {
                "url": f"http://{BIND_HOST}:{port}",
                "port": port,
                "pid": os.getpid(),
                "bind": BIND_HOST,
                "auth": daemon.auth_info(),
            }
        ),
        flush=True,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await stop.wait()
    finally:
        server.close()
        daemon.shutdown()
        try:
            await asyncio.wait_for(server.wait_closed(), 2.0)
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Reference PTY session daemon")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--max-history-bytes", type=int, default=1 << 20)
    parser.add_argument("--allowed-origin", default=os.environ.get("FACTORY_ALLOWED_ORIGIN"))
    parser.add_argument("--auth-mode", choices=[AUTH_FIXTURE, AUTH_PRODUCT], default=AUTH_FIXTURE)
    parser.add_argument("--token-file", default=None)
    parser.add_argument("--bootstrap-ttl-seconds", type=float, default=60.0)
    args = parser.parse_args()
    if args.bootstrap_ttl_seconds <= 0:
        parser.error("--bootstrap-ttl-seconds must be positive")
    auth_token: str | None = None
    if args.auth_mode == AUTH_PRODUCT:
        if not args.token_file:
            parser.error(
                "--auth-mode product requires --token-file (owner-only secret file); "
                "fixture-none is loopback-only and has no authentication"
            )
        if not args.allowed_origin:
            parser.error("--auth-mode product requires --allowed-origin http://127.0.0.1:<port>")
        path = Path(args.token_file)
        if not path.is_file():
            parser.error(f"token file not found: {path}")
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            parser.error("token file must be owner-only (chmod 600)")
        auth_token = path.read_text(encoding="utf-8").strip()
        if len(auth_token) < 16:
            parser.error("auth token must be at least 16 characters")
    asyncio.run(amain(args, auth_token))


if __name__ == "__main__":
    main()
