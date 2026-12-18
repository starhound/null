# Authenticated operator smoke test

Requires Linux, Chrome (`CHROME` overrides `/usr/bin/google-chrome`), Vim, Node and Python. From the repo root:

```sh
scratch=$(mktemp -d)
npm install --prefix "$scratch" --ignore-scripts playwright-core@1.66.1
PYTHONPATH=src NODE_PATH="$scratch/node_modules" python tests/browser/operator.py
```

The test starts the packaged product-mode daemon on an ephemeral loopback port. No intercepted routes or mock sockets. One disposable Vim session, two tabs in the same Chrome context, one launch exchange. Checks auth, same-origin CSP, terminal reconnect and control transfer. The factory handler is intentionally absent: this test does not assert queue data or decisions.
