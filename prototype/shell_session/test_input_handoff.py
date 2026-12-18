#!/usr/bin/env python3
"""Headless acceptance tests for Null's shell-session / block lifecycle.

Test 1 (input handoff): a plain `read -r value` in a persistent Bash must absorb
the next typed line as its stdin -- not as a new command or a new block -- and
only after it returns may exactly one new prompt/block open. A follow-up command
then proves both the read variable and the shell's exported state persisted.

Test 2 (explicit resize): the byte-oriented PTY takes TIOCSWINSZ resize events,
the shell sees the new dimensions, and a foreground process receives SIGWINCH.

No display server, GPU or Vulkan is required. Run: python3 test_input_handoff.py
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

from pty_blocks import Marker, Session, Timeout

HERE = Path(__file__).resolve().parent
RCFILE = str(HERE / "bash_integration.bash")


def markers_after(sess: Session, marker: Marker) -> list[Marker]:
    idx = sess.scanner.markers.index(marker)
    return sess.scanner.markers[idx + 1:]


def codes(ms: list[Marker]) -> list[str]:
    return [m.code for m in ms]


def block_text(sess: Session, c: Marker, d: Marker) -> str:
    return sess.scanner.text_between(c, d)


def run_simple(sess: Session, cmd: str, timeout: float = 8.0) -> tuple[Marker, Marker, str]:
    """Type a command, return (C marker, D marker, output text between them)."""
    c_count = sess.marker_count("C")
    d_count = sess.marker_count("D")
    b_count = sess.marker_count("B")
    sess.send(cmd + "\n")
    c = sess.wait_marker("C", c_count + 1, timeout)
    d = sess.wait_marker("D", d_count + 1, timeout)
    out = block_text(sess, c, d)
    sess.wait_marker("B", b_count + 1, timeout)  # wait until the next prompt is ready
    return c, d, out


def test_input_handoff() -> list[str]:
    notes: list[str] = []
    sess = Session(RCFILE, rows=24, cols=80)
    try:
        sess.wait_for(lambda: sess.marker_count("B") >= 1, "initial prompt (B)", 8.0)
        a0, b0, c0 = sess.marker_count("A"), sess.marker_count("B"), sess.marker_count("C")
        d0 = sess.marker_count("D")
        notes.append(f"initial markers: A={a0} B={b0} C={c0} D={d0}")
        assert a0 >= 1 and b0 >= 1, "shell integration never emitted a prompt"

        # --- command 1: `read -r value` waits for a line on stdin ----------
        sess.send("read -r value\n")
        c_read = sess.wait_marker("C", c0 + 1, 8.0)
        # While read is blocked, no new prompt may have opened.
        assert sess.marker_count("A") == a0, f"prompt opened while read was running: {codes(sess.scanner.markers)}"
        assert sess.marker_count("B") == b0, "input-ready marker emitted while read was running"
        assert sess.marker_count("D") == d0, "command-finished marker emitted before read returned"

        # --- the reply: must go to `read`, not to the shell ---------------
        sess.send("hello world\n")
        d_read = sess.wait_marker("D", d0 + 1, 8.0)
        assert d_read.exit_status == 0, f"read exited {d_read.exit_status}"

        between = markers_after(sess, c_read)
        between = between[: between.index(d_read)]
        assert codes(between) == [], f"reply triggered extra markers inside running block: {codes(between)}"
        read_out = block_text(sess, c_read, d_read)
        assert "command not found" not in read_out, f"reply was interpreted as a command: {read_out!r}"
        assert "syntax error" not in read_out, f"reply caused a shell syntax error: {read_out!r}"

        # --- exactly one new block opens after read returns ----------------
        sess.wait_for(lambda: sess.marker_count("B") >= b0 + 1, "next prompt (B)", 8.0)
        after_d = markers_after(sess, d_read)
        assert codes(after_d) == ["A", "B"], f"expected exactly one prompt block (A,B) after D, got {codes(after_d)}"
        assert sess.marker_count("A") == a0 + 1, "more than one new prompt opened"
        assert sess.marker_count("B") == b0 + 1, "more than one input-ready marker opened"
        notes.append(f"read block: markers C..D clean, output tail={read_out[-80:]!r}")
        notes.append(f"after read: markers={codes(sess.scanner.markers)}")

        # --- command 2: exported shell state persists across blocks --------
        c_exp, d_exp, out_exp = run_simple(sess, "export PROBE_MARK=kept")
        assert d_exp.exit_status == 0, f"export exited {d_exp.exit_status}: {out_exp!r}"

        # --- command 3: value came from the reply; export persisted --------
        c_pr, d_pr, out_pr = run_simple(
            sess, "printf 'RESULT val=[%s] mark=[%s]\\n' \"$value\" \"$PROBE_MARK\""
        )
        assert d_pr.exit_status == 0, f"printf exited {d_pr.exit_status}: {out_pr!r}"
        cleaned = out_pr.replace("\r", "")
        assert "RESULT val=[hello world] mark=[kept]" in cleaned, (
            f"reply/state did not round-trip: {cleaned!r}"
        )
        notes.append("persistence: " + [ln for ln in cleaned.splitlines() if "RESULT" in ln][0].strip())

        # --- whole-session block accounting ---------------------------------
        assert sess.marker_count("C") == c0 + 3, f"C count {sess.marker_count('C')} != {c0 + 3}"
        assert sess.marker_count("D") == d0 + 3, f"D count {sess.marker_count('D')} != {d0 + 3}"
        assert sess.marker_count("A") == a0 + 3, f"A count {sess.marker_count('A')} != {a0 + 3}"
        assert sess.marker_count("B") == b0 + 3, f"B count {sess.marker_count('B')} != {b0 + 3}"
        notes.append(
            f"final markers: A={sess.marker_count('A')} B={sess.marker_count('B')} "
            f"C={sess.marker_count('C')} D={sess.marker_count('D')} (3 commands, 3 new prompts)"
        )
    finally:
        (HERE / "transcript_input_handoff.raw").write_bytes(bytes(sess.raw))
        sess.close()
    return notes


def test_resize_events() -> list[str]:
    notes: list[str] = []
    sess = Session(RCFILE, rows=24, cols=80)
    try:
        sess.wait_for(lambda: sess.marker_count("B") >= 1, "initial prompt (B)", 8.0)
        a0 = sess.marker_count("A")

        c1, d1, out1 = run_simple(sess, "stty size")
        assert d1.exit_status == 0 and "24 80" in out1.replace("\r", ""), f"initial size wrong: {out1!r}"

        baseline = len(sess.scanner.markers)
        sess.resize(41, 97)
        time.sleep(0.15)
        sess.pump(0.05)
        # Resizing while idle at a prompt makes bash re-expand PS1, so the
        # prompt markers are re-emitted (D,A,B) without any command running.
        # That is a prompt redraw, not a new block: no C marker may appear.
        redraw = sess.scanner.markers[baseline:]
        assert codes(redraw) in (["D", "A", "B"], ["A", "B"]), (
            f"unexpected idle-resize markers: {codes(redraw)}"
        )
        assert all(m.code != "C" for m in redraw), f"idle resize opened a command block: {codes(redraw)}"
        notes.append(f"idle resize redrew prompt with markers {codes(redraw)} (no C block opened)")

        c2, d2, out2 = run_simple(sess, "stty size")
        assert d2.exit_status == 0 and "41 97" in out2.replace("\r", ""), f"resized size wrong: {out2!r}"
        notes.append("resize: stty size reported 24 80 then 41 97")

        # Foreground process must receive SIGWINCH from the explicit resize event.
        prog = (
            "python3 -c 'import signal,sys,time; "
            "signal.signal(signal.SIGWINCH, lambda *a:(print(\"WINCH_RECEIVED\",flush=True),sys.exit(0))); "
            "print(\"READY\",flush=True); time.sleep(10)'"
        )
        c3_count, d3_count = sess.marker_count("C"), sess.marker_count("D")
        sess.send(prog + "\n")
        c3 = sess.wait_marker("C", c3_count + 1, 8.0)
        sess.wait_for(lambda: "READY" in sess.scanner.text_since(c3), "foreground READY", 8.0)
        sess.resize(50, 132)
        d3 = sess.wait_marker("D", d3_count + 1, 8.0)
        winch_out = block_text(sess, c3, d3).replace("\r", "")
        assert d3.exit_status == 0, f"winch probe exited {d3.exit_status}: {winch_out!r}"
        assert "WINCH_RECEIVED" in winch_out, f"SIGWINCH not delivered: {winch_out!r}"
        notes.append("resize: foreground process received SIGWINCH and exited 0")

        sess.wait_for(lambda: sess.marker_count("B") >= 4, "final prompt (B)", 8.0)
        # 3 commands -> 3 command blocks; prompt emissions may include the one
        # idle-resize redraw, but never a command block.
        assert sess.marker_count("C") == 3, f"command block count changed: {codes(sess.scanner.markers)}"
        assert sess.marker_count("D") >= 4, f"missing command-finished markers: {codes(sess.scanner.markers)}"
        assert sess.marker_count("A") == a0 + 4, f"prompt count unexpected (3 cmds + 1 redraw): {codes(sess.scanner.markers)}"
    finally:
        (HERE / "transcript_resize.raw").write_bytes(bytes(sess.raw))
        sess.close()
    return notes


def test_scanner_preserves_other_osc() -> list[str]:
    """Non-133 OSC (titles, hyperlinks) must stay in the observed byte stream."""
    from pty_blocks import OscScanner

    stream = (
        b"pre\x1b]0;my title\x07mid"
        b"\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\post"
        b"\x1b]133;C\x07out"
    )
    # Feed one byte at a time to also exercise split-marker parsing.
    s = OscScanner()
    for i in range(len(stream)):
        s.feed(stream[i:i + 1])
    assert [m.code for m in s.markers] == ["C"], s.markers
    expected = b"pre\x1b]0;my title\x07mid\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\postout"
    assert bytes(s.text) == expected, (bytes(s.text), expected)
    # 133 marker itself is excluded from text, so the stream is the raw bytes
    # minus only our own markers.
    assert b"133;C" not in s.text
    return ["scanner: OSC 0 title and OSC 8 hyperlink preserved byte-exact in text (1-byte feeds)"]


def main() -> int:
    failed = 0
    tests = [
        ("test_input_handoff", test_input_handoff),
        ("test_resize_events", test_resize_events),
        ("test_scanner_preserves_other_osc", test_scanner_preserves_other_osc),
    ]
    for name, fn in tests:
        t0 = time.monotonic()
        try:
            notes = fn()
            dt = time.monotonic() - t0
            print(f"PASS {name} ({dt:.2f}s)")
            for n in notes:
                print(f"  - {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            dt = time.monotonic() - t0
            print(f"FAIL {name} ({dt:.2f}s): {type(e).__name__}: {e}")
            traceback.print_exc()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
