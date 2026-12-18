# Two-tab review gate

From the operator-review checkout root with Python 3, Node and Chrome (override `CHROME` if needed):

```sh
git fetch origin proto/factory-runner proto/shell-session-blocks proto/terminal-sessions
scratch=$(mktemp -d)
git worktree add --detach "$scratch/api" 81cc00599c21300b8281f1a92e2823f109e20a4e
git worktree add --detach "$scratch/pty" 41b613355903120e4e1a4dbea4c6211c66555d3d
npm install --prefix "$scratch" --ignore-scripts playwright-core@1.66.1 htmx.org@2.0.11 @xterm/xterm@6.0.0 @xterm/addon-fit@0.11.0 @xterm/addon-webgl@0.19.0
PYTHONPATH="$scratch/api/prototype/factory_runner:$scratch/pty/prototype/terminal_sessions" NODE_PATH="$scratch/node_modules" python3 prototype/operator_review/two_tabs.py
git worktree remove "$scratch/pty"
git worktree remove "$scratch/api"
```

Install Vim for the disposable PTY test. Serve the explicit local assets in `two_tabs.py` alongside the API. The htmx session list uses GET /sessions. The browser test uses real same-origin WebSockets with strict Origin validation and compares the complete small fixture replay and live byte streams in both tabs. The server reports cumulative binary payload bytes at disconnect. Replay is not a terminal snapshot: truncated history is flagged. Do not send terminal responses to historical queries during replay. The fixture uses a self-only CSP without inline script or style exceptions. The browser gate verifies a single origin and no CORS grants. This is not authentication: the reference fixture does not enforce product authorization. The default Needs attention queue includes passing and failed candidates and empties after both receive change requests. The browser loads the queue and revision-bound diff through the actual review endpoints. No approval or run endpoint is mocked. Both candidate runs execute the same pinned scanner check, printing execution time to vary the output digest. The first tab submits stale evidence; the second refreshes and approves. Only one decision may exist at this point. A third run then replaces the approved evidence. The panel must show evidence_changed and allow immediate review of the passing replacement. The final history must contain exactly two decisions. The browser requests changes on both an approved candidate and a failed candidate, verifies that blank comments are blocked, and checks stored comments and approval supersession. The temporary database is discarded.
