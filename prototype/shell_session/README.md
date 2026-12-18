# Shell-session block prototype (headless acceptance)

Byte-oriented PTY + OSC 133 marker harness proving the block lifecycle without
a GPU, display server or Vulkan. Reference behavior for the Rust/GPUI +
`alacritty_terminal` implementation.

Files:

- `bash_integration.bash` — minimal bash 5.x prompt integration emitting
  `133;D;<exit>` / `133;A` / `133;B` in PS1 and `133;C` in PS0.
- `pty_blocks.py` — incremental byte scanner for OSC 133 (BEL or ST, split
  reads tolerated) and a persistent-PTY session with explicit `TIOCSWINSZ`
  resize events.
- `test_input_handoff.py` — runnable acceptance tests:
  - `test_input_handoff`: `read -r value` absorbs the next typed line as stdin
    (not a new command/block); exactly one prompt opens after it exits; the
    value and an `export`ed variable survive into the following block.
  - `test_resize_events`: `TIOCSWINSZ` updates `stty size`; a foreground
    process receives SIGWINCH; an idle resize re-emits prompt markers without
    opening a command block.

Run: `python3 test_input_handoff.py` (uses only Python stdlib + bash).

Behavior notes for the block state machine:

- The viewport/emulator consumes the raw byte stream (`Session.raw`), not the
  scanner's text projection. The scanner is a parallel observer that extracts
  OSC 133 markers; it now keeps non-133 OSC sequences (titles, hyperlinks)
  byte-exact in its text stream too, minus only the 133 markers themselves.
- A command block is `C` … first `D` after it. Output is everything between.
- Resize while idle at a prompt makes bash re-expand PS1, emitting a second
  `D;0 A B` with no `C`. Treat that as a prompt redraw of the current prompt,
  never as a new command block.
- Until `D` arrives for a running command, all typed bytes are stdin for that
  command (including shell builtins like `read` and full-screen apps); input
  is not interpreted as a new command until the next prompt's `B` marker.
