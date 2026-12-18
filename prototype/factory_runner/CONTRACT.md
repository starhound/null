# Factory review + runner wire contract (v1)

One contract for the product API and the fixture. The prototype server in this
folder is a fixture implementation of it; it is not a second product surface.
All routes are relative to a single base URL so the operator review panel can
switch from the fixture to the product API by base-URL change alone.

## Routes

| Route | Audience | Purpose |
|---|---|---|
| `GET /work_orders/{id}` | operator / runner fixture | work-order review view |
| `GET /review/queue` | operator | paginated decision queue for the home screen |
| `POST /work_orders/{id}/approve` | operator | approve exact tuple |
| `POST /work_orders/{id}/request-changes` | operator | send back with required comment |
| `GET /work_orders/{id}/diff` | operator | unified diff bound to this work order |
| `POST /runs/{id}/claim` | worker | claim with fencing lease |
| `POST /runs/{id}/renew` | worker | renew live lease |
| `POST /runs/{id}/submit` | worker | submit result + evidence digest |
| `GET /runs/{id}` | worker/tests | run state |
| `POST /work_orders`, `/work_orders/{id}/revisions`, `/work_orders/{id}/runs` | controller/fixture only | create work, pin revisions, enqueue runs; not part of the panel surface |

## Review view (`GET /work_orders/{id}`)

Existing fields stay: `id`, `repo`, `baseline_sha`, `candidate_sha`,
`test_revision`, `required_checks[]` with status, `evidence_digest`,
`approval_state`, `current_approval_id`, `baseline` (with
`matches_current_revision`), `candidate`, `approval_history`.

**Enum additions are intentional (pinned by contract tests):** the earlier
four-state / four-reason list predated `request_changes`. v1 state space is now
`approval_state ∈ {none, pending_review, checks_failed, approved, stale,
changes_requested}` and supersession reasons include `changes_requested`
alongside `candidate_changed`, `test_revision_changed`,
`required_checks_changed`, and `evidence_changed`. `none` means no fresh
candidate evidence yet; `checks_failed` means fresh evidence exists but the
candidate run failed. A failed candidate run keeps its failed evidence digest
in `evidence_digest` so `request_changes` can bind it (`approve` returns
`409 fresh_evidence_required`); a failed rerun against an active approval
supersedes it with `evidence_changed` and ends in `checks_failed`.

Additions for change requests:

- `approval_state ∈ {none, pending_review, checks_failed, approved, stale, changes_requested}`.
- `decision_reason: string | null` — `null` for a first review; otherwise the
  trigger for the current pending state (`candidate_changed`,
  `test_revision_changed`, `required_checks_changed`, `evidence_changed`,
  `changes_requested`).
- `change_request: {id, comment, created_at, candidate_sha, test_revision, evidence_digest} | null`
  — the open request when `approval_state == "changes_requested"`.
- `change_requests: [{id, comment, created_at, candidate_sha, test_revision,
  evidence_digest, resolved_at, resolved_by_candidate_sha}]` — append-only
  history; entries never deleted or edited.

`approval_history` remains append-only approvals only, with supersession
reasons `candidate_changed`, `test_revision_changed`,
`required_checks_changed`, `evidence_changed`, `changes_requested`.

## Decision preconditions (approve and request-changes)

Both endpoints atomically verify against the current work order:

1. Body `candidate_sha == work_order.candidate_sha`, else `409 {"error":"stale",
   "reason":"candidate_changed"}`.
2. Body `test_revision == work_order.test_revision`, else `409` reason
   `test_revision_changed`.
3. Work order has `evidence_digest`, body `evidence_digest` equals it, and the
   latest candidate run for the current `(candidate_sha, test_revision)` has
   that digest, else `409` reason `evidence_stale`.
4. `approve` additionally requires that candidate run's `status == "passed"`,
   else `409` reason `fresh_evidence_required`.
   `request-changes` **accepts passed or failed fresh evidence** — requesting
   changes on failing checks is a legitimate operator action. A failed fresh
   candidate run puts the work order in `checks_failed` (still evidence-bound,
   still in the default queue), and `request_changes` moves it to
   `changes_requested`.
5. The check and the write happen in one transaction; an old tab cannot approve
   or request changes on evidence it no longer sees.

## `POST /work_orders/{id}/request-changes`

Request:

```json
{
  "candidate_sha": "…",
  "test_revision": "sha256:…",
  "evidence_digest": "sha256:…",
  "comment": "Required operator feedback; non-empty after trim; max 4000 chars"
}
```

- Missing/blank/too-long comment → `400 {"error":"comment_required"}` or
  `comment_invalid`; no state change.
- Stale tuple → `409 stale` with the same reasons as approval; no state change.
- Success → `200 {"decision": {id, kind: "request_changes", comment,
  candidate_sha, test_revision, evidence_digest, created_at}, "work_order": {…}}`.

State effects on success:

- Append the comment decision to `change_requests`; expose it as
  `change_request` while open.
- If an approval was active for the tuple, supersede it with reason
  `changes_requested` (never delete/edit the approval row).
- `current_approval_id = null`; `approval_state = "changes_requested"`;
  `decision_reason = "changes_requested"`.
- `evidence_digest` and the passing/failing candidate evidence stay valid — the
  operator decision does not invalidate evidence.
- Agent revision changes the candidate commit: old change request stays in
  `change_requests` with `resolved_at` / `resolved_by_candidate_sha`; fresh
  passing evidence moves the work order to `pending_review` with
  `decision_reason = "candidate_changed"` (or the triggering revision reason).

Loop: `review → request-changes(comment) → agent revision → fresh checks →
pending_review → review`.

## `GET /review/queue`

Query: `approval_state` (comma-separated exact filter), `limit` (default 50,
max 200), `cursor` (opaque). When `approval_state` is omitted the queue
returns **actionable** items only: `pending_review` and `checks_failed`
(so failed candidates are discoverable in the home screen without knowing
internal enum names). Sorted newest `updated_at` first.

```json
{
  "items": [{
    "work_order_id": "…",
    "repo": "…",
    "candidate_sha": "…",
    "test_revision": "sha256:…",
    "evidence_digest": "sha256:…",
    "approval_state": "pending_review",
    "decision_reason": "evidence_changed",
    "required_checks_summary": {"required": 1, "passed": 1, "failed": 0},
    "updated_at": 1797610000.0
  }],
  "next_cursor": null
}
```

`decision_reason` is `null` for a first review, otherwise the trigger
(`evidence_changed`, `test_revision_changed`, `candidate_changed`,
`required_checks_changed`, `changes_requested`). This lets the home screen
distinguish “new work” from “checks reran / evidence replaced” without fetching
each work order.

## `GET /work_orders/{id}/diff`

Bound to the work order's exact `baseline_sha` and `candidate_sha`; the browser
never needs repository access. Optional `max_bytes` (default 262144).

```json
{
  "work_order_id": "…",
  "baseline_sha": "…",
  "candidate_sha": "…",
  "patch": "diff --git a/… b/…\n…",
  "files": [{"path": "…", "status": "modified"}],
  "bytes_total": 18234,
  "bytes_returned": 18234,
  "truncated": false,
  "truncation_reason": null,
  "diff_sha256": "sha256:…"
}
```

- `patch` is a deterministic unified diff from `baseline_sha` to
  `candidate_sha` with external diff drivers/colours disabled; `files[].status
  ∈ {added, modified, deleted, renamed}`.
- If the full diff exceeds `max_bytes`, `patch` is safely truncated,
  `bytes_returned <= max_bytes`, `truncated = true`, `truncation_reason =
  "max_bytes"`, and `bytes_total` / `diff_sha256` still describe the full diff.
- The diff endpoint does not return repository contents beyond this patch; no
  approval or mutation happens here.

## Versioning and drift control

- Product owner: @default's store/handler owns these routes and data invariants.
- Fixture owner: `prototype/factory_runner/server.py` implements the same
  routes for tests only and is deleted from product paths once the product
  handler passes the contract suite.
- Contract tests are transport-level tests against `FACTORY_API_URL`: lease
  fencing, approval tuple/revision/evidence transitions, request-changes
  preconditions + history, queue filters/reasons, diff binding/truncation.
  Without `FACTORY_API_URL` the same suite starts `server.py` as the fixture;
  with it, `server.py` is not imported and every request goes to the product
  API (`FACTORY_API_TOKEN` optional Bearer auth; `FACTORY_FIXTURE_REPO` points
  the work orders at a checkout containing the fixture commits;
  `FACTORY_CONTRACT_RUN_TAG` makes ids collision-free for repeat runs). The
  external API must expose the controller routes used for seeding
  (`POST /work_orders`, `/work_orders/{id}/revisions`, `/work_orders/{id}/runs`)
  in addition to the review/worker routes, and the workers must be able to read
  the same-host repo path carried in the work order.
- Any new review action gets a contract entry here and a failing contract test
  before either UI or handler ships it.
