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
import json
import os
import pty
import re
import signal
import struct
import sys
import termios
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
REASONS = {
    101: "Switching Protocols",
    200: "OK",
    201: "Created",
    204: "No Content",
    400: "Bad Request",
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


def _http_response(status: int, payload: Any = None) -> bytes:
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
        "",
        "",
    ]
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
    def __init__(self, max_history_bytes: int = 1 << 20, allowed_origin: str | None = None):
        self.sessions: dict[str, PtySession] = {}
        self.max_history_bytes = max_history_bytes
        self.allowed_origin = allowed_origin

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
                if self.allowed_origin is not None:
                    origin = headers.get("origin")
                    if origin != self.allowed_origin:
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


async def amain(args: argparse.Namespace) -> None:
    daemon = SessionDaemon(max_history_bytes=args.max_history_bytes, allowed_origin=args.allowed_origin)
    server = await asyncio.start_server(daemon.handle_conn, "127.0.0.1", args.port)
    port = server.sockets[0].getsockname()[1]
    print(json.dumps({"url": f"http://127.0.0.1:{port}", "port": port, "pid": os.getpid()}), flush=True)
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
    args = parser.parse_args()
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
