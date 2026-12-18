# Two-tab review gate

From the operator-review checkout root with Python 3, Node and Chrome (override `CHROME` if needed):

```sh
git fetch origin proto/factory-runner proto/shell-session-blocks
scratch=$(mktemp -d)
git worktree add --detach "$scratch/api" 0a5c9c1c37d3da7a5e13f46ba4eaca9475867edd
npm install --prefix "$scratch" --ignore-scripts playwright-core@1.66.1
PYTHONPATH="$scratch/api/prototype/factory_runner" NODE_PATH="$scratch/node_modules" python3 prototype/operator_review/two_tabs.py
git worktree remove "$scratch/api"
```

The fixture serves index.html and a real Git diff on the reference API's loopback origin. No approval or run endpoint is mocked. Both candidate runs execute the same pinned scanner check, printing execution time to vary the output digest. The first tab submits stale evidence; the second refreshes and approves. Only one decision may exist at this point. A third run then replaces the approved evidence. The panel must show evidence_changed and allow immediate review of the passing replacement. The final history must contain exactly two decisions. The temporary database is discarded.
