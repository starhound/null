#!/usr/bin/env python3
"""Headless tests for the PTY session daemon: live list, WS transport, writer lease, reconnect.

Run: python3 prototype/terminal_sessions/test_session_daemon.py
Stdlib only; needs no browser, GPU, or display server.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib import error, request
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
DAEMON = SRC / "null" / "daemon" / "session_daemon.py"

from null.daemon.session_daemon import AUTH_PRODUCT, SessionDaemon, create_server  # noqa: E402

PROBE = r'''
import os, sys
print("READY", flush=True)
n = 0
for line in sys.stdin:
    line = line.rstrip("\r\n")
    if line == "size":
        t = os.get_terminal_size()
        print(f"SIZE={t.columns}x{t.lines}", flush=True)
    elif line == "quit":
        print("BYE", flush=True)
        break
    else:
        n += 1
        print(f"N={n} GOT={line}", flush=True)
'''


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def http_call(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    *,
    form: dict | None = None,
    follow_redirects: bool = True,
) -> tuple[int, dict, dict]:
    if form is not None:
        data = urlencode(form).encode()
        merged = {"Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = json.dumps(payload).encode() if payload is not None else None
        merged = {"Content-Type": "application/json"} if data else {}
    merged.update(headers or {})
    req = request.Request(url, data=data, method=method, headers=merged)
    opener = request.build_opener(_NoRedirect) if not follow_redirects else None
    try:
        resp = opener.open(req, timeout=5) if opener is not None else request.urlopen(req, timeout=5)
        with resp:
            raw = resp.read().decode()
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                body = {"raw": raw}
            return resp.status, body, response_headers(resp.headers)
    except error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body, response_headers(exc.headers)


def response_headers(headers) -> dict[str, object]:
    out: dict[str, object] = {"_cookies": headers.get_all("Set-Cookie") or []}
    for k, v in headers.items():
        out[k.lower()] = v
    return out


def http_json(
    url: str, method: str = "GET", payload: dict | None = None, headers: dict[str, str] | None = None
) -> tuple[int, dict]:
    status, body, _ = http_call(url, method, payload, headers)
    return status, body


@contextlib.contextmanager
def running_daemon(max_history_bytes: int = 1 << 20):
    proc = subprocess.Popen(
        [sys.executable, str(DAEMON), "--port", "0", "--max-history-bytes", str(max_history_bytes)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"daemon failed to start: {proc.stderr.read() if proc.stderr else ''}")
        info = json.loads(line)
        yield info["url"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class WsTestClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, client_id: str):
        self.reader = reader
        self.writer = writer
        self.client_id = client_id
        self.controls: list[dict] = []
        self.output = bytearray()
        self.closed = False

    @classmethod
    async def connect(
        cls, base_url: str, session_id: str, client_id: str, headers: dict[str, str] | None = None
    ) -> "WsTestClient":
        hostport = base_url.split("://", 1)[1].rstrip("/")
        host, port = hostport.split(":")
        reader, writer = await asyncio.open_connection(host, int(port))
        path = f"/sessions/{session_id}/pty?client_id={client_id}"
        key = base64.b64encode(os.urandom(16)).decode()
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"{extra}\r\n"
            ).encode()
        )
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode()
        assert " 101 " in status_line, head.decode(errors="replace")
        return cls(reader, writer, client_id)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        first = 0x80 | opcode
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            header = bytes([first, 0x80 | n])
        elif n < 65536:
            header = bytes([first, 0x80 | 126]) + struct.pack("!H", n)
        else:
            header = bytes([first, 0x80 | 127]) + struct.pack("!Q", n)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.writer.write(header + mask + masked)
        await self.writer.drain()

    async def send_text(self, obj: dict) -> None:
        await self._send_frame(0x1, json.dumps(obj).encode())

    async def send_binary(self, data: bytes) -> None:
        await self._send_frame(0x2, data)

    async def recv_one(self) -> bool:
        try:
            b1, b2 = await self.reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError):
            self.closed = True
            return False
        opcode = b1 & 0x0F
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        data = await self.reader.readexactly(length) if length else b""
        if opcode == 0x1:
            self.controls.append(json.loads(data.decode()))
        elif opcode == 0x2:
            self.output.extend(data)
        elif opcode == 0x8:
            self.closed = True
            return False
        return True

    async def wait_for(self, predicate, what: str, timeout: float = 8.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate(self):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError(
                    f"timeout waiting for {what}; controls={self.controls[-5:]}; output tail={bytes(self.output[-400:])!r}"
                )
            if not await asyncio.wait_for(self.recv_one(), remaining):
                raise AssertionError(f"connection closed waiting for {what}")

    async def wait_output(self, needle: bytes, timeout: float = 8.0) -> None:
        await self.wait_for(lambda c: needle in c.output, f"output {needle!r}", timeout)

    async def wait_control(self, kind: str, timeout: float = 8.0, **fields) -> dict:
        def match(c: "WsTestClient"):
            return any(
                m.get("type") == kind and all(m.get(k) == v for k, v in fields.items()) for m in c.controls
            )

        await self.wait_for(match, f"control {kind} {fields}", timeout)
        return next(
            m for m in self.controls if m.get("type") == kind and all(m.get(k) == v for k, v in fields.items())
        )

    async def close(self) -> None:
        if self.closed:
            return
        try:
            await self._send_frame(0x8, struct.pack("!H", 1000))
        except (ConnectionError, RuntimeError):
            pass
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        self.closed = True


async def wait_detached(url: str, sid: str, count: int, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, view = http_json(f"{url}/sessions/{sid}")
        if status == 200 and view.get("attached_clients") == count:
            return view
        await asyncio.sleep(0.02)
    raise AssertionError(f"session {sid} never reached attached_clients={count}: {view}")


async def test_live_list_transport_and_reattach() -> list[str]:
    notes: list[str] = []
    with tempfile.TemporaryDirectory() as td, running_daemon() as url:
        probe = Path(td) / "agent_probe.py"
        probe.write_text(PROBE)
        status, listing = http_json(f"{url}/sessions")
        assert status == 200 and listing["sessions"] == [], listing

        status, view = http_json(
            f"{url}/sessions",
            "POST",
            {
                "session_id": "s-drop",
                "argv": [sys.executable, "-u", str(probe)],
                "cwd": td,
                "cols": 90,
                "rows": 30,
                "label": "agent A",
                "run_id": "run-1",
            },
        )
        assert status == 201 and view["status"] == "running", (status, view)
        assert view["cols"] == 90 and view["rows"] == 30 and view["attached_clients"] == 0
        original_pid = view["pid"]
        assert isinstance(original_pid, int)

        # Live list for the session strip.
        status, listing = http_json(f"{url}/sessions")
        item = listing["sessions"][0]
        assert item["session_id"] == "s-drop" and item["label"] == "agent A" and item["run_id"] == "run-1"
        assert item["writer_client_id"] is None and item["status"] == "running"
        notes.append(f"created PTY session pid={original_pid}; GET /sessions lists it with no writer")

        # Attach tab A: writer lease, replay + live output, input works.
        a = await WsTestClient.connect(url, "s-drop", "tabA")
        attached = await a.wait_control("attached")
        assert attached["writer"] is True and attached["client_id"] == "tabA", attached
        await a.wait_control("control_granted")
        await a.wait_output(b"READY")
        status, s = http_json(f"{url}/sessions/s-drop")
        assert s["attached_clients"] == 1 and s["writer_client_id"] == "tabA", s
        await a.send_binary(b"hello\n")
        await a.wait_output(b"N=1 GOT=hello")
        notes.append("tabA attached as writer; typed `hello` into live PTY → N=1 GOT=hello")

        # Close browser tab A; daemon keeps the PTY/process alive.
        await a.close()
        s = await wait_detached(url, "s-drop", 0)
        assert s["status"] == "running" and s["pid"] == original_pid and s["writer_client_id"] is None
        await asyncio.sleep(0.1)
        status, s = http_json(f"{url}/sessions/s-drop")
        assert status == 200 and s["status"] == "running" and s["pid"] == original_pid
        notes.append("closing the socket left the PTY running with the same pid and writer released")

        # Reconnect tab B: replay reconstructs prior output, process state survives.
        b = await WsTestClient.connect(url, "s-drop", "tabB")
        attached_b = await b.wait_control("attached")
        assert attached_b["writer"] is True and attached_b["client_id"] == "tabB", attached_b
        assert attached_b["replay_bytes"] > 0 and attached_b["replay_truncated"] is False
        await b.wait_control("control_granted")
        await b.wait_output(b"READY")
        await b.wait_output(b"N=1 GOT=hello")
        await b.send_binary(b"beta\n")
        await b.wait_output(b"N=2 GOT=beta")
        notes.append("tabB reattached to the same pid; replay had READY/N=1 and next input produced N=2 GOT=beta")

        # Resize event changes kernel winsize for the running PTY.
        await b.send_text({"type": "resize", "cols": 100, "rows": 35})
        resize_evt = await b.wait_control("resize")
        assert resize_evt["cols"] == 100 and resize_evt["rows"] == 35, resize_evt
        await b.send_binary(b"size\n")
        await b.wait_output(b"SIZE=100x35")
        status, s = http_json(f"{url}/sessions/s-drop")
        assert s["cols"] == 100 and s["rows"] == 35 and s["attached_clients"] == 1 and s["writer_client_id"] == "tabB"
        notes.append("resize control 100x35 changed live PTY size (stty reports SIZE=100x35)")

        await b.close()
        await wait_detached(url, "s-drop", 0)
        status, _ = http_json(f"{url}/sessions/s-drop", "DELETE")
        assert status == 200
        status, _ = http_json(f"{url}/sessions/s-drop")
        assert status == 404
    return notes


async def test_writer_lease() -> list[str]:
    notes: list[str] = []
    with tempfile.TemporaryDirectory() as td, running_daemon() as url:
        probe = Path(td) / "agent_probe.py"
        probe.write_text(PROBE)
        status, view = http_json(
            f"{url}/sessions",
            "POST",
            {"session_id": "s-lease", "argv": [sys.executable, "-u", str(probe)], "cwd": td},
        )
        assert status == 201

        a = await WsTestClient.connect(url, "s-lease", "tabA")
        await a.wait_control("attached", writer=True)
        await a.wait_output(b"READY")
        b = await WsTestClient.connect(url, "s-lease", "tabB")
        attached_b = await b.wait_control("attached")
        assert attached_b["writer"] is False and attached_b["client_id"] == "tabB", attached_b
        await b.wait_control("observer")
        status, s = http_json(f"{url}/sessions/s-lease")
        assert s["attached_clients"] == 2 and s["writer_client_id"] == "tabA"
        notes.append("tabA writer; tabB observer (attached writer=false + observer event)")

        # Observer input is rejected and never reaches the PTY.
        await b.send_binary(b"fromB\n")
        await b.wait_control("error", code="not_writer")
        await a.send_binary(b"fromA\n")
        await a.wait_output(b"N=1 GOT=fromA")
        await asyncio.sleep(0.15)
        assert b"fromB" not in a.output, bytes(a.output)
        assert b"N=1 GOT=fromA" in a.output
        notes.append("observer input rejected (error not_writer) and absent from PTY output")

        # Observable writer handoff.
        await b.send_text({"type": "take_control"})
        await b.wait_control("control_granted")
        await a.wait_control("control_revoked")
        status, s = http_json(f"{url}/sessions/s-lease")
        assert s["writer_client_id"] == "tabB", s
        await b.send_binary(b"fromB2\n")
        await b.wait_output(b"N=2 GOT=fromB2")
        await a.wait_output(b"N=2 GOT=fromB2")
        await asyncio.sleep(0.05)
        assert bytes(a.output) == bytes(b.output), (
            "writer and observer must receive the identical PTY byte stream after handoff",
            bytes(a.output),
            bytes(b.output),
        )
        await a.send_binary(b"ignored\n")
        await a.wait_control("error", code="not_writer")
        await a.send_text({"type": "resize", "cols": 120, "rows": 50})
        await a.wait_control("error", code="not_writer", message="resize rejected: take_control to resize")
        status, s = http_json(f"{url}/sessions/s-lease")
        assert s["cols"] == 80 and s["rows"] == 24, s
        notes.append("take_control moved writer lease to tabB; old writer's input and resize rejected")

        # Writer disconnect promotes the remaining observer automatically.
        await b.close()
        await a.wait_control("control_granted")
        status, s = http_json(f"{url}/sessions/s-lease")
        assert s["attached_clients"] == 1 and s["writer_client_id"] == "tabA", s
        await a.send_binary(b"afterB\n")
        await a.wait_output(b"N=3 GOT=afterB")
        await a.close()
        s = await wait_detached(url, "s-lease", 0)
        assert s["writer_client_id"] is None and s["status"] == "running"
        status, _ = http_json(f"{url}/sessions/s-lease", "DELETE")
        assert status == 200
        notes.append("writer disconnect auto-promoted observer tabA (N=3 GOT=afterB); session still running")
    return notes


@contextlib.contextmanager
def spawn_daemon(extra_args: list[str] | None = None, port: int = 0):
    proc = subprocess.Popen(
        [sys.executable, str(DAEMON), "--port", str(port), *(extra_args or [])],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"daemon failed to start: {proc.stderr.read() if proc.stderr else ''}")
        info = json.loads(line)
        yield proc, info
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def ws_handshake_status(base_url: str, session_id: str, headers: dict[str, str]) -> int:
    hostport = base_url.split("://", 1)[1].rstrip("/")
    host, port = hostport.split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    key = base64.b64encode(os.urandom(16)).decode()
    extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    writer.write(
        (
            f"GET /sessions/{session_id}/pty?client_id=probe HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"{extra}\r\n"
        ).encode()
    )
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1].decode())
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return status


async def test_factory_handler_mount() -> list[str]:
    """The daemon mounts a product factory API behind the same auth/CSRF gate."""
    notes: list[str] = []
    calls: list[tuple[str, str, str]] = []
    token = "fixture-product-token-0123456789abcdef"
    port = free_port()
    origin = f"http://127.0.0.1:{port}"

    async def factory(req: dict) -> tuple[int, dict] | None:
        calls.append((req["method"], req["path"], req["auth"]["kind"]))
        if req["method"] == "GET" and req["path"] == "/review/queue":
            return 200, {
                "items": [{"work_order_id": "wo-1", "auth_kind": req["auth"]["kind"]}],
                "next_cursor": None,
            }
        if req["method"] == "POST" and req["path"] == "/work_orders/wo-1/request-changes":
            payload = json.loads(req["body"])
            return 200, {
                "decision": {
                    "kind": "request_changes",
                    "comment": payload["comment"],
                    "auth_kind": req["auth"]["kind"],
                }
            }
        return None

    daemon = SessionDaemon(
        allowed_origin=origin,
        auth_mode=AUTH_PRODUCT,
        auth_token=token,
        factory_handler=factory,
        bootstrap_ttl_seconds=5.0,
    )
    server, actual_port = await create_server(daemon, port=port)
    assert actual_port == port and daemon.auth_info()["ui_assets"] is True
    async with server:
        try:
            status, body, _ = await asyncio.to_thread(lambda: http_call(origin + "/review/queue"))
            assert status == 401 and not calls, (status, body)

            status, body, _ = await asyncio.to_thread(
                lambda: http_call(
                    origin + "/review/queue", headers={"Authorization": f"Bearer {token}"}
                )
            )
            assert status == 200 and body["items"][0]["auth_kind"] == "bearer", (status, body)

            # Cookie session + CSRF handoff, same as browser launcher flow.
            status, minted, _ = await asyncio.to_thread(
                lambda: http_call(
                    origin + "/auth/bootstrap-code", "POST", headers={"Authorization": f"Bearer {token}"}
                )
            )
            assert status == 200
            status, _, hdr = await asyncio.to_thread(
                lambda: http_call(
                    origin + "/auth/bootstrap",
                    "POST",
                    form={"code": minted["code"]},
                    headers={"Origin": origin},
                    follow_redirects=False,
                )
            )
            assert status == 303 and hdr.get("location") == "/review"
            cookie_header = "; ".join(c.split(";", 1)[0] for c in hdr["_cookies"])
            csrf = next(
                c.split("=", 1)[1] for c in hdr["_cookies"] if c.startswith("fnull_csrf=")
            ).split(";", 1)[0]

            payload = {"comment": "split this change"}
            before = len(calls)
            status, body, _ = await asyncio.to_thread(
                lambda: http_call(
                    origin + "/work_orders/wo-1/request-changes",
                    "POST",
                    payload,
                    headers={"Cookie": cookie_header, "Origin": origin},
                )
            )
            assert status == 403 and body.get("error") == "csrf_failed", (status, body)
            assert len(calls) == before, "CSRF failure must not reach factory handler"

            status, body, _ = await asyncio.to_thread(
                lambda: http_call(
                    origin + "/work_orders/wo-1/request-changes",
                    "POST",
                    payload,
                    headers={
                        "Cookie": cookie_header,
                        "Origin": origin,
                        "X-CSRF-Token": csrf,
                    },
                )
            )
            assert status == 200 and body["decision"]["comment"] == "split this change", (status, body)
            assert body["decision"]["auth_kind"] == "cookie"
            assert calls[-1] == ("POST", "/work_orders/wo-1/request-changes", "cookie")
            notes.append(
                "factory_handler mounted in SessionDaemon: 401 without auth, bearer GET available, "
                "cookie POST blocked before handler without CSRF, succeeds with Origin+CSRF"
            )
        finally:
            daemon.shutdown()
            server.close()
            await server.wait_closed()
    return notes


async def test_auth_gate_and_loopback_only() -> list[str]:
    notes: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        # Fixture is loopback-only and explicitly unauthenticated; no --host override.
        with spawn_daemon([]) as (_proc, info):
            assert info["bind"] == "127.0.0.1"
            assert info["auth"]["mode"] == "fixture-none"
            assert info["auth"]["loopback_only"] is True
            assert info["url"].startswith("http://127.0.0.1:")
        notes.append("fixture starts bound to 127.0.0.1 only; auth mode reported as fixture-none")
        res = subprocess.run(
            [sys.executable, str(DAEMON), "--host", "0.0.0.0"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0 and "unrecognized arguments" in (res.stderr + res.stdout)

        # Product mode refuses to start without an explicit auth config.
        res = subprocess.run(
            [sys.executable, str(DAEMON), "--auth-mode", "product"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0 and "token-file" in res.stderr
        token = "fixture-product-token-0123456789abcdef"
        token_file = Path(td) / "auth.token"
        token_file.write_text(token + "\n")
        os.chmod(token_file, 0o600)
        res = subprocess.run(
            [sys.executable, str(DAEMON), "--auth-mode", "product", "--token-file", str(token_file)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0 and "allowed-origin" in res.stderr
        bad_file = Path(td) / "bad.token"
        bad_file.write_text(token + "\n")
        os.chmod(bad_file, 0o644)
        res = subprocess.run(
            [
                sys.executable,
                str(DAEMON),
                "--auth-mode",
                "product",
                "--token-file",
                str(bad_file),
                "--allowed-origin",
                "http://127.0.0.1:9",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0 and "owner-only" in res.stderr
        notes.append("product mode refuses missing token-file/origin and rejects a group/world-readable token file")

        port = free_port()
        origin = f"http://127.0.0.1:{port}"
        with spawn_daemon(
            [
                "--auth-mode",
                "product",
                "--token-file",
                str(token_file),
                "--allowed-origin",
                origin,
                "--bootstrap-ttl-seconds",
                "1.5",
            ],
            port=port,
        ) as (_proc, info):
            assert info["bind"] == "127.0.0.1" and info["auth"]["mode"] == "product"
            assert info["auth"]["ui_assets"] is True
            url = info["url"]
            # Mounted UI bundle: public launcher, protected review assets.
            status, page, hdr = await asyncio.to_thread(
                lambda: http_call(url + "/launch", follow_redirects=False)
            )
            assert status == 200 and "Open Null Factory" in page.get("raw", ""), (status, page)
            assert hdr.get("referrer-policy") == "no-referrer", hdr
            status, _, _ = await asyncio.to_thread(
                lambda: http_call(url + "/review", follow_redirects=False)
            )
            assert status == 401, status
            payload = {"session_id": "s-auth", "argv": [sys.executable, "-c", "import time; time.sleep(5)"], "cwd": td}
            status, _, _ = http_call(url + "/sessions")
            assert status == 401, status
            status, _, _ = http_call(
                url + "/sessions", "POST", payload, headers={"Authorization": "Bearer wrong-token"}
            )
            assert status == 401, status
            status, view, _ = http_call(
                url + "/sessions", "POST", payload, headers={"Authorization": f"Bearer {token}"}
            )
            assert status == 201 and view["session_id"] == "s-auth", (status, view)

            status, body, hdr = http_call(
                url + "/auth/session",
                "POST",
                None,
                headers={"Authorization": f"Bearer {token}", "Origin": origin},
            )
            assert status == 200 and body["authenticated"] is True and body["csrf_token"], (status, body)
            cookies = hdr["_cookies"]
            assert len(cookies) == 2 and any("HttpOnly" in c for c in cookies), cookies
            cookie_header = "; ".join(c.split(";", 1)[0] for c in cookies)
            csrf = body["csrf_token"]

            status, listing, _ = http_call(url + "/sessions", headers={"Cookie": cookie_header})
            assert status == 200 and any(s["session_id"] == "s-auth" for s in listing["sessions"])
            notes.append("product mode: unauthenticated/wrong-bearer HTTP → 401; bearer seeds; /auth/session issues HttpOnly session + CSRF cookies")

            payload2 = {
                "session_id": "s-auth-cookie",
                "argv": [sys.executable, "-c", "import time; time.sleep(5)"],
                "cwd": td,
            }
            status, body, _ = http_call(
                url + "/sessions", "POST", payload2, headers={"Cookie": cookie_header, "Origin": origin}
            )
            assert status == 403 and body.get("error") == "csrf_failed", (status, body)
            status, body, _ = http_call(
                url + "/sessions",
                "POST",
                payload2,
                headers={"Cookie": cookie_header, "X-CSRF-Token": csrf},
            )
            assert status == 403 and body.get("error") == "bad_origin", (status, body)
            status, body, _ = http_call(
                url + "/sessions",
                "POST",
                payload2,
                headers={
                    "Cookie": cookie_header,
                    "X-CSRF-Token": csrf,
                    "Origin": "http://evil.example",
                },
            )
            assert status == 403 and body.get("error") == "bad_origin", (status, body)
            status, view, _ = http_call(
                url + "/sessions",
                "POST",
                payload2,
                headers={"Cookie": cookie_header, "X-CSRF-Token": csrf, "Origin": origin},
            )
            assert status == 201 and view["session_id"] == "s-auth-cookie", (status, view)
            notes.append("cookie mutations require CSRF token and exact same-origin header; missing/wrong rejected")

            assert await ws_handshake_status(url, "s-auth-cookie", {}) == 401
            assert await ws_handshake_status(url, "s-auth-cookie", {"Cookie": cookie_header}) == 403
            assert (
                await ws_handshake_status(
                    url,
                    "s-auth-cookie",
                    {"Cookie": cookie_header, "Origin": "http://evil.example"},
                )
                == 403
            )
            ws = await WsTestClient.connect(
                url,
                "s-auth-cookie",
                "auth-tab",
                headers={"Cookie": cookie_header, "Origin": origin},
            )
            await ws.wait_control("attached", writer=True)
            await ws.close()
            notes.append("WebSocket handshake: no auth → 401; missing/wrong Origin → 403; cookie+same-origin → 101 + writer attach")

            # --- launcher bootstrap code exchange ---
            def mint():
                return http_call(
                    url + "/auth/bootstrap-code", "POST", headers={"Authorization": f"Bearer {token}"}
                )

            status, _, _ = await asyncio.to_thread(
                lambda: http_call(url + "/auth/bootstrap-code", "POST")
            )
            assert status == 401
            status, _, _ = await asyncio.to_thread(
                lambda: http_call(
                    url + "/auth/bootstrap-code", "POST", headers={"Cookie": cookie_header}
                )
            )
            assert status == 401, "cookie session must not mint launch codes"
            status, minted, _ = await asyncio.to_thread(mint)
            assert status == 200 and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", minted["code"]), (status, minted)
            assert minted["expires_in"] == 1.5 and minted["redirect"] == "/review"
            code = minted["code"]

            for origin_hdr in ({}, {"Origin": "http://evil.example"}):
                status, body, hdr = await asyncio.to_thread(
                    lambda oh=origin_hdr: http_call(
                        url + "/auth/bootstrap",
                        "POST",
                        form={"code": code},
                        headers={"Content-Type": "application/x-www-form-urlencoded", **oh},
                        follow_redirects=False,
                    )
                )
                assert status == 403 and body.get("error") == "bad_origin", (status, body)
                assert not hdr["_cookies"]

            status, body, hdr = await asyncio.to_thread(
                lambda: http_call(
                    url + "/auth/bootstrap?code=leak",
                    "POST",
                    form={"code": code},
                    headers={"Origin": origin},
                    follow_redirects=False,
                )
            )
            assert status == 400 and body.get("error") == "bad_request", (status, body)

            status, body, hdr = await asyncio.to_thread(
                lambda: http_call(
                    url + "/auth/bootstrap",
                    "POST",
                    form={"code": code},
                    headers={"Origin": origin},
                    follow_redirects=False,
                )
            )
            assert status == 303, (status, body)
            assert hdr.get("location") == "/review"
            cookies_b = hdr["_cookies"]
            assert len(cookies_b) == 2 and any(
                c.startswith("fnull_session=") and "HttpOnly" in c for c in cookies_b
            ), cookies_b
            assert all(code not in c for c in cookies_b)
            boot_cookie = "; ".join(c.split(";", 1)[0] for c in cookies_b)
            status, page, _ = await asyncio.to_thread(
                lambda: http_call(url + "/review", headers={"Cookie": boot_cookie}, follow_redirects=False)
            )
            assert status == 200 and "Null / Operator review" in page.get("raw", ""), (status, page)
            status, js, hdr = await asyncio.to_thread(
                lambda: http_call(url + "/review/panel.js", headers={"Cookie": boot_cookie}, follow_redirects=False)
            )
            assert status == 200 and hdr.get("content-type", "").startswith("text/javascript"), (status, hdr)

            status, body, hdr = await asyncio.to_thread(
                lambda: http_call(
                    url + "/auth/bootstrap",
                    "POST",
                    form={"code": code},
                    headers={"Origin": origin},
                    follow_redirects=False,
                )
            )
            assert status == 403 and body.get("error") == "bootstrap_invalid" and not hdr["_cookies"]
            notes.append(
                "bootstrap: bearer-only mint; wrong/missing Origin 403 without burning code; "
                "query-string code 400; one-use form POST → 303 /review + HttpOnly cookie; replay 403"
            )

            # Concurrent replay: exactly one 303 wins, the other 403.
            status, minted2, _ = await asyncio.to_thread(mint)
            assert status == 200
            code2 = minted2["code"]

            def redeem(c: str):
                return http_call(
                    url + "/auth/bootstrap",
                    "POST",
                    form={"code": c},
                    headers={"Origin": origin},
                    follow_redirects=False,
                )

            r1, r2 = await asyncio.gather(
                asyncio.to_thread(redeem, code2), asyncio.to_thread(redeem, code2)
            )
            assert sorted([r1[0], r2[0]]) == [303, 403], (r1, r2)
            winner, loser = (r1, r2) if r1[0] == 303 else (r2, r1)
            assert len(winner[2]["_cookies"]) == 2 and not loser[2]["_cookies"]
            assert loser[1].get("error") == "bootstrap_invalid", loser[1]
            notes.append("concurrent replay of one code: one 303 + cookie, one 403 bootstrap_invalid (atomic consume)")

            # Expiry: code past TTL is rejected and cannot be redeemed.
            status, minted3, _ = await asyncio.to_thread(mint)
            assert status == 200
            await asyncio.sleep(1.65)
            status, body, hdr = await asyncio.to_thread(redeem, minted3["code"])
            assert status == 403 and body.get("error") == "bootstrap_expired" and not hdr["_cookies"], (
                status,
                body,
            )
            notes.append("bootstrap expiry: code rejected with 403 bootstrap_expired after TTL")

            status, _, _ = http_call(
                url + "/sessions/s-auth-cookie",
                "DELETE",
                headers={"Cookie": cookie_header, "X-CSRF-Token": csrf, "Origin": origin},
            )
            assert status == 200, status
            status, _, _ = http_call(
                url + "/sessions/s-auth", "DELETE", headers={"Authorization": f"Bearer {token}"}
            )
            assert status == 200, status
    return notes


def main() -> int:
    failed = 0
    for name, fn in [
        ("test_live_list_transport_and_reattach", test_live_list_transport_and_reattach),
        ("test_writer_lease", test_writer_lease),
        ("test_factory_handler_mount", test_factory_handler_mount),
        ("test_auth_gate_and_loopback_only", test_auth_gate_and_loopback_only),
    ]:
        t0 = time.monotonic()
        try:
            notes = asyncio.run(fn())
            print(f"PASS {name} ({time.monotonic() - t0:.2f}s)")
            for n in notes:
                print(f"  - {n}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback

            print(f"FAIL {name} ({time.monotonic() - t0:.2f}s): {type(exc).__name__}: {exc}")
            traceback.print_exc()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
