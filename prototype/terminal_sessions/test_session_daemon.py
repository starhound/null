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
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib import error, request

HERE = Path(__file__).resolve().parent
DAEMON = HERE / "session_daemon.py"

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


def http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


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
    async def connect(cls, base_url: str, session_id: str, client_id: str) -> "WsTestClient":
        hostport = base_url.split("://", 1)[1].rstrip("/")
        host, port = hostport.split(":")
        reader, writer = await asyncio.open_connection(host, int(port))
        path = f"/sessions/{session_id}/pty?client_id={client_id}"
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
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


def main() -> int:
    failed = 0
    for name, fn in [
        ("test_live_list_transport_and_reattach", test_live_list_transport_and_reattach),
        ("test_writer_lease", test_writer_lease),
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
