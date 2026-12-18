"""Byte-oriented PTY + OSC 133 marker scanner for the Null shell prototype.

The PTY interface is deliberately bytes in / bytes out with explicit resize
events (TIOCSWINSZ). No preformatted text reaches the model: markers are parsed
from the raw stream and separated from terminal output. This is the reference
harness for the Rust/alacritty_terminal implementation.
"""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import re
import select
import signal
import struct
import termios
import time
from dataclasses import dataclass, field


MARKER_CODES = {"A": "prompt_start", "B": "input_start", "C": "output_start", "D": "command_done"}


@dataclass
class Marker:
    code: str            # A, B, C, D, ...
    args: list[str]      # ";..." parameters after the code
    text_pos: int        # offset into Scanner.text where this marker occurred
    raw: bytes

    @property
    def kind(self) -> str:
        return MARKER_CODES.get(self.code, f"marker_{self.code}")

    @property
    def exit_status(self) -> int | None:
        if self.code == "D" and self.args and re.fullmatch(r"-?\d+", self.args[0]):
            return int(self.args[0])
        return None

    def __repr__(self) -> str:
        return f"Marker({self.code}, args={self.args}, at_text={self.text_pos})"


class OscScanner:
    """Incremental byte scanner for OSC 133 ; ... (BEL or ST) sequences.

    Handles markers split across arbitrary read boundaries. Non-marker bytes
    (including other OSC sequences) are accumulated in ``text``.
    """

    def __init__(self) -> None:
        self.state = "text"
        self.buf = bytearray()
        self.text = bytearray()
        self.markers: list[Marker] = []
        self.osc_other: list[bytes] = []

    def feed(self, data: bytes) -> None:
        for b in data:
            if self.state == "text":
                if b == 0x1B:
                    self.state = "esc"
                    self.buf = bytearray()
                else:
                    self.text.append(b)
            elif self.state == "esc":
                if b == ord("]"):
                    self.state = "osc"
                    self.buf = bytearray()
                else:
                    # Not an OSC: keep ESC + byte as terminal output.
                    self.text.append(0x1B)
                    self.text.append(b)
                    self.state = "text"
            elif self.state == "osc":
                if b == 0x07:          # BEL terminator
                    self._finish_osc(bytes(self.buf), b"\x07")
                    self.state = "text"
                elif b == 0x1B:        # maybe ST (ESC \)
                    self.state = "osc_esc"
                else:
                    self.buf.append(b)
            elif self.state == "osc_esc":
                if b == ord("\\"):
                    self._finish_osc(bytes(self.buf), b"\x1b\\")
                    self.state = "text"
                elif b == ord("]"):
                    # Previous ESC was not a terminator: it was inside a new OSC?
                    self.buf.append(0x1B)
                    self.buf.append(ord("]"))
                    self.state = "osc"
                else:
                    self.buf.append(0x1B)
                    self.buf.append(b)
                    self.state = "osc"

    def _finish_osc(self, payload: bytes, terminator: bytes) -> None:
        if payload.startswith(b"133;"):
            body = payload[4:].decode("ascii", "replace")
            parts = body.split(";")
            code = parts[0] or "?"
            args = parts[1:]
            self.markers.append(Marker(code=code, args=args, text_pos=len(self.text), raw=payload))
            return
        # Non-133 OSC (titles, hyperlinks, clipboard, etc.) is viewport data,
        # not ours to swallow: keep the sequence byte-exact in the text stream.
        # The viewport should consume Session.raw anyway; this keeps the
        # observer stream lossless for debugging and fallback rendering.
        self.osc_other.append(payload)
        self.text.extend(b"\x1b]" + payload + terminator)

    # -- convenience queries -------------------------------------------------
    def text_between(self, start_marker: Marker, end_marker: Marker) -> str:
        return self.text[start_marker.text_pos:end_marker.text_pos].decode("utf-8", "replace")

    def text_since(self, marker: Marker) -> str:
        return self.text[marker.text_pos:].decode("utf-8", "replace")

    @property
    def output_text(self) -> str:
        return self.text.decode("utf-8", "replace")


@dataclass
class Timeout(Exception):
    what: str
    timeout: float
    recent_text: str = ""

    def __str__(self) -> str:
        return f"timeout after {self.timeout:.1f}s waiting for {self.what}; tail={self.recent_text[-400:]!r}"


class Session:
    """A persistent interactive bash inside a PTY, observed only as bytes."""

    def __init__(self, rcfile: str, rows: int = 24, cols: int = 80, env: dict | None = None) -> None:
        self.rows = rows
        self.cols = cols
        self.scanner = OscScanner()
        self.raw = bytearray()
        self.eof = False
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "HOME": os.path.dirname(rcfile),
        }
        if env:
            clean_env.update(env)
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execvpe("bash", ["bash", "--noprofile", "--rcfile", rcfile, "-i"], clean_env)
            finally:
                os._exit(127)
        self.pid = pid
        self.fd = fd
        self.resize(rows, cols, notify=False)

    # -- byte-oriented I/O ---------------------------------------------------
    def send(self, data: str | bytes) -> None:
        if isinstance(data, str):
            data = data.encode()
        os.write(self.fd, data)

    def resize(self, rows: int, cols: int, notify: bool = True) -> None:
        """Explicit resize event: TIOCSWINSZ; kernel delivers SIGWINCH."""
        self.rows, self.cols = rows, cols
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def pump(self, timeout: float) -> bool:
        if self.eof:
            return False
        try:
            ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        except OSError as e:
            if e.errno == errno.EINTR:
                return True
            raise
        if not ready:
            return False
        try:
            data = os.read(self.fd, 65536)
        except OSError as e:
            if e.errno == errno.EIO:  # slave side closed
                self.eof = True
                return False
            raise
        if not data:
            self.eof = True
            return False
        self.raw.extend(data)
        self.scanner.feed(data)
        return True

    def wait_for(self, predicate, what: str, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(what, timeout, self.scanner.output_text)
            self.pump(min(0.05, remaining))
        # give the stream one short drain window so echo/output settles
        self.pump(0.02)

    def marker_count(self, code: str) -> int:
        return sum(1 for m in self.scanner.markers if m.code == code)

    def last_marker(self, code: str) -> Marker | None:
        for m in reversed(self.scanner.markers):
            if m.code == code:
                return m
        return None

    def wait_marker(self, code: str, count: int | None = None, timeout: float = 8.0) -> Marker:
        """Wait until marker ``code`` has been seen ``count`` times (or once more if None)."""
        target = (self.marker_count(code) + 1) if count is None else count
        self.wait_for(lambda: self.marker_count(code) >= target, f"marker {code} #{target}", timeout)
        matches = [m for m in self.scanner.markers if m.code == code]
        return matches[target - 1]

    def close(self) -> None:
        try:
            os.kill(self.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass
