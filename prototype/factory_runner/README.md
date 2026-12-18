# Factory runner + review fixture (prototype)

Reference worker/queue contract and the first end-to-end fixture for the
agency pivot: workers claim runs over HTTP with a fencing lease, execute the
work order's pinned regression test against an exact commit in a clean `git
archive` checkout, and submit evidence. Reviewers approve a specific
`(candidate_sha, test_revision, evidence_digest)` tuple; superseded approvals
remain in history with a reason.

The queue schema here is a small reference implementation of the contract —
@default owns the production schema and evidence store.

## Files

- `server.py` — reference HTTP service + SQLite store:
  - `POST /work_orders`, `GET /work_orders/{id}`
  - `POST /work_orders/{id}/revisions` (updates pinned tests/candidate/checks; supersedes stale approvals)
  - `POST /work_orders/{id}/runs` (`role: baseline|candidate`)
  - `POST /work_orders/{id}/approve`
  - `POST /runs/{id}/claim`, `/renew`, `/submit`; `GET /runs/{id}`
- `client.py` — HTTP client (workers never import SQLite). Sends optional
  `Authorization: Bearer $FACTORY_API_TOKEN`.
- `contract.py` — pure canonicalization helpers (`test_revision_for`,
  checks digest); no server import, so tests can run against an external API.
- `worker.py` — claim → renew heartbeat while running → materialize commit
  (`git archive`, clean temp dir) → overlay pinned test files → run required
  checks → submit result + evidence digest. A lost lease aborts without submit.
- `test_factory_fixture.py` — runnable acceptance fixture (stdlib only):

  ```sh
  python3 test_factory_fixture.py                      # spins local fixture server
  FACTORY_API_URL=http://127.0.0.1:PORT \
    python3 test_factory_fixture.py                    # gates an external product API
  ```

  Optional env: `FACTORY_API_TOKEN` (Bearer auth), `FACTORY_FIXTURE_REPO`
  (checkout containing the Null regression commits `7d1cd99` / `9c8d7cb` /
  `7418f9b`; the work order's `repo` field points here), and
  `FACTORY_CONTRACT_RUN_TAG` (default random suffix; every work-order and run
  id is tagged so reruns against a persistent service don't collide). When
  `FACTORY_API_URL` is set the suite never imports/starts `server.py`; it seeds
  through the same controller routes (`POST /work_orders`, `/revisions`,
  `/runs`) as the local run, so the product handler gated by it must expose
  those routes too. The service and worker share the same host filesystem
  because workers run `git archive` against the work order's repo path.

## Lease contract (what the runner relies on)

- `claim(run_id, worker_id, lease_seconds)` returns `lease_token` (monotonic
  fencing token, bumped each claim/attempt) and `attempt`. Claim is refused
  with `409 lease_active` while another live lease exists, and with
  `409 already_completed` once passed/failed.
- `renew` extends expiry only for the current `(worker_id, lease_token)` while
  the lease is live; otherwise `409 lease_lost`.
- `submit` accepts a result only from the current holder with a live lease.
  A worker that died after claiming cannot renew or submit after another worker
  reclaims: `409 lease_lost`; its result never overwrites the run.
- Result shape: `{status: passed|failed, checks: [{name, status, exit_code,
  output_sha256, output_tail}], evidence_digest}`.

## Approval contract

- `test_revision` is content-addressed over the pinned test files in this
  prototype (`test_revision_for(files)`); a real deployment can use a test
  commit SHA, but the server rejects a label that doesn't match the files.
- Work order exposes `candidate_sha`, `test_revision`, `required_checks`,
  `evidence_digest`, `approval_state` (`none | pending_review | approved |
  stale`), separate `baseline` run evidence (with `matches_current_revision`),
  and `approval_history`.
- `approve` requires exactly the current `candidate_sha`, `test_revision`, and
  `evidence_digest` plus a passing candidate run for that revision; any stale
  tuple (old tab) is rejected atomically with `409 stale` and a reason
  (`candidate_changed`, `test_revision_changed`, `evidence_stale`,
  `fresh_evidence_required`).
- Approvals are append-only: `approval_supersessions` records the reason and
  the new values; the old approval row keeps its original candidate, test
  revision, evidence digest and timestamp.
- `revisions` supersedes an active approval if candidate, pinned tests, or
  required checks change, clears current evidence, and sets `approval_state:
  stale`; fresh passing evidence moves it to `pending_review` again.

## Fixture coverage (the tests run real commands)

1. **Lease fencing:** worker A claims with a 1 s lease and is SIGKILLed;
   worker B is refused while the lease lives (`409 lease_active`), reclaims
   after expiry (attempt 2, token 2), and submits passed. Worker A's recorded
   token is rejected for renew and submit (`409 lease_lost`); the run remains
   worker B's result. Live holder renewal extends expiry; wrong holder/token
   rejected.
2. **Real Null regression fixture:** regression test from `9c8d7cb` pinned for
   both runs. Baseline `7d1cd99` + test R1 fails (exit 1, AssertionError on
   OSC preservation); candidate `9c8d7cb` + test R1 passes and becomes
   `pending_review`. Approval #1 binds candidate + R1 + evidence E1.
   - Change only the pinned test revision (R1 → R2), candidate SHA stays
     `9c8d7cb`: approval #1 superseded with reason `test_revision_changed`
     (row unchanged in history), state `stale`, old evidence cleared.
   - Old-tab approve attempts rejected atomically: old test revision →
     `test_revision_changed`; new revision with old evidence → `evidence_stale`;
     wrong candidate → `candidate_changed`.
   - Fresh candidate run under R2 with the same commit passes with evidence E2
     and is approved as #2; #1 remains in history as superseded.
   - Change candidate code (`9c8d7cb` → `7418f9b`) with tests unchanged:
     approval #2 superseded with reason `candidate_changed`; history intact.
3. **Evidence replacement vs retry:** same code and test revision reran. An
   identical passing result (same evidence digest E1) preserves the active
   approval. A passing rerun with a different digest E2 replaces the work
   order's evidence, supersedes the already-approved E1 with reason
   `evidence_changed`, keeps approval #1 intact in history, and sets
   `approval_state: pending_review` (no re-execution needed). Approving E1
   returns `409 evidence_stale`; approving E2 succeeds as approval #2; both
   approvals remain in history with their respective reasons.
4. **Request-changes loop:** pins `changes_requested` in `approval_state` and
   `changes_requested` as a supersession reason. Blank/too-long comments → 400
   without state change; request-changes on an approved tuple records the
   comment, supersedes the approval with reason `changes_requested`, keeps
   evidence valid; stale-tab clicks → 409; a fresh candidate revision resolves
   the open request, passes checks, moves to `pending_review` with
   `decision_reason: candidate_changed`, and is approvable as #2 while the old
   comment stays in `change_requests` history. Failed fresh evidence: approve →
   409 `fresh_evidence_required`, request-changes accepted and evidence digest
   preserved.
5. **Queue + diff contract:** default `GET /review/queue` lists actionable
   items (`pending_review` + `checks_failed`) with `evidence_digest`,
   `decision_reason` (`null` first review, `evidence_changed` after E1→E2),
   required-checks summary; failed fresh evidence appears as `checks_failed`
   with `failed: 1` and leaves the queue after `request_changes`;
   filter/state validation and pagination; `GET /work_orders/{id}/diff` returns
   a unified diff bound to baseline/candidate, file statuses, explicit
   `max_bytes` truncation metadata, and a full-diff `diff_sha256` that is
   unchanged by truncation.
