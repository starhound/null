# Two-tab review gate

From the operator-review checkout root with Python 3, Node and Chrome (override `CHROME` if needed):

```sh
git fetch origin proto/factory-runner proto/shell-session-blocks
scratch=$(mktemp -d)
git worktree add --detach "$scratch/api" 4cb5e966e3cf2dc11bea60a5471c7546e61c1942
npm install --prefix "$scratch" --ignore-scripts playwright-core@1.66.1
PYTHONPATH="$scratch/api/prototype/factory_runner" NODE_PATH="$scratch/node_modules" python3 prototype/operator_review/two_tabs.py
git worktree remove "$scratch/api"
```

The fixture serves only index.html alongside the pinned API. The default Needs attention queue includes passing and failed candidates and empties after both receive change requests. The browser loads the queue and revision-bound diff through the actual review endpoints. No approval or run endpoint is mocked. Both candidate runs execute the same pinned scanner check, printing execution time to vary the output digest. The first tab submits stale evidence; the second refreshes and approves. Only one decision may exist at this point. A third run then replaces the approved evidence. The panel must show evidence_changed and allow immediate review of the passing replacement. The final history must contain exactly two decisions. The browser requests changes on both an approved candidate and a failed candidate, verifies that blank comments are blocked, and checks stored comments and approval supersession. The temporary database is discarded.
